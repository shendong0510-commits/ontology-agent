"""把对象集每一步绑定到当前发布、独立授权及其分区和时点。只在完整路径通过后才允许读实例。"""

from collections.abc import Callable
from dataclasses import dataclass

from ontology_agent.adapters.platform import CatalogRef, Condition, DefinitionDetail, ObjectType
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform.query import _filters, _projection, _value
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .goal_intake import _primary, _unit_ref, _value_columns
from .interactive_observations import rejected_range
from .object_plan import ValueAccess, ValuePolicy
from .path_plan import PathAccess, PathPolicy
from .published_event import EventIntent
from .row_plan import identity_columns
from .set_filters import Predicate, SetFilter, bind_filters
from .workspace_scope import ScopeGrant


type ColumnPolicy = Callable[[DeliveryAccess, DefinitionRef], bool]


def _scope_record(scope: ScopeGrant) -> tuple:
    """范围只保留可复核的声明值，不能把运行时授权回调带入回看记录。"""
    return tuple(sorted(scope.context.items())), scope.terms, scope.source, scope.version, scope.snapshots


@dataclass(frozen=True, repr=False)
class SetPermit:
    """逐层保存使用过的声明。独立列许可不能替代本类型的行权或快照用途。"""

    access: DeliveryAccess
    scope: tuple
    owner: DefinitionRef
    right: PathAccess | ValueAccess
    additional: tuple[DefinitionRef, ...]

    def permits(
        self, access: DeliveryAccess, scope: ScopeGrant, path_policy: PathPolicy | None,
        value_policy: ValuePolicy | None, allow_column: ColumnPolicy | None,
    ) -> bool:
        """首读、补列、沿边继续和历史回看均重核当时实际使用的许可。"""
        policy = value_policy if isinstance(self.right, ValueAccess) else path_policy
        return bool(
            policy and access == self.access and type(scope) is ScopeGrant and _scope_record(scope) == self.scope
            and same_record(policy(access, self.owner), self.right)
            and all(allow_column and allow_column(access, field) is True for field in self.additional)
        )

    @property
    def global_rows(self) -> bool:
        return isinstance(self.right, PathAccess) and self.right.global_rows


@dataclass(frozen=True, repr=False)
class SetPlan:
    """按本次操作需要的字段一次取齐定义。系统限定与模型条件分开，关联查询只下推起点限定。"""

    permit: SetPermit
    primary: DefinitionRef
    display: tuple[DefinitionRef, ...]
    columns: tuple[DefinitionRef, ...]
    restrictions: tuple[Predicate, ...]
    predicates: tuple[Predicate, ...]
    units: tuple[tuple[DefinitionRef, DefinitionRef | None], ...]

    def required(self) -> tuple[DefinitionRef, ...]:
        return (self.permit.owner, self.primary, *self.columns, *(c.field for c in self.restrictions))

    def bind(
        self, session: FirstLookup, docs: dict[DefinitionRef, DefinitionDetail], *, fixed: bool = False,
    ) -> tuple[ObjectType, tuple[DefinitionDetail, ...], tuple[Condition, ...]]:
        """以当前访问的原件核实主键、投影和可下推条件。同行单位必须与量值同版且同属主。"""
        owner = ObjectType(docs[self.permit.owner], docs[self.primary])
        key_type(session.access, owner)
        columns = tuple(docs[r] for r in self.columns) or (owner.primary_key,)
        _projection(session.access, owner, columns)
        for field, unit in self.units:
            if not _value_columns(owner, docs[field], docs.get(unit)):
                raise QuantityGap("missing_unit")
        # 固定成员须先证明整批仍可读取。下推用户筛选会混淆漏回的键与本轮排除的键。
        filters = self.restrictions if fixed else (*self.restrictions, *self.predicates)
        terms = tuple(
            c for p in dict.fromkeys(filters)
            if (c := p.condition(docs[p.field])) is not None
        )
        if terms:
            _filters(session.access, owner, terms)
        return owner, columns, terms


def _restrictions(
    session: FirstLookup, owner: DefinitionRef, rows: dict, props: dict, grant: ScopeGrant,
    intent: EventIntent, right: PathAccess | ValueAccess,
) -> tuple[Predicate, ...]:
    """只对标明业务日用途的编号类型补日界。快照严格取该对象获准的独立时点。"""
    terms = []
    if "scopedIdentifier" in rows[owner]:
        declaration = rows[owner]["scopedIdentifier"]
        if type(declaration) is not dict:
            raise QuantityGap("invalid_range")
        day = props.get(declaration.get("businessDate"))
        if (
            right.plant is None or declaration.get("plant") != right.plant.ref or not day
            or rows[day].get("objectType") != owner.ref or rows[day].get("baseType") != "date"
            or rows[day].get("filterable") is not True
        ):
            raise QuantityGap("invalid_range")
        zone = session.directory_zone(session.view.zone)
        date = intent.business_date(zone.key) if zone else None
        if not date:
            raise QuantityGap("invalid_day")
        terms.append(Predicate(day, "eq", date))
    if right.plant is not None:
        doc = rows[right.plant]
        if doc.get("baseType") != "string" or doc.get("filterable") is not True:
            raise QuantityGap("missing_scope")
        terms.append(Predicate(right.plant, "eq", intent.plant))
    if stamp := grant.snapshot_for(owner.ref):
        at = grant.context.get(stamp.field)
        doc = rows.get(stamp.property, {})
        if (
            not right.plant or doc.get("objectType") != owner.ref or doc.get("baseType") != "timestamp"
            or doc.get("filterable") is not True or event_instant(at) is None
            or event_instant(at) > event_instant(intent.as_of)
        ):
            raise QuantityGap("snapshot_required")
        terms.append(Predicate(stamp.property, "eq", at))
    return tuple(terms)


