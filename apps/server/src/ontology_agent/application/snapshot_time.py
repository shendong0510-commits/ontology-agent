"""把应用核准的快照用途绑定到本次查询。只核实实际页和逐源时点，不决定查哪个目标。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace

from ontology_agent.adapters.platform import Condition, DefinitionDetail, LinkStep, ObjectType, query_objects
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup, _link_rule
from .definition_checks import consistent_definitions
from .event_delivery import DeliveryAccess
from .group_review import reread_groups
from .grounding import DefinitionSession, InitialTask
from .historical_review import HistoricalReview
from .range_lookup import watermark_gap
from .workspace_scope import ScopeGrant


type CurrentGrant = Callable[[DeliveryAccess], ScopeGrant | None]


@dataclass(frozen=True, repr=False)
class SnapshotEvidence:
    """仅保留任务归属、原声明、派发参数和整组原页。覆盖到截止不表示当时可见。"""

    access: DeliveryAccess
    grant: ScopeGrant
    groups: tuple[QueryGroup, ...]


@dataclass(frozen=True, repr=False)
class SnapshotBinding:
    """仅由 bind_snapshot 在独占访问中签发。许可和实际条件不可拆开或用于另一任务。"""

    session: DefinitionSession
    grant: ScopeGrant
    access: DeliveryAccess
    owner: ObjectType
    where: tuple[Condition, Condition]
    _approved: Callable[[SnapshotBinding], bool]
    _starts: dict[int, tuple[SnapshotEvidence, QueryGroup]] = field(default_factory=dict, init=False)

    @property
    def column(self) -> DefinitionDetail:
        """起点首读必须投影快照原值，不能凭筛选条件推断每一行都满足。"""
        return self.where[1].property

    def _active(self) -> bool:
        session = self.session
        if not self._approved(self) or session.check():
            return False
        directory = session.directory
        if not directory or directory.stop:
            return False
        rows = dict(zip(directory.refs, directory.items, strict=True))
        return (
            all(session.details.get(d.ref) is d for d in (
                self.owner.detail, self.owner.primary_key, self.where[0].property, self.column,
            ))
            and consistent_definitions(session, rows, session.details) is None
        )

    def _pages(self, group: QueryGroup, *, global_target: bool) -> bool:
        """复用 PA09 的整页原件检查。显式核准的主数据终点才可按全域行权核实。"""
        start = self.owner.name
        target = group.around.target.name if group.around else start
        types = {start, target}
        stamp = self.where[1].value
        terms = self.grant.terms
        columns = {d.ref.ref.partition(".")[2] for d in group.select}
        _original(group.result, group.around is not None)
        for page in group.result.pages:
            if (
                page.release != self.session.access.release or page.issues or page.withheld
                or page.missing_keys or page.unlinked
                or len(page.row_scope) != len(types) or {row["objectType"] for row in page.row_scope} != types
                or len(page.freshness) != len(types) or {row["objectType"] for row in page.freshness} != types
            ):
                return False
            for row in page.row_scope:
                if global_target and row["objectType"] != start and row["rows"] == "all":
                    continue
                if row["rows"] != "plants" or row.get("plants") != [terms.plant]:
                    return False
            for water in page.freshness:
                # 回看出处仍取主观察的核准依据。实时查询不能因存在快照字段而自动豁免陈旧。
                cutoff = terms.review_cutoff
                at = terms.as_of
                if water["objectType"] == start:
                    at = stamp
                    if cutoff:
                        cutoff = replace(cutoff, cutoff=stamp)
                if watermark_gap(water, event_instant(at), cutoff):
                    return False
            for row in page.items:
                if row["objectType"] != target or row["properties"].keys() != columns:
                    return False
                if not group.around:
                    raw = row["properties"][self.column.ref.ref.partition(".")[2]]
                    if event_instant(raw) != event_instant(stamp):
                        return False
        return True

    def _definitions(self, group: QueryGroup) -> bool:
        """新访问的请求号可以改变，定义、依赖、起止方向和带版属性不能改变。"""
        if (
            group.start.detail.ref != self.owner.detail.ref or group.start.primary_key.ref != self.owner.primary_key.ref
            or not group.where or tuple((c.property.ref, c.op, c.value) for c in group.where[:2])
            != tuple((c.property.ref, c.op, c.value) for c in self.where)
        ):
            return False
        docs = self.session.details
        required = [group.start.detail, group.start.primary_key, *group.select, *(c.property for c in group.where)]
        if step := group.around:
            required.extend((step.link, step.target.detail, step.target.primary_key))
            target = ObjectType(docs[step.target.detail.ref], docs[step.target.primary_key.ref])
            current = replace(step, target=target, link=docs[step.link.ref])
            _link_rule(self.session, self.owner, current, step.direction)
        return all(
            same_record(replace(docs[d.ref], request_id=d.request_id), d) for d in required
        )

    def _check(self, evidence: SnapshotEvidence, *, live: bool, global_target: bool) -> bool:
        """首组核原值，关联仅使用原组已核实的键。重读时新访问签发的定义须与原版内容一致。"""
        if (
            evidence.access != self.access or evidence.grant != self.grant or not self._active()
            or len(evidence.groups) not in (1, 2) or type(global_target) is not bool
        ):
            return False
        sdk = self.session.access
        first = evidence.groups[0]
        kind = key_type(sdk, self.owner)
        for index, group in enumerate(evidence.groups):
            if (group.around is not None) != bool(index) or not self._definitions(group):
                return False
            if step := group.around:
                if (
                    self.grant.snapshot_for(step.target.name) or group.where != first.where
                    or group.result.receipt == first.result.receipt
                    or not set(group.result.request_ids).isdisjoint(first.result.request_ids)
                ):
                    return False
                origins = {key_value(kind, r["key"]) for p in first.result.pages for r in p.items}
                keys = {key_value(kind, k) for k in group.keys}
                actual = {key_value(kind, r["from"]) for p in group.result.pages for r in p.items}
                if not keys or None in keys or keys != actual or not keys <= origins:
                    return False
            elif self.column.ref not in {d.ref for d in group.select}:
                return False
            if (
                not self._pages(group, global_target=global_target)
                or group.result.pages[0].data_snapshot != first.result.pages[0].data_snapshot
                or live and (group.result.receipt not in sdk._directory.receipts
                             or group.result.pages[0].data_snapshot != sdk.data_snapshot)
            ):
                return False
        return True

    def _original_start(self, proof: SnapshotEvidence | None) -> QueryGroup | None:
        """回执号本身无法证明借用的键确在原页。等待前后都核签发身份和独立底稿。"""
        issued = self._starts.get(id(proof))
        if issued and issued[0] is proof and same_record((issued[1],), proof.groups):
            return issued[1]
        return None

    async def read(
        self, *, select: tuple[DefinitionDetail, ...], max_pages: int, max_rows: int,
        page_size: int | None = None, where: tuple[Condition, ...] = (), keys: tuple[str | int, ...] | None = None,
        around: LinkStep | None = None, origin: SnapshotEvidence | None = None, global_target: bool = False,
    ) -> SnapshotEvidence | str:
        """发起一组已选定的只读查询。关联的 where 只限制起点，不能借终点同名列证明起点时刻。"""
        if not self._active():
            return "stale"
        if type(select) is not tuple or type(where) is not tuple or keys is not None and type(keys) is not tuple:
            return "invalid_request"
        sdk = self.session.access
        if around:
            start = self._original_start(origin)
            if not start or self.grant.snapshot_for(around.target.name) or where or not keys:
                return "invalid_link"
            kind = key_type(sdk, self.owner)
            available = {key_value(kind, r["key"]) for p in start.result.pages for r in p.items}
            if not {key_value(kind, k) for k in keys} <= available:
                return "wrong_keys"
            try:
                _link_rule(self.session, self.owner, around, around.direction)
            except (ReadFailure, ValueError):
                return "invalid_link"
            where = start.where
        else:
            if origin is not None or any(c.property.ref in {f.property.ref for f in self.where} for c in where):
                return "invalid_condition"
            where = self.where + where
            if self.column not in select:
                select = (*select, self.column)
        result = await query_objects(
            sdk, self.owner, select=select, where=where, keys=keys, around=around,
            max_pages=max_pages, max_rows=max_rows, page_size=page_size,
        )
        if result.stop:
            return result.stop
        group = QueryGroup(self.owner, keys or (), select, result, around, where)
        evidence = SnapshotEvidence(self.access, self.grant, (start, group) if around else (group,))
        try:
            if not self._check(evidence, live=True, global_target=global_target):
                return "unverified"
            if around and self._original_start(origin) is not start:
                return "stale"
            proof = replace(evidence, groups=deepcopy(evidence.groups))
            if not around:
                self._starts[id(proof)] = proof, group
            return proof
        except (ValueError, TypeError, KeyError, ReadFailure):
            return "unverified"

    def matches(self, evidence: SnapshotEvidence, *, global_target: bool = False) -> bool:
        """仅核实原件上的声明和页链。组合查看还必须在同次历史委托内重读这些页。"""
        try:
            return self._check(evidence, live=False, global_target=global_target)
        except (ValueError, TypeError, KeyError, ReadFailure):
            return False

    def reread(self, evidence: SnapshotEvidence, history: HistoricalReview, *, global_target: bool = False) -> bool:
        """用当前定义和一次 REST 委托逐组复核。仅证明原页可复核，展示权仍由交付端判断。"""
        try:
            groups = deepcopy(evidence.groups)

            def unchanged() -> bool:
                return self._active() and same_record(groups, evidence.groups)

            if not self.matches(evidence, global_target=global_target):
                return False
            return reread_groups(groups, history, self.access, unchanged) == len(groups)
        except Exception:
            return False


def bind_snapshot(
    session: DefinitionSession, grant: ScopeGrant, owner: ObjectType, plant: DefinitionDetail, *,
    access: DeliveryAccess, current: CurrentGrant,
) -> SnapshotBinding | None:
    """用已确定目标和同批取齐的定义绑定。current 须按原任务重核权限并返回 WorkspaceScope.expected。"""
    scope = grant.snapshot_for(owner.name)
    sdk, task = session.access, session.view
    if not scope or session.check() or not isinstance(task, InitialTask):
        return None
    column = next((d for ref, d in session.details.items() if DefinitionRef(*ref) == scope.property), None)
    if not column or column.definition.get("baseType") != "timestamp" or plant.definition.get("baseType") != "string":
        return None
    where = Condition(plant, "eq", grant.terms.plant), Condition(column, "eq", grant.context[scope.field])

    def approved(candidate: SnapshotBinding) -> bool:
        # 条件只能用这里依据核准声明构造的那一份。替换分区、时间或任务后必须重新签发。
        return (
            candidate.where is where and candidate.owner is owner and candidate.grant is grant
            and candidate.session is session and candidate.access is access and session.view is task
            and (task.task_id, task.authorization) == (access.owner.run_id, access.authorization)
            and (sdk._application, sdk._ontology) == (access.owner.application, access.owner.ontology)
            and current(access) == grant
        )

    binding = SnapshotBinding(session, grant, access, owner, where, approved)
    try:
        key_type(sdk, owner)
        _filters(sdk, owner, where)
        return binding if binding._active() else None
    except ReadFailure:
        return None
