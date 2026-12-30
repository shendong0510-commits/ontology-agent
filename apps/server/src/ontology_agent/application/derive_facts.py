"""把当前任务已核对象交给口径、判断和比较。临时编号由调用方解析，原件与业务键留在服务端。"""

from collections.abc import Callable
from dataclasses import dataclass

from ontology_agent.adapters.platform import CatalogRef, MeasureItem, ObjectType
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _projection
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import EventPlantScope, event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .derive_compare import Compared, Field, Origin, compare
from .derive_measure import Measured, measure
from .derive_rule import Evaluated, evaluate
from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .measure_goals import MeasureCatalog
from .measure_lookup import check_pages, key, rows
from .object_plan import ValueAccess
from .object_sets import ObjectSet, ObjectSets
from .path_plan import PathAccess
from .published_event import EventIntent
from .workspace_scope import ScopeGrant

type Key = str | int


@dataclass(frozen=True, repr=False)
class Source:
    """调用方已核准的集合子集。沿上游回溯时始终用键，不能用显示名或数组位置拼接。"""

    owner: ObjectType
    group: QueryGroup
    keys: tuple[Key, ...]
    origins: tuple[Origin, ...] = ()
    incomplete: bool = False
    original: ObjectSet | None = None

    @classmethod
    def from_set(cls, source: ObjectSet) -> Source:
        """保留上游的来源映射。全部筛空或前一步为空时，不制造一次没有发生的读取。"""
        origins, incomplete = [], False
        current = source
        ancestor = source.parent
        while ancestor:
            incomplete |= any(reason == "unresolved" for _, reason in current.gaps)
            if ancestor.groups:
                links = source.ancestors(ancestor)
                origins.append(Origin(ancestor.owner, ancestor.groups[-1].result.receipt, ancestor.keys,
                                      tuple(links.items())))
            current = ancestor
            ancestor = ancestor.parent
        if not source.groups:
            raise QuantityGap("invalid_source")
        return cls(source.owner, source.groups[-1], source.keys, tuple(origins), incomplete, source)

    def records(self) -> dict[Key, dict]:
        """同一对象经多条边命中只计一次。只要重合的原值冲突，就没有可交付的唯一事实。"""
        found = {}
        for row in rows(self.group):
            pk = key(self.owner, row["key"])
            props = row["properties"]
            if row["objectType"] != self.owner.name or not same_record(found.setdefault(pk, props), props):
                raise QuantityGap("conflict")
        if len(set(self.keys)) != len(self.keys) or not set(self.keys) <= found.keys():
            raise QuantityGap("wrong_keys")
        return {pk: found[pk] for pk in self.keys}


