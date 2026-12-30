"""逐键复算同一份时间规则回执。所有目标判断都能与原件对上后，才按期望真值筛选。"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .verdict import _Missing, _check_output


@dataclass(frozen=True, repr=False)
class RowCondition:
    """受信端已从同一条规则核准的输出、用户所需的真假方向和实际比较。"""

    output: str
    expected: bool
    comparisons: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True, repr=False)
class RowCheck:
    """值为 None 仅表示已核实的输入缺失。missing 留存输入名及原始原因，展示按授权取标签。"""

    output: str
    expected: bool
    value: bool | None
    facts: tuple[tuple[str, str], ...]
    comparisons: tuple[str, ...]
    missing: tuple[tuple[str, str], ...]


@dataclass(frozen=True, repr=False)
class RowVerdict:
    """matches 依次区分命中、排除与仍需核实。即使结论已定也保留其他条件的检查结果。"""

    key: str | int
    matches: bool | None
    checks: tuple[RowCheck, ...]


def _matches(checks: list[RowCheck], match: Literal["all", "any"]) -> bool | None:
    """缺项只有在能改变组合结果时才使整行待核。"""
    outcomes = {None if c.value is None else c.value is c.expected for c in checks}
    if match == "all" and False in outcomes:
        return False
    if match == "any" and True in outcomes:
        return True
    return None if None in outcomes else match == "all"


def verify_row_verdicts(
    items: Sequence[dict], *, keys: Sequence[str | int], observed: datetime, parameter: str,
    fields: dict[str, tuple[str, str]], conditions: tuple[RowCondition, ...], match: Literal["all", "any"],
) -> tuple[RowVerdict, ...] | str:
    """按请求键序返回结果。调用方从同版规则绑定全部属性的名称和用途、逐项比较，并传完整原件行。"""
    try:
        if (
            not conditions or match not in ("all", "any") or parameter in fields
            or any(type(c) is not RowCondition or type(c.expected) is not bool for c in conditions)
            or len({c.output for c in conditions}) != len(conditions)
            or any(not isinstance(group, Sequence) or isinstance(group, (str, bytes, bytearray))
                   for group in (keys, items))
            or len(keys) > 50 or len(keys) != len(items) or len(set(keys)) != len(keys)
            or any(type(k) not in (str, int) for k in keys)
        ):
            return "verdict_mismatch"
        rows = {row["key"]: row for row in items}
        if rows.keys() != set(keys) or any(type(k) not in (str, int) for k in rows):
            return "verdict_mismatch"
        results = []
        for key in keys:
            item = rows[key]
            checks = []
            for condition in conditions:
                name = condition.output
                checked = _check_output(
                    item, observed=observed, parameter=parameter, output=name,
                    fields=fields, comparisons=condition.comparisons,
                )
                if isinstance(checked, str):
                    # 有值却报未知、缺列或格式错误，都不能作为可信的待核项。
                    return "verdict_mismatch" if checked == "missing_input" else checked
                if isinstance(checked, _Missing):
                    answer = item["outputs"][name]
                    missing = checked.missing
                    if (
                        answer.keys() != {"unknown", "missing"} or answer["unknown"] is not True
                        or type(answer["missing"]) is not list or len(answer["missing"]) != len(missing)
                        or set(answer["missing"]) != {k for k, _ in missing}
                    ):
                        return "verdict_mismatch"
                    value = None
                else:
                    value, missing = checked.value, ()
                checks.append(RowCheck(name, condition.expected, value, checked.facts, checked.comparisons, missing))
            results.append(RowVerdict(key, _matches(checks, match), tuple(checks)))
        return tuple(results)
    except (KeyError, AttributeError, ValueError, TypeError):
        return "verdict_mismatch"
