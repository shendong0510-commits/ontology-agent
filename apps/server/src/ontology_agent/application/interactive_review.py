"""按任务原件复核交错探索的回答。一次查看共用一次定义访问和一次历史委托，跨查看不沿用授权。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from secrets import token_urlsafe

from ontology_agent.adapters.platform import (
    RelatedVerdictResult, get_rule, reread_query, reread_related_verdict, reread_verdict,
)
from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.selection import DefinitionRef

from .advice_notes import AdviceNote, bind_advice, disclosed_notes, permits_time
from .derive_compare import compare
from .derive_facts import Compared, Evaluated, Measured
from .filtered_property import _digest
from .group_review import GroupReport, directory_signature
from .group_totals import verified_total
from .object_sets import ObjectSet, verified_filters
from .path_plan import PathAccess
from .published_event import EventIntent
from .read_result import Finding, ResultSelection, chain, comparison_operands


def _selections(facts, follow_ups=(), notes=(), time_fields=()) -> str:
    """登记筛选、关联归属、展示列及逐项跟进选择。没有补充说明或时序列时沿用原摘要。"""
    selections = [follow_ups] if follow_ups else []
    if notes or time_fields:
        selections.append([notes, time_fields])
    for fact in facts:
        item = fact.result
        # 终点相同不表示起点相同。比较或计算回到原主体时，以其来源回执、全部实键和本次所选键共同复核。
        origin = fact.original
        selections.append([
            fact.handle, fact.requires, fact.subset, fact.selected,
            [c.ref for c in fact.operands] if isinstance(item, Compared) and item.op == "group_total" else None,
            asdict(fact.selection) if fact.selection else None,
            [fact.breakdown.definition.ref, [g.result.receipt for g in fact.breakdown.groups]]
            if fact.breakdown else None,
            [origin.owner.name, origin.groups[-1].result.receipt, origin.keys] if origin is not None else None,
        ])
        if not isinstance(item, ObjectSet):
            continue
        # 根层按键重查时，排除和未决的对象同样属于原请求。普通起查沿用既有登记格式。
        root = item.groups[0]
        if root.keys is not None:
            selections.append([root.result.receipt, root.keys])
        selections.append([
            fact.handle, [(c.ref, c.version) for c in fact.columns],
            [[node.owner.name, [g.result.receipt for g in node.groups],
              [c.ref.ref for c in node.display], [c.ref.ref for c in node.columns],
              [(t.field.ref, t.op, t.value) for t in node.where],
              [asdict(p) for p in node.post_filters], node.subset_keys,
              [(r.key, r.values, r.origins) for r in node.rows], node.gaps] for node in chain(item)],
        ])
    return _digest(selections)


def _selection_matches(fact: Finding, origin: Finding) -> bool:
    """重算三组名单，并核实续查从同一原件的命中键出发。属性条件可以继续缩小范围。"""
    if not isinstance(origin.result, Evaluated) or not isinstance(fact.result, ObjectSet):
        return False
    selection = ResultSelection.apply(origin.result, fact.selection.terms, fact.selected)
    return same_record(fact.selection, selection.restrict(origin.original, fact.result))


def _groups(facts):
    """共享前缀、补列和度量可能依赖同一组原页。重复引用仍须是完全相同的请求与回执。"""
    result = {}
    for finding in facts:
        for group in finding.groups:
            previous = result.setdefault(group.result.receipt, group)
            if not same_record(previous, group):
                raise ValueError("conflicting_receipt")
    return result


@dataclass(frozen=True, repr=False)
class InteractiveReport(GroupReport):
    """只保存交付使用的集合和它们的传递依赖，不持有模型报文、执行连接或凭据。"""

    intent: EventIntent
    context: tuple[tuple[str, str], ...]
    rights: tuple[tuple[DefinitionRef, PathAccess], ...]
    facts: tuple[Finding, ...]
    requested: tuple[str, ...]
    focus: tuple
    partial: bool
    selection: str
    prefix: str
    # 依照交付顺序绑定结果及其中的（类型、实键）。空成员指该结果全组。
    follow_ups: tuple = ()
    notes: tuple[AdviceNote, ...] = ()
    time_fields: tuple = ()
    reason: str = field(default="delivered", init=False)

    @classmethod
    def issue(cls, sets, catalog, facts, requested, focus, book, goal_id, resumed, *, partial, follow_ups=(), disclosed=None):
        """先核全部依赖，再复制同一份对象图，保留共用祖先。模型的临时字段引用在此解析后即失效。"""
        session = sets.session
        rows = dict(zip(session.directory.refs, session.directory.items, strict=True))
        rights = {}
        for fact in facts:
            item = fact.result
            if isinstance(item, ObjectSet) and sets._source(item):
                return "not_authorized"
            if not isinstance(item, (Measured, Evaluated)):
                continue
            record = item.rule.function if isinstance(item, Evaluated) else item.definition
            for r in record.requires:
                if r.kind != "objectType":
                    continue
                ref = DefinitionRef(*r)
                grant = sets.path_policy and sets.path_policy(sets.access, ref)
                if not isinstance(grant, PathAccess) or grant.global_rows:
                    return "not_authorized"
                if isinstance(item, Evaluated) and item.grants.get(r.ref) != grant:
                    return "not_authorized"
                if (isinstance(item, Measured) and r.ref == item.definition.definition["objectType"]
                        and grant.plant != (DefinitionRef(*item.partition.ref) if item.partition else None)):
                    return "not_authorized"
                rights[ref] = grant
        targets = tuple(book.outputs.get(i) or (DefinitionRef(*book.refs[i]) if i in book.refs else i)
                        for i in focus if i in book.outputs or i in book.refs or i in (
                            "baseline", "quantity", "total", "difference", "balance", "count", "remaining",
                            "deducted", "matched", "unknown", "late", "available", "value", "follow_up",
                        ))
        report = cls(
            sets.access, goal_id, resumed, session.max_bytes, session.access.time_zone, tuple(session.details.values()),
            catalog, directory_signature(rows), sets.intent, tuple(sets.scope.context.items()), tuple(rights.items()),
            facts, requested, targets, partial, "", token_urlsafe(16), follow_ups,
        )
        notes, times = bind_advice(report, disclosed_notes(book, disclosed), session.details, allow_column=sets.allow_column)
        return deepcopy(replace(report, notes=notes, time_fields=times,
                                selection=_selections(facts, follow_ups, notes, times)))

    async def review_issued(self, session, issued, verify, current):
        """同一次复核按引用重取使用过的规则。不能以重跑函数替代历史回执。"""
        if session.access.time_zone != self.zone or self.selection != _selections(
            self.facts, self.follow_ups, self.notes, self.time_fields
        ):
            return 0
        if self.notes or self.time_fields:
            excerpts = {n.source.definition: n.text for n in self.notes}
            if bind_advice(self, excerpts, session.details) != (self.notes, self.time_fields):
                return 0
        rules = {}
        for fact in self.facts:
            item = fact.result
            if not isinstance(item, Evaluated):
                continue
            ref = item.rule.function.ref
            if ref not in rules:
                if not current() or "call_function" not in dict(session.access.catalog):
                    return 0
                rules[ref] = await get_rule(session.access, session.details[ref])
            if not current() or not item.matches(rules[ref]):
                return 0
        return verify(session, issued)

    def _review_pages(self, session, issued, history, current, groups):
        """按实际原件保序复查。同一页组即使用于多项核算也只消耗一份历史读取预算。"""
        remaining = history.max_requests
        cache = {}
        checked = {}
        finished = False
        with history.delegate(self.access) as token:
            if type(token) is not str or not token:
                return 0
            params = dict(application=self.access.owner.application, url=history.url, token=token,
                          max_bytes=history.max_bytes, timeout=history.timeout)

            def reread(pages, *, linked):
                nonlocal remaining
                original = groups[pages.receipt]
                if linked != (original.around is not None) or not same_record(original.result, pages) or not current():
                    raise ValueError("changed_origin")
                if pages.receipt not in cache:
                    count = len(pages.pages) + 1
                    if count > remaining:
                        raise ValueError("budget")
                    remaining -= count
                    result = reread_query(pages, linked=linked, max_requests=count, **params)
                    if (result.stop or result.requests != count or result.request_ids != pages.request_ids
                            or not same_record(result.row_scope, pages.pages[-1].row_scope) or not current()):
                        raise ValueError("changed_source")
                    cache[pages.receipt] = result
                return cache[pages.receipt]

            verified = {}
            for fact in self.facts:
                value = fact.result
                for group in fact.groups:
                    reread(group.result, linked=group.around is not None)
                if isinstance(value, ObjectSet) and any(not verified_filters(n) for n in chain(value)):
                    return 0
                if fact.origin:
                    # 按已核终点和原条件重新反查。原页内未命中的行即使重写了子集摘要也不能加入。
                    end = verified.get(fact.origin)
                    if not end or not any(same_record(fact, level) for level in end.origins()):
                        return 0
                if fact.selection and not _selection_matches(fact, verified[fact.requires[0]]):
                    return 0
                if fact.breakdown:
                    measured, parents = (verified[h] for h in fact.requires)
                    if (parents.subset or value is not parents.result or fact.breakdown.intent != self.intent
                            or not fact.breakdown.review(
                            session, issued[fact.breakdown.definition.ref], measured.result, parents.result)):
                        return 0
                elif isinstance(value, Measured):
                    if not value.review(session, issued[value.definition.ref], reread=reread):
                        return 0
                elif isinstance(value, Evaluated) and value.original:
                    original = value.original
                    ids = original.request_ids
                    if ids in checked:
                        if not same_record(original, checked[ids]):
                            return 0
                    else:
                        related = isinstance(original, RelatedVerdictResult)
                        count = 1 + len(original.pages) if related else 2
                        if not current() or remaining < count:
                            return 0
                        remaining -= count
                        read = reread_related_verdict if related else reread_verdict
                        result = read(original, max_requests=count, **params)
                        page = original.pages[-1] if related else original.body
                        if (result.stop or result.requests != count or result.request_ids != ids
                                or not same_record(result.row_scope, tuple(page["rowScope"])) or not current()):
                            return 0
                        checked[ids] = original
                elif isinstance(value, Compared):
                    first, *rest = (verified[h] for h in fact.requires)
                    if value.op == "group_total":
                        if rest or fact.comparison_source or fact.subset != first.subset:
                            return 0
                        calculated = verified_total(first, fact.operands, verified, self.catalog)
                    else:
                        left, right = comparison_operands(first, rest[0] if rest else None, fact.operands)
                        calculated = compare(left, fact.operands[0], right, fact.operands[1], value.op)
                    if not same_record(value, calculated):
                        return 0
                verified[fact.handle] = fact
            finished = True
        return int(finished and current())

    def authorized(self, service, principal) -> bool:
        """查看和接续使用相同的当前范围、路径、列与计算资格。此检查不重读原页。"""
        scope = service.scope and service.scope.expected(principal, dict(self.context))
        access = self.access
        return bool(
            scope and scope.same_terms(self.intent)
            and (not any(isinstance(f.result, Evaluated) for f in self.facts)
                 or service.allow_verdict and service.allow_verdict(access) is True)
            and (not any(isinstance(f.result, Measured) for f in self.facts)
                 or service.allow_measure and service.allow_measure(access) is True)
            and all(service.path_policy and service.path_policy(access, key) == right for key, right in self.rights)
            and all(permits_time(self, pair, service.allow_column) for pair in self.time_fields)
            and all(f.result.permits(access, scope, service.path_policy, service.value_policy, service.allow_column)
                    for f in self.facts if isinstance(f.result, ObjectSet))
        )

    def review_sources(self, access, ref, service, principal, current: Callable[[], bool]) -> bool | None:
        """一次复核共用定义和原页预算。无权查看返回 None，仍有查看权但原件失效返回 False。"""
        if (access != self.access or ref.get("status") != "ended"
                or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))):
            return None
        needs_rule = any(isinstance(f.result, Evaluated) for f in self.facts)

        def authorized():
            return current() and self.authorized(service, principal)

        visit = service.verdict_visit if needs_rule else service.measure_visit
        if not visit or not any(isinstance(f.result, ObjectSet) for f in self.facts) or not authorized():
            return None
        groups = _groups(self.facts)
        history = service.historical
        valid = self.recheck(
            visit, history, authorized, tuple(groups.values()),
            lambda session, issued: self._review_pages(session, issued, history, authorized, groups),
        )
        return bool(valid) if authorized() else None

    def read(self, access, ref, claim, service, principal, current: Callable[[], bool]) -> dict | None:
        """当前任务、核准范围、列权或判断资格变化后，原结论和依据均不能继续展示。"""
        from .interactive_delivery import project

        if claim is not None and not claim.startswith(self.prefix + "_"):
            return None
        valid = self.review_sources(access, ref, service, principal, current)
        if valid is None:
            return None
        if valid:
            if claim is None or service.object_link is None:
                return project(self, ref, claim)
            detail = project(self, ref, claim, object_link=service.object_link)
            # 取得公开别名期间原件资格也可能变化，不能把它拼到已经失效的详情中。
            return detail if current() and self.authorized(service, principal) else None
        if claim is not None:
            return None
        goal = dict(goalId=self.goal, kind="fact", coverage="unknown", gap="原记录或业务定义已无法复核，已撤回相关结论。")
        return {**ref, "readOnly": True, "endReason": "insufficient_evidence", "goals": [goal], "claims": []}
