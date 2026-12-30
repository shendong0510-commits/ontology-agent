"""受保护原件的两种独立复核。查看只按历史页重算，派发前按新快照独立核查并对照业务事实。"""

import asyncio
import json
from dataclasses import asdict

from pydantic import TypeAdapter

from ontology_agent.adapters.platform import reread_query
from ontology_agent.adapters.platform._objects import ObjectResult
from ontology_agent.adapters.platform.query import QueryPage
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import assess_lines, baseline, index_lines
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.quantities import QuantityRow

from .action_definitions import actions
from .action_preflight import Assessment, _applies, _local
from .action_reads import ActionSets, DraftFailure, need
from .anchored_quantity import AnchoredEvidence
from .filtered_property import _digest
from .measure_binding import bind_batch_measure
from .post_filter import SetRow

_PAGE = TypeAdapter(QueryPage)


def original(sets, record):
    """落库认证由运行端提供。此处还核对原值、所属任务、授权代次、范围和业务时点。"""
    need(type(record) is dict and record.get("identity") == sets.identity() and
         record.get("integrity") == _digest({k: v for k, v in record.items() if k != "integrity"}), "stale")


def _start(sets, specs, catalog, record):
    """只接受由本任务、同版本且仍然可用的声明签发的实参。"""
    original(sets, record)
    spec = specs.get(record["definition"]["id"])
    need(spec and same_record(spec.definition, record["definition"]) and spec.origin == record["origin"]
         and sets.intent.as_of == record["asOf"] and sets.session.access.release == record["release"], "stale")
    for name, value in record["parameters"].items():
        if name in spec.objects:
            need(sets.key(spec.objects[name], value) == value, "invalid_object")
        elif name in spec.choices:
            need(any(same_record(value, c["value"]) for c in spec.choices[name]), "stale")
        else:
            need(same_record(value, spec.scalar(name, str(value) if type(value) is int else value)), "stale")
    return Assessment(sets, spec, catalog)


def _business(record):
    """忽略请求标识、水位滞后秒数、分页和票据。输入、命中与未命中的原行、范围和分笔均须一致。"""
    facts = {k: record[k] for k in (
        "identity", "definition", "parameters", "objects", "origin", "release", "asOf", "evidence", "columns", "grants",
    )}
    facts["measures"] = {k: v["definition"] for k, v in record["measures"].items()}
    facts["scope"] = sorted(map(_digest, record["rowScope"]))
    groups = []
    for source in record["originals"]:
        group = {k: v for k, v in source.items() if k != "result"}
        pages = source["result"]["pages"]
        for name in ("items", "unlinked", "missing_keys"):
            group[name] = sorted(_digest(r) for page in pages for r in page[name])
        group["scope"] = sorted(map(_digest, pages[0]["row_scope"]))
        groups.append(_digest(group))
    facts["groups"] = sorted(groups)
    facts["candidates"] = sorted(_digest({k: v for k, v in row.items() if k != "optionKey"})
                                 for page in record.get("candidates", []) for row in page["items"])
    return _digest(facts)


async def recheck_action(sets: ActionSets, checked: dict) -> dict:
    """派发前在新连接取第二份依据。仅供对照与留存，不能用新票据替换原提议的提交依据。"""
    try:
        sets.claim()
        original(sets, checked)
        assessment = _start(sets, *await actions(sets), checked)
        params = checked["parameters"]
        await assessment.objects_for(params)
        fresh = await assessment.complete(params, item_ref=checked.get("itemRef"))
        need(fresh["dataSnapshot"] != checked["dataSnapshot"] and set(fresh["receipts"]).isdisjoint(checked["receipts"])
             and _business(fresh) == _business(checked), "changed")
        sets.guard()
        return fresh
    except DraftFailure:
        raise
    except Exception:
        raise DraftFailure("unavailable") from None


def _rights(assessment, record):
    """普通列、分区和度量许可分开核实。仅能查看当前授权仍覆盖的原记录。"""
    sets = assessment.sets
    sets.guard()
    need(not record["measures"] or sets.may_measure(), "not_authorized")
    for field in record["columns"]:
        need(sets.allow_column and sets.allow_column(sets.access, sets.ref("property", field)) is True, "not_authorized")
    for name, grant in record["grants"].items():
        right = assessment.run.rights(sets._refs[sets.ref("objectType", name)])
        need(_digest(asdict(right)) == _digest(grant), "not_authorized")


def _reread(assessment, record):
    """仅历史工具接收临时委托。原件不可用不改查新行，每份原页至多复核一次。"""
    sets, groups = assessment.sets, {}
    history = sets.historical
    remaining = sets.history
    with history.delegate(sets.access) as token:
        need(type(token) is str and token, "not_authorized")
        for source in record["originals"]:
            _rights(assessment, record)
            data = source["result"]
            pages = tuple(_PAGE.validate_python(p) for p in data["pages"])
            group = ObjectResult(**(data | dict(pages=pages, request_ids=tuple(data["request_ids"]))))
            cost = 1 + len(pages)
            need(remaining >= cost and group.receipt not in groups and pages[0].data_snapshot == record["dataSnapshot"]
                 and pages[0].release == record["release"], "incomplete")
            remaining -= cost
            result = reread_query(group, linked=source["via"] is not None, max_requests=cost,
                                  application=sets.access.owner.application, url=history.url, token=token,
                                  max_bytes=history.max_bytes, timeout=history.timeout)
            need(not result.stop and result.request_ids == group.request_ids and result.requests == cost
                 and same_record(result.row_scope, pages[-1].row_scope), "changed")
            groups[group.receipt] = pages
    receipts = list(groups)
    if "candidates" in record:
        receipts.append(record["candidates"][0]["receipt"])
    need(receipts == record["receipts"], "changed")
    _rights(assessment, record)
    return groups