def plan_set(
    session: FirstLookup, catalog: dict[CatalogRef, dict], rows: dict[DefinitionRef, dict],
    access: DeliveryAccess, intent: EventIntent, scope: ScopeGrant, path_policy: PathPolicy | None,
    value_policy: ValuePolicy | None, allow_column: ColumnPolicy | None, owner: DefinitionRef,
    select: tuple[DefinitionRef, ...], where: tuple[SetFilter, ...], *, linked: bool,
    inherited: tuple[SetFilter, ...] = (),
) -> SetPlan:
    """先核准每一列的用途和所属类型。显示许可只附带业务标识，不会把整份获准列清单交给模型。"""
    if type(owner) is not DefinitionRef or owner.kind != "objectType" or owner not in rows:
        raise QuantityGap("invalid_field")
    stamp = scope.snapshot_for(owner.ref)
    policy = value_policy if stamp else path_policy
    right = policy(access, owner) if policy else None
    if type(right) is not (ValueAccess if stamp else PathAccess):
        raise QuantityGap("not_authorized")
    if isinstance(right, PathAccess) and (
        type(right.global_rows) is not bool or right.global_rows and right.plant is not None
    ):
        raise QuantityGap("not_authorized")
    if isinstance(right, ValueAccess) and (
        type(right.global_targets) is not tuple
        or any(type(r) is not DefinitionRef or r.kind != "objectType" for r in right.global_targets)
    ):
        raise QuantityGap("not_authorized")
    props = {r.ref: r for r in rows if r.kind == "property" and rows[r].get("objectType") == owner.ref}
    fields = set(props.values())
    if (
        not isinstance(right.display, tuple) or not set(right.display) <= fields
        or right.plant is not None and right.plant not in fields
    ):
        raise QuantityGap("not_authorized")
    if not set(select) <= fields or any(p.field not in fields for p in where if type(p) is SetFilter):
        raise QuantityGap("invalid_field")
    primary = _primary(rows[owner], props)
    if not primary:
        raise QuantityGap("missing_key")
    try:
        predicates = bind_filters(
            session, catalog, next(r for r in catalog if DefinitionRef(*r) == owner), where, intent, right.plant,
            inherited=inherited,
        )
        restrictions = _restrictions(session, owner, rows, props, scope, intent, right)
    except QuantityGap as exc:
        # 编号绑定或分区声明在比较前已被拒，不能把同一个错误码都归给显式条件。
        if str(exc) == "invalid_range":
            rejected_range("binding")
        raise
    # 用户限定与已核系统条件矛盾时，返回范围错误，不能让两项矛盾的等式产生一个貌似真实的零结果。
    for system in restrictions:
        kind = rows[system.field]["baseType"]
        for p in predicates:
            if p.field != system.field or p.op != "eq":
                continue
            actual, required = _value(kind, p.value), _value(kind, system.value)
            if actual != required:
                rejected_range("binding" if actual is None or required is None else "condition")
                raise QuantityGap("invalid_range")
    # 主键仅供平台定位。附带标识优先采用正式编号或名称，不为列表取回无关的状态和量值。
    identity = identity_columns(((owner, right),), rows, {owner: primary}, props)[owner]
    display = tuple(r for r in identity if rows[r].get("role") in ("name", "code")) or identity
    requested = tuple(dict.fromkeys((*select, *(p.field for p in predicates))))
    units = tuple((r, _unit_ref(session, rows, props, owner, r)) for r in requested)
    scales = tuple(u for _, u in units if u)
    # 分区、时间及发布的可检索条件可以用于限定，但不能借此取得答复中展示该列的权利。
    internal = {p.field for p in restrictions}
    additional = []
    for ref in dict.fromkeys((*requested, *scales)):
        doc = rows[ref]
        if ref in right.display:
            continue
        if ref not in select and (
            ref in internal or doc.get("filterable") is True or doc.get("searchable") is True
        ):
            continue
        # 既有快照许可允许按声明取得所求量和同行单位。单独点名其他列仍需核准。
        if stamp and (ref in scales or doc.get("unitProperty") or doc.get("unit")):
            continue
        if not allow_column or allow_column(access, ref) is not True:
            raise QuantityGap("not_authorized")
        additional.append(ref)

    permit = SetPermit(access, _scope_record(scope), owner, right, tuple(additional))
    # 关联只能筛起点。凡终点时点和业务日分区，必须随终点原值返回后再筛。
    local = tuple(p.field for p in restrictions if linked or stamp and p.field == stamp.property)
    columns = tuple(dict.fromkeys((*display, *requested, *scales, *local)))
    return SetPlan(permit, primary, display, columns, restrictions, predicates, units)
