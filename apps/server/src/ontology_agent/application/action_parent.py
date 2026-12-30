"""从已完成的同会话只读结果提取有类型的来源。原件复核在工作线程完成，交接点只含可落库的值。"""

import asyncio
from dataclasses import asdict

from .action_reads import DraftFailure, need
from .derive_measure import Measured
from .filtered_property import _digest
from .gap_reads import needs_check
from .interactive_delivery import statements
from .interactive_review import InteractiveReport
from .object_sets import ObjectSet
from .read_result import chain
from .run_creation import RunCreation, RunPrincipal, RunRequest


def _number(value):
    return None if value is None else format(value, "f")


def amount_fact(item) -> dict:
    """保留分笔资格、基准、实计、差额和精确用量。关联记录变化不能靠总数相等掩盖。"""
    lines = item.decisions if hasattr(item, "decisions") else item.lines
    operands = sorted((_digest([d.row.key, d.row.origin, sorted(d.row.properties), d.included,
                                (d.parent.key, sorted(d.parent.properties)) if d.parent else None]) for d in lines))
    return dict(baseline=_number(item.baseline), unit=item.unit, difference=_number(item.difference),
                included=_number(item.total if hasattr(item, "total") else item.included),
                eligible=getattr(item, "eligible", True), lines=operands)


def _records(report, line):
    """只取本断言实际附带的对象与来路。保留真实分笔与上级的边，不按同类型或出现顺序配对。"""
    sources = {e.source for e in line.evidence if e.source}
    records, edges = {}, {}
    for fact in report.facts:
        if not isinstance(fact.result, ObjectSet):
            continue
        for node in chain(fact.result):
            for row in node.rows:
                subject = node.owner.detail.ref, row.key
                if subject not in sources:
                    continue
                data = records.setdefault(subject, {})
                for field, value in row.values:
                    need(data.setdefault(field, value) == value, "parent_changed")
                if node.via:
                    for key in row.origins:
                        origin = node.parent.owner.detail.ref, key
                        if origin in sources:
                            edges[subject, origin, node.via.link.ref] = None
    return records, list(edges)


def _rows(report, line, cid):
    """以交付的主体与度量原件锁定粒度。只要存在分解，不能把整笔差额回退成某一分笔的量。"""
    records, edges = _records(report, line)
    for target in line.subjects:
        if target not in records:
            continue
        ref, key = target
        base = dict(claimId=cid, objectType=ref.ref, version=ref.version, key=key, fields=records[target])
        measured = [f for f in report.facts if isinstance(f.result, Measured)
                    and f.result.source.owner.detail.ref == ref and key in f.result.source.keys
                    and any(e.origin == (f.result.definition.ref, target) for e in line.evidence)]
        if not measured:
            yield base
            continue
        for fact in measured:
            value = fact.result
            item = next(i for i in value.evidence.items if i.key == key)
            declaration = value.definition
            row = dict(base, measure=declaration.ref.ref, measureVersion=declaration.ref.version,
                       declaration=_digest(declaration.definition), amount=amount_fact(item))
            proofs = [f for f in report.facts if f.breakdown and f.requires[0] == fact.handle
                      and key in dict(f.breakdown.items)]
            if not proofs:
                yield row
                continue
            need(len(proofs) == 1, "ambiguous_parent")
            proof = proofs[0]
            baseline = proof.breakdown.definition
            parts = []
            for part in dict(proof.breakdown.items)[key].parents:
                if not needs_check(part):
                    continue
                owner = proof.result.owner.detail.ref
                identity = owner, part.key
                need(identity in records, "parent_changed")
                links = []
                for child, parent, link in edges:
                    if identity == child or identity == parent:
                        other = parent if child == identity else child
                        links.append(dict(objectType=other[0].ref, key=other[1], version=other[0].version,
                                          relation=link.ref))
                parts.append(dict(key=part.key, objectType=owner.ref, version=owner.version, fields=records[identity],
                                  links=links, amount=amount_fact(part)))
            yield dict(row, parts=parts, basis=baseline.ref.ref, basisVersion=baseline.ref.version,
                       basisDeclaration=_digest(baseline.definition))


def _capture(service, principal, session_id, run_id, claim_id, current):
    """沿用既有历史定义、回执、授权与计算复核。未通过、伪造和不存在均不能产生交接。"""
    run = service.store.find(principal, run_id)
    need(run is not None and run.read_only is True and run.status == "ended" and run.end_reason == "delivered"
         and isinstance(run.measure, InteractiveReport) and run.access == run.measure.access
         and run.access.owner.session_id == session_id and run.access.owner.run_id == run_id
         and run.access.authorization == principal.authorization and run.access.revision == principal.revision,
         "parent_unavailable")
    report = run.measure
    snapshot = RunRequest(principal, service, current).read(run_id)
    need(snapshot and snapshot.get("readOnly") is True and snapshot["endReason"] == "delivered"
         and snapshot["sessionId"] == session_id and snapshot["runId"] == run_id, "parent_unavailable")
    question = snapshot.get("revisedQuestion") or snapshot.get("question")
    need(question, "parent_unavailable")
    delivered = {c["claimId"]: c["evidenceRefs"] for c in snapshot["claims"] if c["kind"] == "fact"}
    need(claim_id is None or claim_id in delivered, "parent_unavailable")
    rows = []
    for cid, line in statements(report):
        if cid in delivered and (claim_id is None or cid == claim_id):
            rows.extend(dict(row, references=delivered[cid]) for row in _rows(report, line, cid))
    pages = {g.result.receipt: g.result.pages[0] for fact in report.facts for g in fact.groups}
    need(rows and len({(p.release, p.data_snapshot) for p in pages.values()}) == 1
         and service.store.find(principal, run_id) is run and service.visible(principal, run.access) is True
         and current() is True, "parent_unavailable")
    first = next(iter(pages.values()))
    return dict(access=asdict(run.access), parentRunId=run_id, parentClaimId=claim_id, version=run.version,
                question=question, context=dict(report.context), terms=asdict(report.intent.terms()),
                release=first.release, zone=report.zone, dataSnapshot=first.data_snapshot,
                rows=rows, receipts=list(pages), selection=report.selection)


async def capture_action_parent(
    service: RunCreation, principal: RunPrincipal, session_id: str, parent_run_id: str,
    parent_claim_id: str | None = None, *, current,
) -> dict:
    """在受理新任务前调用。交接值必须与新任务同事务受保护保存，禁止直接返回浏览器。"""
    try:
        result = await asyncio.to_thread(
            _capture, service, principal, session_id, parent_run_id, parent_claim_id, current,
        )
        need(current() is True, "parent_unavailable")
        result["integrity"] = _digest(result)
        return result
    except Exception:
        raise DraftFailure("parent_unavailable") from None


def verify_parent(sets, parent):
    """进程重启时仅使用持久交接重核身份、版本和原范围，旧回执永不带入新预检。"""
    identity = sets.identity()
    access = identity.pop("access")
    run = access["owner"].pop("run_id")
    access["owner"]["run_id"] = parent["parentRunId"]
    need(parent["integrity"] == _digest({k: v for k, v in parent.items() if k != "integrity"})
         and parent["access"] == access and run != parent["parentRunId"]
         and all(parent[k] == identity[k] for k in ("terms", "context", "zone", "release"))
         and sets.session.view.question == parent["question"], "parent_unavailable")
