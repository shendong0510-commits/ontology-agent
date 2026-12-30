"""重核集合整批依据。查看只重读原始页，不能重新发起业务查询替代原记录。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from secrets import token_urlsafe

from ontology_agent.adapters.platform import ObjectType, VerdictResult, reread_verdict
from ontology_agent.agent.delivery import same_record

from .anchored_quantity import QueryGroup
from .event_delivery import DeliveryAccess
from .group_review import GroupReport, reread_groups
from .historical_review import HistoricalReview
from .object_plan import ValuePolicy
from .object_values import allowed, global_target
from .path_plan import PathPolicy
from .published_event import EventIntent
from .row_delivery import project
from .row_filter import FilteredRow, FilterReads
from .row_filter_delivery import project_filter
from .row_filter_plan import FilterPlan
from .row_plan import RowPlan
from .row_reads import RowFact, RowReads, snapshot_rows
from .snapshot_time import SnapshotEvidence, bind_snapshot
from .verdict_review import VerdictVisit


@dataclass(frozen=True, repr=False)
class RowReport(GroupReport):
    """按真实终点签发结论编号。范围为空或部分来源未关联时，同样保留相应依据。"""

    plan: RowPlan
    intent: EventIntent
    groups: tuple[QueryGroup, ...]
    proof: SnapshotEvidence | None
    items: tuple[RowFact, ...] | tuple[FilteredRow, ...]
    ids: tuple[str, ...]
    original: VerdictResult | None = None
    confirmed: FilterPlan | None = None
    reason: str = field(default="delivered", init=False)

    @classmethod
    def issue(cls, header, plan, intent, records: RowReads | None, proof: SnapshotEvidence | None):
        """快照委托已保存原件，普通页组在交付时冻结，避免借用已结束的授权访问。"""
        if isinstance(records, FilterReads):
            # 已确认条件和执行记录分存。空集只有范围依据，不虚构一次函数调用。
            items = records.filtered()
            ids = tuple(token_urlsafe(16) for _ in range(max(1, len(items))))
            return cls(*deepcopy(header), deepcopy(plan), intent, deepcopy(tuple(records.groups)), None,
                       items, ids, deepcopy(records.original), deepcopy(plan))
        if proof:
            groups, items = proof.groups, snapshot_rows(plan, proof.groups)
        else:
            groups, items = deepcopy(tuple(records.groups)), records.outcomes()
        ids = tuple(token_urlsafe(16) for _ in items)
        return cls(*deepcopy(header), deepcopy(plan), intent, groups, proof, items, ids)

    def permits(self, policy: ValuePolicy | None) -> bool:
        return not self.plan.snapshot or allowed(self.plan.snapshot, self.access, policy)

    def _filtered(self, session, history, current) -> int:
        """复核使用原函数回执的唯一页，余量必须足以覆盖全部对象页及其回执。"""
        if not same_record(self.confirmed, self.plan) or session.access.time_zone != self.zone:
            return 0
        cost = sum(1 + len(g.result.pages) for g in self.groups) + (2 if self.original else 0)
        if history.max_requests < cost:
            return 0
        replay = FilterReads(self.plan, self.intent)
        replay.accept(self.groups[0])
        if self.original:
            replay.verify(self.original)
        for group in self.groups[1:]:
            replay.accept(group)
        if not same_record(replay.filtered(), self.items):
            return 0
        if reread_groups(self.groups, history, self.access, current) != len(self.groups):
            return 0
        if not self.original:
            return int(current())
        if not current():
            return 0
        with history.delegate(self.access) as token:
            if type(token) is not str or not token:
                return 0
            result = reread_verdict(
                self.original, application=self.access.owner.application, url=history.url, token=token,
                max_requests=2, max_bytes=history.max_bytes, timeout=history.timeout,
            )
        return int(not result.stop and result.requests == 2 and result.request_ids == self.original.request_ids
                   and same_record(result.row_scope, tuple(self.original.body["rowScope"])) and current())

    def _verify(self, session, history, current):
        """原记录的范围、每一跳的出发键和所有列须同时成立，漏掉任一来源便撤下整份名单。"""
        plan = self.plan
        if self.proof:
            docs = session.details
            owner = ObjectType(docs[plan.owner.detail.ref], docs[plan.owner.primary_key.ref])
            binding = bind_snapshot(
                session, self.proof.grant, owner, docs[plan.snapshot.plant.ref], access=self.access,
                current=lambda access: self.proof.grant if access == self.access and current() else None,
            )
            start = self.groups[0]
            if (not binding or start.keys or len(start.where) != 2 or self.groups != self.proof.groups
                    or tuple(d.ref for d in start.select) != tuple(dict.fromkeys(
                        d.ref for d in (*plan.select, binding.column)
                    )) or not binding.reread(self.proof, history, global_target=global_target(plan.snapshot))):
                return 0
            items = snapshot_rows(plan, self.groups)
        else:
            replay = RowReads(plan, self.intent)
            for group in self.groups:
                replay.accept(group)
            items = replay.outcomes()
            if reread_groups(self.groups, history, self.access, current) != len(self.groups):
                return 0
        return int(same_record(items, self.items))

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, policy: PathPolicy | None,
    ) -> dict | None:
        """每次查看按原任务重核当前各端许可。失权后不投影旧对象名和原值。"""
        if (access != self.access or ref.get("status") != "ended"
                or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
                or claim is not None and claim not in self.ids):
            return None

        def authorized():
            return current() and all(policy and policy(access, r) == right for r, right in self.plan.permissions)

        if isinstance(self.plan, FilterPlan):
            valid = self.recheck(visit, history, authorized, self.groups,
                                 lambda session, rule: self._filtered(session, history, authorized),
                                 rule=self.plan.rule)
        else:
            valid = self.recheck(visit, history, authorized, self.groups,
                                 lambda session: self._verify(session, history, authorized))
        if not authorized():
            return None
        if not valid:
            if claim is not None:
                return None
            gap = ("无法复核原记录或判断依据，已撤回这组结果。" if self.confirmed
                   else "无法复核原记录的范围、关联或字段，已撤回这组结果。")
            goal = dict(goalId=self.goal, kind="fact", coverage="unknown", gap=gap)
            return {**ref, "readOnly": True, "endReason": "insufficient_evidence", "goals": [goal], "claims": []}
        return project_filter(self, ref, claim) if self.confirmed else project(self, ref, claim)
