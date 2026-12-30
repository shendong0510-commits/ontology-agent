"""沿已核对象集的实际来路分组。数量只按所属实键计一次，保留每组两侧的原值供交付和复算。"""

from ontology_agent.adapters.platform import DefinitionDetail
from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .derive_compare import Compared, Comparison, Operand, _calculate, _side
from .derive_facts import Source
from .goal_intake import _value_columns
from .object_plan import ValueAccess
from .object_sets import Key, ObjectSet
from .post_filter import _linked, verified_filters
from .read_result import Finding, chain, column_key, relied_on


def verified_total(source: Finding, fields: tuple, facts: dict[str, Finding], catalog) -> Compared:
    """执行和回看核对同一依赖链。只认显式选择或获准展示的列，筛选列、桥接键不能借分组输出。"""
    if source.kind != "read_set" or len(fields) != 2 or not all(isinstance(c, DefinitionDetail) for c in fields):
        raise QuantityGap("missing_column")
    path = chain(source.result)
    shown = {DefinitionRef(*c.ref) for node in path for c in node.display}
    for fact in relied_on(facts, (source.handle,)):
        if fact.selection and fact.selection.unknown:
            raise QuantityGap("incomplete")
        if isinstance(fact.result, ObjectSet):
            for level in chain(fact.result):
                if not verified_filters(level, candidates=level.keys, filters=()):
                    raise QuantityGap("wrong_origin")
                if any(n.owner == level.owner and len(n.groups) >= len(level.groups)
                       and n.groups[len(level.groups) - 1] is level.groups[-1] for n in path):
                    shown.update(c for c in fact.columns if c.ref.partition(".")[0] == level.owner.name)
    if any(DefinitionRef(*c.ref) not in shown for c in fields):
        raise QuantityGap("missing_column")
    for item in catalog.items:
        spec = item.definition["measure"]
        parent = spec.get("parent") or {}
        bridges = {spec.get("subjectForeignKey"), parent.get("subjectForeignKey"), parent.get("foreignKey")}
        if any(c.ref.ref in bridges for c in fields):
            raise QuantityGap("missing_column")
    return group_total(source.result, *fields)


def missing_total(facts, requested, focus) -> bool:
    """展示重点不构成计算。仅当交付明确要求合计却只选了原始记录时，给一次补算机会。"""
    return "total" in focus and bool(requested) and all(
        f.kind == "read_set" for f in relied_on(facts, tuple(requested))
    )


def _level(path: tuple[ObjectSet, ...], field: DefinitionDetail, *, amount: bool) -> int:
    """只使用本层签发的列权。分区、内部键和仅用于筛选的列不能随计算进入交付。"""
    if not isinstance(field, DefinitionDetail) or field.ref.kind != "property":
        raise QuantityGap("missing_column")
    doc = field.definition
    matches = [i for i, n in enumerate(path) if n.owner.name == doc.get("objectType")]
    if len(matches) != 1:
        raise QuantityGap("ambiguous" if matches else "wrong_owner")
    node = path[matches[0]]
    if field not in node.columns or field not in node.groups[-1].select:
        raise QuantityGap("missing_column")
    if amount and doc.get("baseType") not in ("decimal", "integer"):
        raise QuantityGap("invalid_measure")
    scale = next((c for c in node.columns if c.ref.ref == doc.get("unitProperty")), None)
    columns = _value_columns(node.owner, field, scale)
    if not columns:
        raise QuantityGap("missing_unit")
    offset = len(node.parent.permits_used) if node.parent else 0
    permits = [p for p in node.permits_used[offset:] if p.owner == DefinitionRef(*node.owner.detail.ref)]
    for column in columns:
        ref = DefinitionRef(*column.ref)
        if (column.ref == node.owner.primary_key.ref
                or column.definition.get("role") in {"id", "key", "identifier", "primaryKey", "foreignKey"}
                or any(ref == p.right.plant for p in permits)):
            raise QuantityGap("not_authorized")
        # 专用快照的量值许可同时覆盖它声明的同行单位。
        if not any(ref in p.right.display or ref in p.additional
                   or amount and isinstance(p.right, ValueAccess) for p in permits):
            raise QuantityGap("missing_column")
    return matches[0]


