"""从本次完整回执核实属性原值。按键与按条件核实各自的命中依据，复用同行单位检查。"""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import ObjectResult, QueryPage
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.domain.event_window import EventReviewCutoff
from ontology_agent.domain.selection import DefinitionRef

from .range_lookup import watermark_gap

if TYPE_CHECKING:
    from .filtered_goal import FilteredGoal
    from .filtered_property import FilteredBasis
    from .goal_intake import PropertyGoal
    from .linked_property import LinkedBasis
    from .object_plan import ObjectPlan
    from .row_plan import RowField
    from .scoped_value import ScopedValue


@dataclass(frozen=True, repr=False)
class PropertySource:
    """单页来源。matched 标出命中页，回看声明仅说明核准的截止，不证明当时已能看到这条记录。"""

    request_id: str
    receipt: str
    page: int
    release: int
    data_snapshot: str
    data_version: str
    object_type: str
    key: str | int | None
    property_name: str
    grain: str
    row_scope: str
    plants: tuple[str, ...]
    observed_at: datetime
    review_cutoff: EventReviewCutoff | None
    covered_through: str | None
    stale: bool | None
    behind: bool | None
    matched: bool


@dataclass(frozen=True, repr=False)
class UnitSource:
    """按发布的量值定义追查单位。固定单位只依据量值定义，同行单位还须核对另一列的版本。"""

    quantity: DefinitionRef
    unit_property: DefinitionRef | None = None


@dataclass(frozen=True, repr=False)
class PropertyEvidence:
    """只有 verified 与 null 表示已证实。原值保留传输字形，不能从真假或空值推断状态。"""

    reason: str
    value: str | int | bool | None = None
    sources: tuple[PropertySource, ...] = ()
    unit: str | None = None
    unit_source: UnitSource | None = None
    filtered: FilteredBasis | None = None
    linked: LinkedBasis | None = None


def verify_property(
    goal: PropertyGoal, result: ObjectResult, *, observed_at: datetime, release: int, snapshot: str | None,
    review_cutoff: EventReviewCutoff | None = None,
) -> PropertyEvidence:
    """仅接收刚按有效目标查询的 PA06 原件。发布与清单取自读后的同次授权访问。"""
    if result.stop:
        return PropertyEvidence(result.stop)
    pages = result.pages
    if not pages or not result.receipt or len(pages) != len(result.request_ids):
        return PropertyEvidence("incomplete")
    owner = goal.owner.name
    grain = goal.owner.detail.definition.get("grain")
    if not isinstance(grain, str) or not grain.strip():
        return PropertyEvidence("missing_grain")
    kind = goal.owner.primary_key.definition["baseType"]
    column = goal.attribute.ref.ref.partition(".")[2]
    columns = {item.ref.ref.partition(".")[2] for item in goal.columns}
    if not columns:
        return PropertyEvidence("missing_unit")
    sources = []
    gap = missing = None
    hit = None
    # PA06 已验请求回显、续页、列类型和扣留。单键直查只有一个类型，整组只能有一行或一个缺键说明。
    for number, page in enumerate(pages, 1):
        if (
            type(page) is not QueryPage or page.receipt != result.receipt or page.page != number
            or page.request_id != result.request_ids[number - 1] or page.unlinked
        ):
            return PropertyEvidence("contract")
        if page.release != release or not snapshot or page.data_snapshot != snapshot:
            return PropertyEvidence("stale")
        scope, = page.row_scope
        water, = page.freshness
        if scope["objectType"] != owner or water["objectType"] != owner:
            return PropertyEvidence("contract")
        # 明确主键对应的可见行只证明它自身。受限行权不妨碍核实该行，也不能用来证明未见对象不存在。
        plants = ()
        if scope["rows"] == "plants":
            names = scope.get("plants")
            if type(names) is not list or not names or not all(type(p) is str and p.strip() for p in names):
                return PropertyEvidence("partial_scope")
            plants = tuple(names)
        elif scope["rows"] != "all":
            gap = "partial_scope"
        sources.append(PropertySource(
            request_id=page.request_id, receipt=page.receipt, page=number, release=release,
            data_snapshot=snapshot, data_version=page.data_version, object_type=owner, key=goal.key,
            property_name=column, grain=grain, row_scope=scope["rows"], plants=plants, observed_at=observed_at,
            review_cutoff=review_cutoff, covered_through=water.get("coveredThrough"),
            stale=water.get("stale"), behind=water.get("behind"), matched=bool(page.items),
        ))
        if page.issues:
            gap = gap or "data_issue"
        # 空页也逐页核水位。只有经 valid_review 核准、截止与水位同刻且未落后时，才允许回看陈旧页。
        time_gap = watermark_gap(water, observed_at, review_cutoff)
        gap = gap or time_gap
        for item in page.missing_keys:
            if key_value(kind, item["key"]) != goal.key or missing is not None or hit is not None:
                return PropertyEvidence("contract")
            missing = item["reason"] if scope["rows"] == "all" else "unresolved"
        for row in page.items:
            if (
                row["objectType"] != owner or key_value(kind, row["key"]) != goal.key
                or row["properties"].keys() != columns or row.get("grain", grain) != grain
                or hit is not None or missing is not None
            ):
                return PropertyEvidence("contract")
            hit = row["properties"]

    # 受限范围下的缺键只能保留 unresolved。水位不足也不能声称已经查明不存在。
    if missing == "unresolved":
        gap = missing
    if gap or hit is None:
        return PropertyEvidence(gap or missing or "incomplete", sources=tuple(sources))
    return verified_value(goal, hit, tuple(sources))


def verified_value(
    goal: PropertyGoal | FilteredGoal | ObjectPlan | ScopedValue | RowField, hit: dict, sources: tuple[PropertySource, ...],
) -> PropertyEvidence:
    """上游已用整组回执核实该键的唯一命中。所求值及同行单位都只从这一行读取。"""
    value = hit[goal.attribute.ref.ref.partition(".")[2]]
    # 明确为空仍须有可核单位。只从同一条命中行取单位，不从其他页补齐或猜测。
    unit = goal.attribute.definition.get("unit")
    source = None
    if prop := goal.unit_property:
        unit = hit[prop.ref.ref.partition(".")[2]]
        if type(unit) is not str or not unit.strip():
            return PropertyEvidence("missing_unit", sources=sources)
    # 用户明确问了单位时，短号和快照都按命中行原单位核对。不能丢掉不同单位的行再作答。
    requested = getattr(goal, "requested_unit", None)
    if requested is not None and requested != unit:
        return PropertyEvidence("unit_conflict", sources=sources)
    if unit is not None:
        source = UnitSource(DefinitionRef(*goal.attribute.ref), DefinitionRef(*prop.ref) if prop else None)
    return PropertyEvidence("null" if value is None else "verified", value, sources, unit, source)
