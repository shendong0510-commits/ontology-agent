"""在原分区内验证主体定位和逐键归属。未知的单位或名称不能单独排除一笔候选。"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import ObjectType
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap, baseline
from ontology_agent.domain.event_window import event_instant

from .anchored_quantity import QueryGroup
from .published_event import EventIntent
from .range_lookup import watermark_gap

if TYPE_CHECKING:
    from .measure_plan import MeasurePlan, TextLimit


def key(owner: ObjectType, value: object) -> str | int:
    """仅当主键声明为整数时，才按整数核对页内键和外键。"""
    result = key_value(owner.primary_key.definition["baseType"], value)
    if result is None:
        raise QuantityGap("wrong_origin")
    return result


def rows(group: QueryGroup):
    """保留原始顺序供重读，核对归属时只按键。"""
    return (row for page in group.result.pages for row in page.items)


def check_water(water: dict, intent: EventIntent, snapshot=None, *, live_types=frozenset()) -> None:
    """冻结业务观察时点。仅行动端显式指定的实时供数类型允许更晚水位，仍须覆盖观察点且当前未滞后。"""
    at, cutoff = intent.as_of, intent.review_cutoff
    if snapshot and water["objectType"] == snapshot[0]:
        at = snapshot[1]
        if cutoff:
            cutoff = replace(cutoff, cutoff=at)
    elif water["objectType"] in live_types:
        cutoff = None
    if watermark_gap(water, event_instant(at), cutoff):
        raise QuantityGap("measure_watermark")


def check_pages(
    group: QueryGroup, intent: EventIntent, *, names: bool = False, global_types: frozenset[str] = frozenset(),
    snapshot: tuple[str, str] | None = None, live_types: frozenset[str] = frozenset(),
) -> None:
    """逐页核对原分区。除已批准的名称端，只有受信方单独授权的类型才可使用全域原件。"""
    start = group.start.name
    expected = {start}
    if group.around:
        expected.add(group.around.target.name)
    for page in group.result.pages:
        if page.issues or page.withheld or page.missing_keys or (names and page.unlinked):
            raise QuantityGap("incomplete")
        if (
            len(page.row_scope) != len(expected) or {r["objectType"] for r in page.row_scope} != expected
            or len(page.freshness) != len(expected) or {w["objectType"] for w in page.freshness} != expected
        ):
            raise QuantityGap("scope_mismatch")
        for scope in page.row_scope:
            if scope["objectType"] in global_types:
                if scope["rows"] != "all":
                    raise QuantityGap("scope_mismatch")
                continue
            if names and scope["objectType"] != start and scope["rows"] == "all":
                continue
            if scope["rows"] != "plants" or scope.get("plants") != [intent.plant]:
                raise QuantityGap("scope_mismatch")
        for water in page.freshness:
            check_water(water, intent, snapshot, live_types=live_types)


def _matches(limit: TextLimit | None, props: dict) -> bool | None:
    if limit is None:
        return True
    raw = props[limit.column.ref.ref.partition(".")[2]]
    if type(raw) is not str or not raw.strip():
        return None
    return limit.value in raw if limit.contains else limit.value == raw


@dataclass(frozen=True, repr=False)
class Candidate:
    """confirmed 只表示本对象上的条件均已核准，关联名称仍须依本次键对独立核实。"""

    key: str | int
    properties: dict
    confirmed: bool
    name: str | None = None
    upstream: str | int | None = None


def locate(plan: MeasurePlan, group: QueryGroup) -> dict[str | int, Candidate]:
    """不能按裸数量排除异单位。另一项已确定不匹配的条件仍可独立排除该行。"""
    result = {}
    amount = plan.rule.baseline.ref.ref.partition(".")[2]
    unit = plan.rule.baseline_unit.ref.ref.partition(".")[2]
    for row in rows(group):
        pk, props = key(group.start, row["key"]), row["properties"]
        match = _matches(plan.local, props)
        if match is False:
            continue
        value = None
        if props[unit] == plan.unit:
            value = baseline(props[amount], props[unit]).baseline
            if value is not None and value != plan.quantity:
                continue
        if pk in result:
            raise QuantityGap("multiple_matches")
        result[pk] = Candidate(pk, props, match is True and value is not None)
    if not result:
        raise QuantityGap("no_matches")
    return result


def matching(
    upstream: TextLimit | None, candidates: dict[str | int, Candidate], group: QueryGroup | None,
) -> dict[str | int, Candidate]:
    """单值方向也须逐键核实。漏回某一键时不能把它解释为名称不符。"""
    if group:
        seen, found = set(), {}
        column = upstream.column.ref.ref.partition(".")[2]
        for row in rows(group):
            origin = key(group.start, row["from"])
            if origin not in candidates or origin in seen:
                raise QuantityGap("wrong_origin")
            seen.add(origin)
            match = _matches(upstream, row["properties"])
            if match is False:
                continue
            item = candidates[origin]
            found[origin] = Candidate(
                origin, item.properties, item.confirmed and match is True,
                row["properties"][column], key(group.around.target, row["key"]),
            )
        if seen != candidates.keys():
            raise QuantityGap("incomplete")
        # 关联页的返回顺序不代表业务排序。按首组顺序列出各自实际命中的对象。
        candidates = {pk: found[pk] for pk in candidates if pk in found}
    if any(not item.confirmed for item in candidates.values()):
        raise QuantityGap("uncertain_measure")
    return candidates


def unique(
    plan: MeasurePlan, candidates: dict[str | int, Candidate], group: QueryGroup | None,
) -> Candidate:
    """只有按口径定位单一主体时才需要唯一命中。"""
    candidates = matching(plan.upstream, candidates, group)
    if len(candidates) != 1:
        raise QuantityGap("multiple_matches" if candidates else "no_matches")
    return next(iter(candidates.values()))


def detail_keys(plan: MeasurePlan, owner: Candidate, group: QueryGroup) -> dict:
    """声明的主体外键必须与真实关系一致。相同明细键仅请求一次上级，原明细仍全部交 E11 核重。"""
    declaration = plan.item.definition["measure"]
    foreign = declaration["subjectForeignKey"].partition(".")[2]
    parents = {}
    for row in rows(group):
        props = row["properties"]
        if key(group.start, row["from"]) != owner.key or key(group.start, props[foreign]) != owner.key:
            raise QuantityGap("wrong_origin")
        if plan.rule.parent_link:
            field = declaration["parent"]["foreignKey"].partition(".")[2]
            pk = key(group.around.target, row["key"])
            parent = key(plan.rule.parent_link.target, props[field])
            if parents.setdefault(pk, parent) != parent:
                raise QuantityGap("wrong_origin")
    return parents


def check_parents(parents: dict, group: QueryGroup) -> None:
    """上级外键和实际键对逐笔对应。上级是否属于原主体还由核算器独立核对。"""
    for row in rows(group):
        pk = key(group.start, row["from"])
        if parents.get(pk) != key(group.around.target, row["key"]):
            raise QuantityGap("wrong_origin")
