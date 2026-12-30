"""核对已发布的时间比较和窗口结构。适用期与端点分别确认，不执行外来表达式。"""

from dataclasses import dataclass
from datetime import datetime

from ontology_agent.domain.event_window import event_instant


@dataclass(frozen=True, repr=False)
class Window:
    """三项均为完整的属性标识。此时还要由调用方复核属性角色和实际时间的计划配对。"""

    start: str
    end: str
    actual: str
    include_start: bool
    include_end: bool
    output: str


def applies_at(function: dict, observed: datetime) -> bool | None:
    """只有明确按参数判定、且上下界完整可信，才能排除不在适用期的竞争项。"""
    inputs, name = function.get("inputs"), function.get("appliesAt")
    if not isinstance(inputs, dict) or not isinstance(name, str) or not name.strip():
        return None
    parameter = inputs.get(name)
    if not isinstance(parameter, dict) or parameter.keys() - {"type", "label", "source"}:
        return None
    source = parameter.get("source")
    if (
        parameter.get("type") != "timestamp" or not isinstance(source, dict)
        or len(source) != 1 or source.get("parameter") is not True
    ):
        return None
    lower = event_instant(function.get("validFrom"))
    upper = event_instant(function.get("validUntil"))
    if lower is None or "validUntil" in function and (upper is None or upper <= lower):
        return None
    return lower <= observed and (upper is None or observed < upper)


def time_inputs(function: dict) -> dict[str, str] | None:
    """在已确定适用的函数中，时间属性须直接取自同一对象，共用适用参数作为截止。"""
    inputs, source = function["inputs"], function["appliesAt"]
    columns = {}
    for name, item in inputs.items():
        if name == source:
            continue
        if (
            not name.strip() or not isinstance(item, dict) or item.get("type") != "timestamp"
            or item.get("cutoff") != source or item.keys() - {"type", "label", "source", "cutoff"}
        ):
            return None
        match item.get("source"):
            case {"property": str(prop)} as ref if len(ref) == 1:
                owner, _, local = prop.partition(".")
                if owner != function["objectType"] or not local or "." in local or local.strip() != local:
                    return None
                columns[name] = prop
            case _:
                return None
    return columns if columns and len(set(columns.values())) == len(columns) else None


def window_inputs(function: dict) -> dict[str, str] | None:
    """关联窗口还需要恰好三列，分别提供起点、终点和实际时刻。"""
    return time_inputs(function) if len(function["inputs"]) == 4 else None


def _field(leaf: object) -> str | None:
    """单字段叶子不能附带条件、常量或另一种解释。"""
    match leaf:
        case {"field": str(name)} if len(leaf) == 1:
            return name
    return None


def _edge(node: object) -> tuple[str, str, str] | None:
    """保留原操作符。相等不是有向的窗口边界，不能降级为不晚于。"""
    match node:
        case {"op": "lt" | "le" | "eq", "left": left, "right": right} if len(node) == 3:
            if (a := _field(left)) and (b := _field(right)):
                return a, b, node["op"]
    return None


def time_comparisons(
    rule: dict, columns: dict[str, str], *, output: str | None = None,
) -> tuple[tuple[str, str, str], ...]:
    """只核准目标布尔项的无条件单分支。未指名时仍要求整条规则只有一项且用齐所有属性。"""
    outputs = rule["outputs"]
    if output is None and len(outputs) != 1:
        return ()
    name = next(iter(outputs)) if output is None else output
    selected = outputs.get(name)
    if (
        not selected or not name.strip() or selected.get("type") != "boolean" or not selected.get("label", "").strip()
        or selected.keys() - {"type", "label", "cases"}
    ):
        return ()
    match selected.get("cases"):
        case [{"value": expr} as branch] if len(branch) == 1:
            pending = [expr]
        case _:
            return ()
    comparisons = []
    used = set()
    while pending:
        node = pending.pop()
        match node:
            case {"op": "and", "left": left, "right": right} if len(node) == 3:
                pending.extend((right, left))
            case _:
                edge = _edge(node)
                # 未指名的旧入口只支持有向比较，不能由相等关系推导先后。
                if not edge or edge[0] == edge[1] or (output is None and edge[2] == "eq"):
                    return ()
                comparisons.append(edge)
                used.update(edge[:2])
    if output is None and not columns.keys() <= used:
        return ()
    # 其他输出可以独自引用不同输入，当前判断只能比较已核实的时间属性或观察参数。
    if not used <= rule["inputs"].keys() or not used <= columns.keys() | {rule.get("appliesAt")}:
        return ()
    return tuple(comparisons)


def published_window(rule: dict, columns: dict[str, str]) -> Window | None:
    """合取可交换，两项比较必须恰好组成一条覆盖三个不同属性输入的有向链。"""
    outputs = rule["outputs"]
    if len(outputs) != 1:
        return None
    name, output = next(iter(outputs.items()))
    if not name.strip() or output.get("type") != "boolean" or output.keys() - {"type", "label", "cases"}:
        return None
    match output.get("cases"):
        case [{"value": expr} as branch] if len(branch) == 1:
            pass
        case _:
            return None
    match expr:
        case {"op": "within", "start": a, "value": b, "endExclusive": c} if len(expr) == 4:
            start, actual, end = _field(a), _field(b), _field(c)
            lower, upper = True, False
        case {"op": "and", "left": left, "right": right} if len(expr) == 3:
            first, second = _edge(left), _edge(right)
            if not first or not second or "eq" in (first[2], second[2]):
                return None
            if first[1] != second[0]:
                first, second = second, first
            start, actual, left_op = first
            middle, end, right_op = second
            lower, upper = left_op == "le", right_op == "le"
            if actual != middle:
                return None
        case _:
            return None
    if {start, actual, end} != columns.keys():
        return None
    return Window(columns[start], columns[end], columns[actual], lower, upper, name)
