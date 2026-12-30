"""在原始页组上区分已命中、已排除与缺少比较依据的记录。核实范围后才统计用户筛选结果。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .measure_lookup import key, rows
from .set_filters import Predicate, SetFilter
from .set_scope import SetPlan
from .successor_reads import column

if TYPE_CHECKING:
    from .object_sets import ObjectSet


type Key = str | int


@dataclass(frozen=True, repr=False)
class SetRow:
    """同键只出现一次。共享终点保留全部直接上游键，不能按显示名称合并。"""

    key: Key
    values: tuple[tuple[str, object], ...]
    origins: tuple[Key, ...] = ()

    @property
    def properties(self) -> dict[str, object]:
        """返回局部列名和值的副本，调用方不能改写已核集合。"""
        return dict(self.values)


@dataclass(frozen=True, repr=False)
class UnknownRow:
    """只在服务端保存未决行与原件的对应关系。group 为本次读取全路径中的零基组号。"""

    key: Key
    fields: tuple[DefinitionRef, ...]
    group: int
    origins: tuple[Key, ...]


@dataclass(frozen=True, repr=False)
class PostFilter:
    """登记实际执行的本地合取。一次用户筛选可能展开成多个时界或同行单位条件。"""

    group: int
    where: tuple[SetFilter, ...]
    restrictions: tuple[Predicate, ...]
    predicates: tuple[Predicate, ...]
    subset_keys: tuple[Key, ...] | None
    matched: tuple[Key, ...]
    excluded: tuple[Key, ...]
    unknown: tuple[UnknownRow, ...]


@dataclass(frozen=True, repr=False)
class FilterBinding:
    """保留签发的计划、原组和本地选择，重算时不能从待核验的输出反推这些输入。"""

    group: QueryGroup
    plan: SetPlan
    where: tuple[SetFilter, ...]
    subset_keys: tuple[Key, ...] | None
    linked: bool


def partition(
    records: tuple[SetRow, ...], binding: FilterBinding, group: int,
) -> tuple[tuple[SetRow, ...], PostFilter]:
    """仅对已返回且可读的用户条件列作三值判断。范围未知使整组失效，范围外的记录不计入任何名单。"""
    docs = {DefinitionRef(*d.ref): d for d in binding.group.select}
    restrictions = binding.plan.restrictions if binding.linked else ()
    predicates = binding.plan.predicates

    def test(term: Predicate, props: dict) -> bool | None:
        doc = docs[term.field]
        raw = props[column(doc)]
        result = term.matches(doc, raw)
        # 平台已按类型核实非空值。复核时也不能把被改坏的非空列当作缺值。
        if result is None and raw is not None and not (
            doc.definition["baseType"] == "string" and type(raw) is str and not raw.strip()
        ):
            raise QuantityGap("incomplete")
        return result

    kept, excluded, unknown = [], [], []
    for row in records:
        props = row.properties
        scope = [test(p, props) for p in restrictions]
        if None in scope:
            raise QuantityGap("incomplete")
        if False in scope:
            continue
        # 任一项已证不符即可排除。只有其余条件均成立时，缺值才是这笔记录无法判断的原因。
        tests = [(p.field, test(p, props)) for p in predicates]
        if any(result is False for _, result in tests):
            excluded.append(row.key)
        elif missing := tuple(dict.fromkeys(ref for ref, result in tests if result is None)):
            unknown.append(UnknownRow(row.key, missing, group, row.origins))
        else:
            kept.append(row)
    return tuple(kept), PostFilter(
        group, binding.where, restrictions, predicates, binding.subset_keys,
        tuple(r.key for r in kept), tuple(excluded), tuple(unknown),
    )


def linked_rows(hits: dict) -> tuple[SetRow, ...]:
    """按首次来源顺序合并共享终点，计一次对象，保留每条真实来路。"""
    incoming, data = {}, {}
    for origin, objects in hits.items():
        for pk, props in objects.items():
            incoming.setdefault(pk, []).append(origin)
            data[pk] = props
    return tuple(SetRow(k, tuple(props.items()), tuple(incoming[k])) for k, props in data.items())


def direct_rows(group: QueryGroup, previous: tuple[SetRow, ...] | None) -> tuple[SetRow, ...]:
    """新查与回看都先核全固定根键。补列还要逐值复核同批已命中记录。"""
    original = {r.key: r for r in previous} if previous is not None else {}
    result = {}
    for record in rows(group):
        pk, props = key(group.start, record["key"]), record["properties"]
        if pk in result or previous is not None and pk not in original:
            raise QuantityGap("wrong_origin")
        if previous is not None and any(not same_record(props[name], raw) for name, raw in original[pk].values):
            raise QuantityGap("conflict")
        result[pk] = SetRow(pk, tuple(props.items()), original[pk].origins if previous is not None else ())
    if previous is not None and original.keys() != result.keys():
        raise QuantityGap("incomplete")
    if previous is None and group.keys is not None and (
        type(group.keys) is not tuple or not group.keys or len(group.keys) != len(result)
        or any(type(k) not in (str, int) for k in group.keys) or set(group.keys) != result.keys()
    ):
        raise QuantityGap("incomplete")
    return tuple(result.values())


def _select(
    records: tuple[SetRow, ...], keys: tuple[Key, ...] | None, *, subset: bool = True,
) -> tuple[SetRow, ...]:
    """显式选择只准缩小上一轮的命中组，空选择不能恢复成全量。"""
    if keys is None:
        return records
    wanted = set(keys)
    selected = tuple(row for row in records if row.key in wanted)
    if (subset and len(selected) == len(records)) or not same_record(tuple(r.key for r in selected), keys):
        raise QuantityGap("wrong_keys")
    return selected


def _linked(group: QueryGroup, node: ObjectSet) -> tuple[SetRow, ...]:
    """从已重读的原始键对还原关联，拒绝重复键对或同一终点的矛盾取值。"""
    hits, seen = {}, {}
    for record in rows(group):
        origin = key(group.start, record["from"])
        pk, props = key(group.around.target, record["key"]), record["properties"]
        if pk in hits.setdefault(origin, {}) or not same_record(seen.setdefault(pk, props), props):
            raise QuantityGap("conflict")
        hits[origin][pk] = props
    gaps = tuple((key(group.start, m["key"]), m["reason"]) for p in group.result.pages for m in p.unlinked)
    if not same_record(gaps, node.gaps) or set(group.keys) != hits.keys() | set(node.unlinked):
        raise QuantityGap("wrong_origin")
    return linked_rows(hits)


def _checked_group(node: ObjectSet, group: QueryGroup) -> bool:
    """调用方已按当前授权核过原页，这里再核对筛选使用的类型、完整列集和同一快照。"""
    owner = group.around.target if group.around else group.start
    source = node.parent if group.around else node
    first = node.groups[0].result.pages[0]
    names = {column(c) for c in group.select}
    return (
        owner == node.owner and group.start == source.owner and group.where == (source.conditions or None)
        and all(not (p.issues or p.withheld or p.missing_keys)
                and (p.release, p.data_snapshot) == (first.release, first.data_snapshot) for p in group.result.pages)
        and all(r["objectType"] == owner.name and r["properties"].keys() == names for r in rows(group))
    )


def verified_filters(
    node: ObjectSet, *, candidates: tuple[Key, ...] | None = None, filters: tuple[SetFilter, ...] | None = None,
) -> bool:
    """在已核权且原页复核通过后重算本层每次筛选。联合规则可额外约束最后一批用户条件的完整输入。"""
    try:
        if (len(node.post_filters) != len(node.filter_plans)
                or not same_record(tuple(t for step in node.post_filters for t in step.where), node.where)):
            return False
        start = len(node.parent.groups) if node.parent else 0
        if (node.columns != node.groups[-1].select or node.parent and any(
                g is not node.groups[i] for i, g in enumerate(node.parent.groups))):
            return False
        records, last_input, index = None, None, 0
        for i in range(start, len(node.groups)):
            group = node.groups[i]
            if not _checked_group(node, group):
                return False
            if i == start and node.parent:
                if group.around != node.via or not same_record(group.keys, node.parent.keys):
                    return False
                records = _linked(group, node)
            else:
                if group.around or records is not None and not group.keys:
                    return False
                prior = _select(records, group.keys, subset=False) if records is not None else None
                records = direct_rows(group, prior)
            while index < len(node.post_filters) and node.post_filters[index].group == i:
                step = node.post_filters[index]
                binding = node.filter_plans[index]
                if binding.group is not group or not any(p is binding.plan.permit for p in node.permits_used):
                    return False
                records = _select(records, binding.subset_keys)
                last_input = tuple(row.key for row in records)
                records, actual = partition(records, binding, i)
                if not same_record(actual, step):
                    return False
                index += 1
        if index != len(node.post_filters) or not same_record(_select(records, node.subset_keys), node.rows):
            return False
        if candidates is None:
            return True
        if type(candidates) is not tuple or any(type(k) not in (str, int) for k in candidates):
            return False
        if filters is None:
            filters = node.where
        if not filters:
            return set(candidates) == set(node.keys)
        return bool(
            node.post_filters and same_record(node.post_filters[-1].where, filters)
            and set(last_input) == set(candidates) and node.subset_keys is None
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False
