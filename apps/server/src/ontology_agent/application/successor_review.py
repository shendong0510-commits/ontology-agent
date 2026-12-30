"""按同一任务逐组复核关联判断。关键原件失效时停止，独立附加资料按各自权限收回。"""

from collections.abc import Callable
from dataclasses import dataclass

from ontology_agent.adapters.platform import (
    CatalogRef, DefinitionDetail, ObjectType, RelatedVerdictResult, reread_query, reread_related_verdict,
)
from ontology_agent.adapters.platform.related_rule import bind_related_rule
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .business_sources import BusinessSources, display_access
from .event_delivery import DeliveryAccess
from .group_review import GroupReport, directory_signature
from .historical_review import HistoricalReview
from .path_plan import PathPolicy
from .published_event import EventIntent
from .successor_plan import SuccessorPlan
from .successor_reads import Record, Successors
from .verdict_review import VerdictVisit


def auxiliary_rows(plan: SuccessorPlan, rows: dict) -> dict[CatalogRef, dict]:
    """只允许目录减少已选附加端及其列和连接。新增候选或规则依赖变化仍要重新判定整问。"""
    targets = {e.link.target.name for e in plan.supplements}
    links = {e.link.link.ref for e in plan.supplements}
    return {
        ref: data for ref, data in rows.items() if ref in links or ref.kind == "objectType" and ref.ref in targets
        or ref.kind == "property" and data["objectType"] in targets
    }


@dataclass(frozen=True, repr=False)
class SuccessorReport(GroupReport):
    """只留本次决定所用的原件。每次查看都要重签定义、规则和时间用途，不能使用上次的可见结论。"""

    plan: SuccessorPlan
    intent: EventIntent
    groups: dict[str, Record]
    skipped: dict[str, str]
    auxiliary: dict[CatalogRef, dict]
    reason = "delivered"

    def review_definitions(self, rows: dict) -> tuple[DefinitionDetail, ...]:
        """旧目录只参与摘要比较。失去的定义不能重新签发，也不能用旧列回查相应原件。"""
        missing = self.auxiliary.keys() - rows.keys()
        if directory_signature(rows | {r: self.auxiliary[r] for r in missing}) != self.directory:
            return ()
        return tuple(d for d in self.definitions if d.ref not in missing)

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, policy: PathPolicy | None,
    ) -> dict | None:
        """重建上一步实际交给下一步的键。每组仅回看一次，核对补读时不用旧连接重新查行。"""
        from .successor_delivery import present

        plan = self.plan
        if (
            not policy or access != self.access or not current() or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim is not None and not claim.startswith(self.goal + "_")
        ):
            return None

        rights = {r: policy(access, r) for r, _ in plan.permissions}
        allowed = {}
        for owner, old in plan.permissions:
            if grant := display_access(old, rights[owner], check_parties=True):
                allowed[owner.ref] = grant
        # 两项聚合都依赖整张函数回执，任一输入的行权或时间用途变化都不能只删去该输入。
        if not plan.related.types <= allowed.keys():
            return None

        def authorized():
            return current() and all(
                policy(access, r) == grant for r, grant in rights.items() if r.ref in plan.related.types
            )

        def extra_allowed(read):
            owner = read.link.target.name
            if owner not in visible or policy(access, visible[owner]) != rights[visible[owner]]:
                return False
            if read is plan.context:
                # 另有可显示列不代表仍能显示名称。改为人员或组织用途后也不能继续用作普通参照。
                field, = plan.columns[owner]
                return not rights[visible[owner]].party_names and DefinitionRef(*field.ref) in allowed[owner].display
            return True

        visible = {r.ref: r for r in rights if r.ref in allowed and allowed[r.ref].display}
        replay = Successors(plan, self.intent, extra_allowed=extra_allowed)
        replay.permissions = allowed
        failure = None

        def verify(session, rule):
            nonlocal failure
            details = session.details
            owner = plan.collection.target
            fresh = bind_related_rule(
                session.access, rule, ObjectType(details[owner.detail.ref], details[owner.primary_key.ref]),
                tuple(details.values()), plan.related.output, plan.related.duration, event_instant(self.intent.as_of),
                plan.time_roles,
            )
            if fresh.types != plan.related.types or not authorized():
                return 0
            with history.delegate(access) as token:
                if type(token) is not str or not token:
                    return 0
                remaining = history.max_requests
                while replay.due:
                    name = replay.stage
                    if name not in self.groups:
                        replay.skip(self.skipped.get(name, "incomplete"))
                        continue
                    original = self.groups[name]
                    if name.startswith("extra/"):
                        link = original.around
                        required = (link.link, link.target.detail, link.target.primary_key, *original.select)
                        if any(d.ref not in details for d in required):
                            replay.skip("denied")
                            continue
                    if not authorized():
                        return 0
                    # 主判断只依赖前三组。补读若未发出或只读了回执，剩余额度仍可用于独立分支。
                    reason, used = _reread(original, access, history, token, remaining)
                    remaining -= used
                    if reason:
                        if replay.required:
                            source = {"origin": "指定对象", "members": "关联记录", "verdict": "判断依据"}[name]
                            cause = {"denied": "当前无权查看", "changed": "原记录已变化，不能沿用",
                                     "scope_changed": "可见范围已变，不能沿用"}.get(reason, "暂时无法复核")
                            failure = f"{cause}{source}，已收回相关判断。"
                            return 0
                        replay.skip(reason)
                        continue
                    try:
                        replay.accept(original)
                    except QuantityGap:
                        if replay.required:
                            return 0
                        replay.skip("changed")
                return int(authorized())

        ok = self.recheck(visit, history, authorized, tuple(self.groups.values()), verify, rule=plan.rule, required=3)
        if not authorized():
            return None
        # 查看后续原件期间，已查过的独立关联仍可能撤权。只收回它的展示和引用。
        for i, read in enumerate(plan.supplements):
            if not extra_allowed(read):
                replay.skipped[f"extra/{i}"] = "denied"
                if read is plan.context:
                    replay.names.clear()
        display = BusinessSources(self.definitions, allowed)
        return present(self.goal, ref, claim, replay if ok else None, self.zone, failure, display)


def _reread(
    record: Record, access: DeliveryAccess, history: HistoricalReview, token: str, remaining: int,
) -> tuple[str | None, int]:
    """函数和对象各自复核原件。预算须够读完整组，返回值保留失败前实际用掉的请求数。"""
    function = isinstance(record, RelatedVerdictResult)
    original = record if function else record.result
    count = 1 + len(original.pages)
    if count > remaining:
        return "budget", 0
    params = dict(application=access.owner.application, url=history.url, token=token,
                  max_requests=count, max_bytes=history.max_bytes, timeout=history.timeout)
    if function:
        checked = reread_related_verdict(original, **params)
        expected = tuple(original.pages[-1]["rowScope"])
    else:
        checked = reread_query(original, linked=record.around is not None, **params)
        expected = original.pages[-1].row_scope
    if checked.stop:
        return checked.stop, checked.requests
    if checked.requests != count or checked.request_ids != original.request_ids:
        return "changed", checked.requests
    return (None if same_record(checked.row_scope, expected) else "scope_changed"), checked.requests