def _members(path: tuple[ObjectSet, ...], quantity: int, dimension: int) -> dict[Key, list[Key]]:
    """先由终点限定较深层，再沿该层的来路配对。两个上游都指向同一终点时不能交叉配对。"""
    for node in path:
        if node.gaps or node.unknown:
            raise QuantityGap("incomplete")
        if node.parent:
            # 补列后末页可能是按键直读。回到首次关联页核对所有来路，防止共享对象少算一个上游。
            group = node.groups[len(node.parent.groups)]
            if (group.start != node.parent.owner or group.keys != node.parent.keys
                    or group.around != node.via or group.around.target != node.owner):
                raise QuantityGap("wrong_origin")
            origins = {r.key: r.origins for r in _linked(group, node)}
            if any(origins.get(r.key) != r.origins for r in node.rows):
                raise QuantityGap("wrong_origin")
    lower, upper = path[max(quantity, dimension)], path[min(quantity, dimension)]
    matched = {pk for keys in path[-1].ancestors(lower).values() for pk in keys}
    members = {}
    for pk, parents in lower.ancestors(upper).items():
        if pk in matched:
            for parent in parents:
                key, label = (pk, parent) if quantity >= dimension else (parent, pk)
                members.setdefault(key, []).append(label)
    if not members:
        raise QuantityGap("missing_input")
    return members


def _labels(source: Source, other: DefinitionDetail):
    """按发布类型判断组值相等，保留每个对象在原件上的写法。普通整数属性也能分组。"""
    kind = other.definition["baseType"]
    if "unit" in other.definition or "unitProperty" in other.definition:
        labels = _side(source, other).values
        if any(type(x.unit) is not str or not x.unit.strip() for x in labels.values()):
            raise QuantityGap("missing_unit")
    else:
        labels = {pk: Operand(source.owner, pk, props[column_key(other)]) for pk, props in source.records().items()}
    result = {}
    for pk, label in labels.items():
        value = _value(kind, label.value)
        if value is None or type(value) is str and not value.strip():
            raise QuantityGap("missing_input")
        result[pk] = (value, label.unit), label
    return result


def _totals(node, field, other):
    """按数量层原序汇总。一个数量实键可以有多条同组依据，不能同时为两个组贡献数量。"""
    path = chain(node)
    quantity = _level(path, field, amount=True)
    dimension = _level(path, other, amount=False)
    members = _members(path, quantity, dimension)
    amounts = _side(Source.from_set(path[quantity].restrict(tuple(members))), field)
    used = tuple(dict.fromkeys(pk for keys in members.values() for pk in keys))
    labels = _labels(Source.from_set(path[dimension].restrict(used)), other)
    groups = {}
    for key, amount in amounts.values.items():
        assigned = None
        for pk in members[key]:
            group, label = labels[pk]
            if assigned is not None and assigned != group:
                raise QuantityGap("ambiguous")
            assigned = group
            left, right = groups.setdefault(group, ({}, {}))
            left[key], right[pk] = amount, label

    items = []
    for first, second in groups.values():
        left = tuple(first.values())
        value, unit = _calculate("total", amounts.kind, left, ())
        if items and unit != items[0].unit:
            raise QuantityGap("unit_mismatch")
        items.append(Comparison(amounts.source.owner, tuple(first), left, tuple(second.values()), value, unit))
    return Compared("group_total", tuple(items), ())


def group_total(node: ObjectSet, field: DefinitionDetail, other: DefinitionDetail) -> Compared:
    """同路径按 other 的非空属性值合计 field。调用方先重核签发、选列和当前授权，任一组缺证即整体停算。"""
    try:
        return _totals(node, field, other)
    except OverflowError as exc:
        raise QuantityGap("precision_exceeded") from exc
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise QuantityGap("incomplete") from exc