class Derivations:
    """一次任务共用对象读取的授权、页行与回查额度。返回可回看的核算原件或可纠正的停因。"""

    def __init__(
        self, session: FirstLookup, access: DeliveryAccess, intent: EventIntent, scope: ScopeGrant | None,
        check: Callable[[], str | None], history: int, catalog: MeasureCatalog, *, sets: ObjectSets,
    ):
        self.session, self.access, self.intent, self.scope = session, access, intent, scope
        self.check, self.history, self.catalog, self.sets = check, history, catalog, sets
        self.plant = EventPlantScope(intent.plant, intent.plant_source, intent.plant_version, "plant")
        self.rules = {}

    def current(self) -> None:
        """等待定义或平台回执后复核当前委托。不能在另一用户、任务或时区下沿用签发原件。"""
        session = self.session
        if stop := self.sets.check() or self.check():
            raise QuantityGap(stop)
        if (
            not session.access.data_snapshot or self.sets.session is not session or self.sets.access != self.access
            or self.sets.scope != self.scope or self.sets.intent != self.intent
        ):
            raise QuantityGap("missing_scope")

    def rights(self, ref: CatalogRef) -> PathAccess | ValueAccess:
        """快照使用独立的分区与全域关联授权，普通关联端允许没有用于直接筛选的分区列。"""
        if self.scope and self.scope.snapshot_for(ref.ref):
            policy = self.sets.value_policy
            grant = policy and policy(self.access, DefinitionRef(*ref))
            if type(grant) is not ValueAccess or grant.plant.ref.partition(".")[0] != ref.ref:
                raise QuantityGap("not_authorized")
            return grant
        policy = self.sets.path_policy
        grant = policy and policy(self.access, DefinitionRef(*ref))
        if type(grant) is not PathAccess or type(grant.global_rows) is not bool or grant.global_rows and grant.plant:
            raise QuantityGap("not_authorized")
        return grant

    def scoped(self, refs, *, source: Source | None = None) -> dict[str, PathAccess]:
        """现有发布核量和判断核验器要求各参与端具有同一分区，不能套用独立快照口径。"""
        self.current()
        # 等待调用时，首读列或上游关系可能已撤权。判断和核量自身的定义覆盖不到这些权限。
        if source and source.original and (stop := self.sets._source(source.original)):
            raise QuantityGap(stop)
        types = tuple(r for r in refs if r.kind == "objectType")
        if self.scope and not self.scope.ordinary(*(r.ref for r in types)):
            raise QuantityGap("snapshot_required")
        grants = {r.ref: self.rights(r) for r in types}
        if not grants or any(grant.global_rows for grant in grants.values()):
            raise QuantityGap("not_authorized")
        return grants

    def validate(self, source: Source) -> None:
        """重核末组签发、完整性及被选键。来源路径和筛选条件由对象集合保留并随交付重新核验。"""
        self.current()
        sdk, owner, group = self.session.access, source.owner, source.group
        if original := source.original:
            # 原集合已逐层核对范围和快照。沿用它的签发身份和底稿，不能从原页还原被筛掉的键。
            if stop := self.sets._source(original):
                raise QuantityGap(stop)
            if source.owner != original.owner or group is not original.groups[-1] or source.keys != original.keys:
                raise QuantityGap("wrong_keys")
            return
        kind = key_type(sdk, owner)
        if type(source.keys) is not tuple or any(
            type(k) not in (str, int) or key_value(kind, k) != k for k in source.keys
        ):
            raise QuantityGap("wrong_keys")
        grant = self.rights(owner.detail.ref)
        if not group or group.result.receipt not in sdk._directory.receipts:
            raise QuantityGap("invalid_source")
        _original(group.result, bool(group.around))
        first = group.result.pages[0]
        if (first.release, first.data_snapshot) != (sdk.release, sdk.data_snapshot):
            raise QuantityGap("stale")
        if (group.around.target if group.around else group.start) != owner:
            raise QuantityGap("wrong_origin")
        rights = {owner.name: grant}
        if group.around:
            rights[group.start.name] = self.rights(group.start.detail.ref)
        global_types = frozenset(name for name, g in rights.items() if isinstance(g, PathAccess) and g.global_rows)
        snapshot = None
        records = source.records()
        for name, permission in rights.items():
            if isinstance(permission, ValueAccess):
                stamp = self.scope.snapshot_for(name)
                snapshot = name, self.scope.context[stamp.field]
                if owner.name in global_types and DefinitionRef(*owner.detail.ref) not in permission.global_targets:
                    raise QuantityGap("not_authorized")
                if owner.name == name:
                    # 核对实际快照列，不能仅凭水位覆盖就拿另一批时点的行参与计算。
                    field = stamp.property.ref.partition(".")[2]
                    if not any(DefinitionRef(*d.ref) == stamp.property for d in group.select) or any(
                        event_instant(record.get(field)) != event_instant(snapshot[1]) for record in records.values()
                    ):
                        raise QuantityGap("scope_mismatch")
        check_pages(group, self.intent, global_types=global_types, snapshot=snapshot)
        columns = _projection(sdk, owner, group.select)
        if any(props.keys() != columns.keys() for props in records.values()):
            raise QuantityGap("missing_column")

    async def measure(self, source: Source, definition: MeasureItem) -> Measured | str:
        """只执行当前目录核准的发布量。已证实的空主体和有主体但没有明细的结果不同。"""
        try:
            self.validate(source)
            return await measure(self, source, definition)
        except (QuantityGap, ReadFailure, AttributeError, KeyError, TypeError, ValueError) as error:
            return _stop(error)

    async def evaluate(self, source: Source, definition: CatalogRef) -> Evaluated | str:
        """按实键调用函数，保留同一份原件中能独立核准的每项输出。"""
        try:
            self.validate(source)
            return await evaluate(self, source, definition)
        except (QuantityGap, ReadFailure, AttributeError, KeyError, TypeError, ValueError, IndexError) as error:
            return _stop(error)

    def compare(
        self, left: Source | Measured | Evaluated, field: Field = None,
        right: Source | Measured | Evaluated | None = None, other: Field = None, op: str = "equal",
    ) -> Compared | str:
        """仅对当前实键和签发字段计算。缺少共同来源时交回缺口，供调用方沿已查对象补证。"""
        try:
            for side in (left, right):
                if side is not None:
                    self.validate(side.source if isinstance(side, (Measured, Evaluated)) else side)
                    if isinstance(side, (Measured, Evaluated)):
                        side.current(self)
            return compare(left, field, right, other, op)
        except (QuantityGap, ReadFailure, AttributeError, KeyError, TypeError, ValueError) as error:
            return _stop(error)


def _stop(error: Exception) -> str:
    """未知原件格式统一给出缺证，禁止把平台行或异常消息直接反馈给模型。"""
    if isinstance(error, QuantityGap):
        return str(error)
    return error.stop if isinstance(error, ReadFailure) else "incomplete"
