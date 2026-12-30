"""用同时返回的输入逐项复核时间比较。只给出可解释的布尔判断，缺值不参与求值。"""

from dataclasses import dataclass
from datetime import datetime
from operator import eq, le, lt

from ontology_agent.domain.event_window import event_instant

_COMPARISONS = {"lt": (lt, "早于"), "le": (le, "不晚于"), "eq": (eq, "等于")}


@dataclass(frozen=True, repr=False)
class Verdict:
    """业务说明只保留已核准的名称、原值和有向比较，原始表达式留在受权端。"""

    value: bool
    facts: tuple[tuple[str, str], ...]
    comparisons: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class _Missing:
    """按表达式的引用顺序记录缺项和仍可核实的输入，原因只保留给受信调用方。"""

    missing: tuple[tuple[str, str], ...]
    facts: tuple[tuple[str, str], ...]
    comparisons: tuple[str, ...]


def verify_verdict(
    item: dict, *, observed: datetime, parameter: str, output: str,
    fields: dict[str, tuple[str, str]], comparisons: tuple[tuple[str, str, str], ...],
) -> Verdict | str:
    """单项入口保持缺值即停止，不能将未知当成否定。"""
    checked = _check_output(
        item, observed=observed, parameter=parameter, output=output, fields=fields, comparisons=comparisons,
    )
    if isinstance(checked, _Missing):
        first = checked.missing[0][0]
        return "missing_actual" if fields[first][1] == "actualTime" else "missing_input"
    return checked


def _check_output(
    item: dict, *, observed: datetime, parameter: str, output: str,
    fields: dict[str, tuple[str, str]], comparisons: tuple[tuple[str, str, str], ...],
) -> Verdict | _Missing | str:
    """平台已核完整签名。只复算目标项依赖，缺项也要核完其他输入和观察参数。"""
    inputs, outputs = item["inputs"], item["outputs"]
    if not comparisons or inputs.keys() != fields.keys() | {parameter} or output not in outputs:
        return "verdict_mismatch"
    instants = {}
    names = {parameter: "观察时点"}
    facts = []
    missing = {}
    # 平台不保证字典顺序。按首次参与比较的次序展示事实，重复使用的列只列一次。
    order = dict.fromkeys(key for left, right, _ in comparisons for key in (left, right))
    order[parameter] = None
    if not order.keys() <= inputs.keys():
        return "verdict_mismatch"
    for key in order:
        raw = inputs[key]
        if raw.get("unknown") is True:
            if (
                key == parameter or raw.keys() != {"unknown", "reason"}
                or type(raw["reason"]) is not str or not raw["reason"].strip()
            ):
                return "verdict_mismatch"
            names[key] = fields[key][0]
            missing[key] = raw["reason"]
            continue
        if raw.keys() != {"value"} or (instant := event_instant(raw["value"])) is None:
            return "missing_input"
        instants[key] = instant
        if key == parameter:
            if instant != observed:
                return "verdict_mismatch"
            continue
        label, role = fields[key]
        if role == "actualTime" and instant > observed:
            return "future_actual"
        names[key] = label
        facts.append((label, raw["value"]))

    # 平台返回 false 时也必须能逐项复算，不能因一项为假而略过另一项的缺口。
    expected = True
    steps = []
    for left, right, op in comparisons:
        if op not in _COMPARISONS:
            return "verdict_unsupported"
        compare, relation = _COMPARISONS[op]
        if left in missing or right in missing:
            status = "缺少" + "、".join(names[k] for k in (left, right) if k in missing)
        else:
            passed = compare(instants[left], instants[right])
            expected &= passed
            status = "成立" if passed else "不成立"
        steps.append(f"{names[left]}{relation}{names[right]}（{status}）")
    if missing:
        return _Missing(tuple(missing.items()), tuple(facts), tuple(steps))
    answer = outputs[output]
    if answer.get("unknown") is True:
        return "missing_input"
    if answer.keys() != {"value", "case"} or type(answer["case"]) is not int or answer["case"] != 1:
        return "verdict_mismatch"
    if answer["value"] is not expected:
        return "verdict_mismatch"
    return Verdict(expected, tuple(facts), tuple(steps))