def _lines(sets, pages, owner):
    """按原回执还原每条明细及起始键。不得以总数一致替代上级资格。"""
    return tuple(QuantityRow(sets.key(owner, row["from"]), sets.key(row["objectType"], row["key"]),
                             row["objectType"], tuple(sorted(row["properties"].items())), p.page,
                             p.request_id, p.receipt) for p in pages for row in p.items)


def _recalculate(sets, check, proof, pages, key):
    """从原基准和完整明细重新执行同一套正数、时序、上级、空集、计入与扣减规则。"""
    need(same_record(check.measure.definition, proof["definition"]), "changed")
    rule = bind_batch_measure(sets.session, check.measure).rule
    subject, detail, *other = [pages[r] for r in proof["sources"]]
    row, = (r for p in subject for r in p.items)
    need(sets.key(rule.subject.name, row["key"]) == key, "wrong_origin")
    props = row["properties"]
    first = baseline(props[_local(rule.baseline.ref.ref)], props[_local(rule.baseline_unit.ref.ref)])
    base = AnchoredEvidence(rule=rule, key=key, baseline=first.baseline, baseline_unit=first.baseline_unit)
    lines = _lines(sets, detail, rule.subject.name)
    parents = {}
    if lines and rule.parent_link:
        upper, = other
        parents = index_lines(_lines(sets, upper, rule.detail_link.target.name), by_origin=True)
    elif not lines and any(g["reason"] != "empty" for p in detail for g in p.unlinked):
        # 授权裁剪下的未关联不能单独作为零值，原分区补证也必须可回查且确为空。
        proof_pages, = other
        need(all(not p.items for p in proof_pages), "incomplete")
    need(all(row.origin == key for row in lines) and len(index_lines(lines, by_origin=False)) == len(lines), "changed")
    item = assess_lines(
        base, lines, parents, amount=_local(rule.amount.ref.ref), unit=_local(rule.unit.ref.ref), fixed_unit=None,
        conditions=rule.conditions, parent_conditions=rule.parent_conditions, observed=event_instant(sets.intent.as_of),
        parent_subject_key=_local(rule.parent_subject_key.ref.ref) if rule.parent_subject_key else None,
        detail_parent_key=_local(rule.detail_parent_key.ref.ref) if rule.detail_parent_key else None,
        empty_means_zero=rule.empty_means_zero,
        deductions=tuple(_local(c.ref.ref) for c in rule.balance.deductions) if rule.balance else (),
    )
    need(not item.gaps, "changed")
    return item


class _Relation:
    """只供原件再次核算，不签发为新快照的对象集。"""

    def __init__(self, sets, pages, start, key):
        raw = [r for p in pages for r in p.items]
        need(all(sets.key(start, r["from"]) == key for r in raw), "wrong_origin")
        self.rows = tuple(SetRow(sets.key(r["objectType"], r["key"]), tuple(r["properties"].items())) for r in raw)
        self.keys = tuple(r.key for r in self.rows)
        need(len(set(self.keys)) == len(self.keys), "changed")


async def verify_evidence(sets, specs, catalog, record):
    """当前发布和权限绑定成功后，仅按原始量和命中集合核验已保存的核查事实。"""
    assessment = _start(sets, specs, catalog, record)
    params, spec = record["parameters"], assessment.spec
    _rights(assessment, record)
    # 专用候选没有可回放的历史读取接口。先重查起点和原选择仍在当前范围，再核其原始点查依据。
    if spec.candidate in params:
        await assessment.objects_for(params)
        original_items = [i for p in record["candidates"] for i in p["items"] if i["optionKey"] == record["optionKey"]]
        need(len(original_items) == 1 and sets.key(spec.objects[spec.candidate], original_items[0]["key"]) ==
             params[spec.candidate], "stale_candidate")
    pages = await asyncio.to_thread(_reread, assessment, record)
    assessment.objects = record["objects"]
    for name, obj in assessment.objects.items():
        point, = (r for p in pages[record["points"][name]] for r in p.items)
        need(spec.objects[name] == obj["objectType"] == point["objectType"]
             and sets.key(obj["objectType"], point["key"]) == obj["key"] == params[name]
             and same_record(point["properties"], obj["properties"]), "changed")
    values = assessment.resolved(params)
    key = params[spec.origin]
    for check in spec.checks:
        if not _applies(check.rule, values):
            continue
        item = node = None
        if check.measure:
            item = _recalculate(sets, check, record["measures"][check.measure.ref.ref], pages, key)
        if not item or check.rule.get("same"):
            node = _Relation(sets, pages[record["linked"][check.hop.relation.ref]], spec.subject, key)
        assessment.evaluate_rows(check, values, item, node)
    need(same_record(assessment.facts, record["evidence"]), "changed")
    _rights(assessment, record)


async def review_action_evidence(sets: ActionSets, checked: dict) -> list[dict]:
    """已核项单独查看入口。运行端仅可投影业务核查结果，不能把内部对照值直接外显。"""
    try:
        sets.claim()
        original(sets, checked)
        await verify_evidence(sets, *await actions(sets), checked)
        return json.loads(json.dumps(checked["evidence"]))
    except DraftFailure:
        raise
    except Exception:
        raise DraftFailure("unavailable") from None
