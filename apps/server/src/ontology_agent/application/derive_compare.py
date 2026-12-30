"""从已核实键回溯共同来源，逐组比对身份或属性。量差与覆盖按同一单位精确计算。"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import DefinitionDetail, ObjectType
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.evidence.quantities import amount_parts, exact_sum
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .derive_measure import Measured
from .derive_rule import Evaluated
from .local_names import OutputRef
from .measure_lookup import key, rows
from .property_units import matches_unit

if TYPE_CHECKING:
    from .derive_facts import Source


type Key = str | int
type Field = DefinitionDetail | OutputRef | str | None


@dataclass(frozen=True, repr=False)
class Origin:
    """保留某一级完整的起点键和末端键的实际归属。没有下游的起点也须参与核对。"""

    owner: ObjectType
    receipt: str
    keys: tuple[Key, ...]
    links: tuple[tuple[Key, tuple[Key, ...]], ...]

    def trace(self, source: Source):
        """定位共同来源，并沿实际来路标出未决的主体。单个已知终点不能排除另一条未决分支。"""
        path = []
        node = source.original
        while node:
            path.append(node)
            node = node.parent
        matches = [i for i, n in enumerate(path) if n.owner == self.owner
                   and n.groups[-1].result.receipt == self.receipt and set(self.keys) <= set(n.keys)]
        if len(matches) != 1:
            return None, set(self.keys)
        root = path[matches[0]]
        pending = set()
        for node in path[:matches[0]]:
            unresolved = [key for key, reason in node.gaps if reason == "unresolved"]
            if unresolved:
                parents = node.parent.ancestors(root)
                for key in unresolved:
                    pending.update(parents[key])
        return root, pending


@dataclass(frozen=True, repr=False)
class Operand:
    """一项实际输入。对象身份按所属类型及主键比对，不能将键直接用作展示名称。"""

    owner: ObjectType
    key: Key
    value: object
    unit: str | None = None


@dataclass(frozen=True, repr=False)
class Comparison:
    """覆盖值为正缺口合计减共享量，正数表示仍缺。多笔共用资源时保留所有参与的来源键。"""

    owner: ObjectType
    keys: tuple[Key, ...]
    left: tuple[Operand, ...]
    right: tuple[Operand, ...]
    value: Decimal | bool | None
    unit: str | None = None
    gap: str | None = None

    @property
    def key(self) -> Key | None:
        return self.keys[0] if len(self.keys) == 1 else None


@dataclass(frozen=True, repr=False)
class Compared:
    """比较不另读平台。交付和复看先核左右两侧的整份来源，再按相同字段重算。"""

    op: str
    items: tuple[Comparison, ...]
    gaps: tuple[str, ...]
    groups: tuple[QueryGroup, ...] = ()
    definitions: tuple[DefinitionDetail, ...] = ()
    time_difference: bool = False


@dataclass(frozen=True, repr=False)
class _Side:
    source: Source
    kind: str
    field: tuple
    values: dict[Key, Operand]


def _side(side: Source | Measured | Evaluated, field: Field) -> _Side:
    """只从原记录或核准结果中取值。指定扣减列必须属于本项口径。"""
    if isinstance(side, Evaluated):
        if not isinstance(field, OutputRef) or field.function != DefinitionRef(*side.rule.function.ref):
            raise QuantityGap("wrong_origin")
        spec = side.rule.rule["outputs"].get(field.key)
        if not spec or spec.get("label") != field.label:
            raise QuantityGap("invalid_rule")
        values = {}
        for pk, item in zip(side.source.keys, side.items, strict=True):
            cell = item["outputs"].get(field.key)
            if not cell:
                raise QuantityGap("verdict_unsupported")
            values[pk] = Operand(side.source.owner, pk, cell.get("value"), spec.get("unit"))
        return _Side(side.source, spec["type"], (field.function, field.key), values)
    if isinstance(side, Measured):
        source, values = side.source, {}
        rule = side.binding.rule
        name = field.ref.ref if isinstance(field, DefinitionDetail) else field
        if field == rule.amount or name == "quantity":
            name = "total"
        if field == rule.baseline:
            name = "baseline"
        if name not in ("total", "difference", "baseline", "balance"):
            if not rule.balance or name not in {d.ref.ref for d in rule.balance.deductions}:
                raise QuantityGap("invalid_measure")
        if name == "balance" and not rule.balance:
            raise QuantityGap("invalid_measure")
        for entry in side.evidence.items:
            value = getattr(entry, name, None) if "." not in name else dict(entry.deductions).get(name)
            unit = entry.baseline_unit if name == "baseline" else entry.unit
            values[entry.key] = Operand(source.owner, entry.key, value, unit)
        return _Side(source, "amount", (side.definition.ref, name), values)

    owner = side.owner
    if field in (None, "", owner.primary_key):
        return _Side(side, "key", (owner.detail.ref,), {pk: Operand(owner, pk, pk) for pk in side.keys})
    if not isinstance(field, DefinitionDetail) or not side.group or field not in side.group.select:
        raise QuantityGap("missing_column")
    doc, name = field.definition, field.ref.ref.partition(".")[2]
    kind = doc["baseType"]
    fixed, column = doc.get("unit"), doc.get("unitProperty")
    if kind in ("decimal", "integer"):
        if not matches_unit(doc, fixed=fixed, column=column) or not (fixed or column):
            raise QuantityGap("missing_unit")
        if column and not any(c.ref.ref == column and c.definition["baseType"] == "string" for c in side.group.select):
            raise QuantityGap("missing_unit")
        kind = "amount"
    values = {}
    for pk, props in side.records().items():
        unit = props[column.partition(".")[2]] if column else fixed
        values[pk] = Operand(owner, pk, props[name], unit)
    return _Side(side, kind, (field.ref,), values)


def _origins(source: Source) -> tuple[Origin, ...]:
    """同一来源查出的不同端点可以比较。只有一次关联的内部调用也能从原页还原上游键。"""
    group = source.group
    if group is None:
        return ()
    current = Origin(source.owner, group.result.receipt, source.keys, tuple((pk, (pk,)) for pk in source.keys))
    if source.origins or not group.around:
        return current, *source.origins
    links = {pk: [] for pk in source.keys}
    for row in rows(group):
        pk = key(source.owner, row["key"])
        if pk in links:
            links[pk].append(key(group.start, row["from"]))
    parent = Origin(group.start, "", group.keys, tuple((pk, tuple(v)) for pk, v in links.items()))
    return current, parent


def _shared(left: Source, right: Source) -> tuple[Origin, Origin]:
    """先选实际共享的最近一组，再考虑分开读取但类型及完整键集相同的对象。"""
    matches = []
    first, second = _origins(left), _origins(right)
    for i, a in enumerate(first):
        for j, b in enumerate(second):
            if a.owner.detail.ref == b.owner.detail.ref and a.keys and set(a.keys) == set(b.keys):
                common = bool(a.receipt and a.receipt == b.receipt)
                # 两条关联可能只交换了部分终点，终点集合仍完全相同。不能用待比较的对象自己作连接键。
                if not common and not i and not j and len(first) > 1 and len(second) > 1:
                    continue
                matches.append(((not common, i + j), a, b))
    if not matches:
        raise QuantityGap("missing_origin")
    rank = min(r for r, _, _ in matches)
    choices = [(a, b) for r, a, b in matches if r == rank]
    if len(choices) > 1:
        raise QuantityGap("ambiguous")
    return choices[0]


def _group(origin: Origin, side: _Side) -> dict[Key, dict[Key, Operand]]:
    result = {pk: {} for pk in origin.keys}
    for pk, parents in origin.links:
        if pk not in side.values or not parents:
            raise QuantityGap("wrong_origin")
        for parent in parents:
            result[parent][pk] = side.values[pk]
    if {pk for pk, _ in origin.links} != side.values.keys():
        raise QuantityGap("wrong_origin")
    return result


def _parts(value: object) -> tuple[int, int]:
    """合计有符号差额时仍用定点整数，避免 Decimal 上下文在取负或对齐时舍入。"""
    if type(value) not in (int, str, Decimal):
        raise QuantityGap("invalid_amount")
    text = format(value, "f") if type(value) is Decimal else str(value)
    parts = amount_parts(text.removeprefix("-"))
    if not parts:
        raise QuantityGap("invalid_amount")
    return (-parts[0] if text.startswith("-") else parts[0]), parts[1]


def _calculate(op, kind, left, right):
    """同组单位必须一致。比较保留方向，只有覆盖核算会排除不需补足的负差额。"""
    if not left or op != "total" and not right:
        raise QuantityGap("missing_input")
    if any(x.value is None for x in (*left, *right)):
        raise QuantityGap("missing_input")
    if (op == "equal" or kind == "timestamp" and op == "difference") and (len(left) != 1 or len(right) != 1):
        raise QuantityGap("ambiguous")
    if kind == "timestamp" and op in ("equal", "difference"):
        a, b = event_instant(left[0].value), event_instant(right[0].value)
        if not a or not b:
            raise QuantityGap("invalid_time")
        if op == "equal":
            return a == b, None
        # 带偏移的时刻按真实时间轴相减。直接对齐整秒和微秒，避免浮点或 Decimal 上下文舍入。
        delta = a - b
        return exact_sum([(delta.days * 86400 + delta.seconds, 0), (delta.microseconds, 6)]), "second"
    if kind not in ("amount", "duration"):
        if op != "equal":
            raise QuantityGap("invalid_measure")
        return same_record(left[0].value, right[0].value), None
    units = {x.unit for x in (*left, *right)}
    if any(type(u) is not str or not u.strip() for u in units):
        raise QuantityGap("missing_unit")
    if len(units) != 1:
        raise QuantityGap("unit_mismatch")
    unit, = units
    if op == "total":
        unique = {}
        for x in (*left, *right):
            if not same_record(unique.setdefault(x.key, x), x):
                raise QuantityGap("conflict")
        return exact_sum([_parts(x.value) for x in unique.values()]), unit
    demand = [_parts(x.value) for x in left]
    supply = [_parts(x.value) for x in right]
    if op == "coverage":
        demand = [v for v in demand if v[0] > 0]
        if any(v[0] < 0 for v in supply):
            raise QuantityGap("invalid_amount")
    diff = exact_sum([*demand, *((-n, places) for n, places in supply)])
    return (diff == 0 if op == "equal" else diff), unit


def compare(
    left: Source | Measured | Evaluated, field: Field,
    right: Source | Measured | Evaluated | None, other: Field, op: str,
) -> Compared:
    """核验两侧的对象归属再分组。共享资源只计一次，部分重合的资源范围不推断可分配性。"""
    if op not in ("equal", "difference", "coverage", "total") or right is None and op != "total":
        raise QuantityGap("invalid_operation")
    a = _side(left, field)
    b = _side(right, other) if right is not None else None
    if b and (a.kind != b.kind or (op == "total" or a.kind == "key") and a.field != b.field):
        raise QuantityGap("wrong_type")
    time_difference = op == "difference" and a.kind == "timestamp"
    if time_difference:
        # 仅用于过滤的列可能也在原页里。时间差会展示两端原值，须有实际列权或获准的快照时刻。
        for side, column in ((a.source, field), (b.source, other)):
            if (node := side.original) and isinstance(column, DefinitionDetail):
                ref = DefinitionRef(*column.ref)
                offset = len(node.parent.permits_used) if node.parent else 0
                if not any(
                    ref in p.right.display or ref in p.additional or any(s.property == ref for s in p.scope[-1])
                    for p in node.permits_used[offset:]
                ):
                    raise QuantityGap("missing_column")
    groups, pending = [], set()
    if op == "total":
        if b:
            _shared(a.source, b.source)
        # 已读到的键可以逐笔交付，但未决的关联仍可能向合计贡献其他记录。
        if a.source.incomplete or b and b.source.incomplete:
            raise QuantityGap("incomplete")
        groups.append((a.source.owner, (), a.values, b.values if b else {}))
    else:
        start, end = _shared(a.source, b.source)
        if time_difference:
            for origin, side in ((start, a.source), (end, b.source)):
                if side.incomplete:
                    pending.update(origin.trace(side)[1])
        lhs, rhs = _group(start, a), _group(end, b)
        # 一份共享量可以从多笔需求到达。只合并实际共用同一组资源的来源，禁止按键重复分配。
        pools, seen, assignments = {}, {}, {}
        for pk in start.keys:
            if op != "coverage" or not rhs[pk]:
                groups.append((start.owner, (pk,), lhs[pk], rhs[pk]))
                continue
            resources = frozenset(rhs[pk])
            if any(seen.setdefault(k, resources) != resources for k in resources) or any(
                assignments.setdefault(k, resources) != resources for k in lhs[pk]
            ):
                raise QuantityGap("ambiguous")
            members, needs = pools.setdefault(resources, ([], {}))
            members.append(pk)
            needs.update(lhs[pk])
        groups.extend((start.owner, tuple(ids), needs, rhs[ids[0]]) for ids, needs in pools.values())

    results = []
    for owner, keys, first, second in groups:
        x, y = tuple(first.values()), tuple(second.values())
        try:
            if not pending.isdisjoint(keys):
                raise QuantityGap("incomplete")
            value, unit = _calculate(op, a.kind, x, y)
            result = Comparison(owner, keys, x, y, value, unit)
        except (QuantityGap, OverflowError) as exc:
            gap = "precision_exceeded" if isinstance(exc, OverflowError) else str(exc)
            result = Comparison(owner, keys, x, y, None, gap=gap)
        results.append(result)
    return Compared(op, tuple(results), tuple(dict.fromkeys(r.gap for r in results if r.gap)),
                    time_difference=time_difference)
