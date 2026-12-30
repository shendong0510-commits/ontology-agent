"""核对明细与上级的键对，再按一笔业务行计算。原始组的授权、页序和列约束由应用交接时核对。"""

from dataclasses import replace
from datetime import datetime

from ontology_agent.domain.anchored_quantity import (
    Calculation, Condition, LineDecision, OneOf, Ordered, ParentCondition, Positive,
)
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.quantities import AtOrBefore, Equals, QuantityRow

from .quantities import amount_parts, exact_sum


class QuantityGap(ValueError):
    """只携带可核对的停因，不把未知事实转成业务排除。"""


def _amount(raw: object) -> tuple[int, int]:
    parts = amount_parts(str(raw) if type(raw) is int else raw)
    if parts is None:
        raise QuantityGap("invalid_amount")
    return parts


def _unit(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise QuantityGap("missing_unit")
    return value


def baseline(raw: object, unit: object) -> Calculation:
    """主体只计一次。基准值不可用时仍保留可独立核准的单位。"""
    valid = _unit(unit)
    try:
        return Calculation(baseline=exact_sum([_amount(raw)]), baseline_unit=valid)
    except (QuantityGap, OverflowError):
        return Calculation(baseline_unit=valid, gaps=("invalid_baseline",))


def _check(term: Condition, fields: dict, observed: datetime) -> bool:
    """先按声明验证类型和空值含义。时间先后与截至时点是两个独立判断。"""
    if isinstance(term, Positive):
        return _amount(fields[term.field])[0] > 0
    if isinstance(term, OneOf):
        raw = fields[term.field]
        if type(raw) is not str or not raw.strip() or "\x00" in raw:
            raise QuantityGap("unknown_condition")
        return raw in term.values
    if isinstance(term, Equals):
        raw = fields[term.field]
        if type(raw) is not type(term.value):
            raise QuantityGap("unknown_condition")
        return raw == term.value
    names = (term.field,) if isinstance(term, AtOrBefore) else (term.before, term.after)
    times = [event_instant(fields[name]) for name in names]
    if any(value is None and (fields[name] is not None or not term.null_means_unseen)
           for name, value in zip(names, times, strict=True)):
        raise QuantityGap("unknown_time")
    if None in times:
        return False
    return times[0] <= (times[1] if isinstance(term, Ordered) else observed)


def index_lines(rows: tuple[QuantityRow, ...], *, by_origin: bool) -> dict[str | int, QuantityRow]:
    """同键事实不可改变。多条明细可以共用同一上级，但上级的事实必须处处相同。"""
    found, known = {}, {}
    for row in rows:
        if known.setdefault(row.key, row.properties) != row.properties:
            raise QuantityGap("conflict")
        earlier = found.setdefault(row.origin if by_origin else row.key, row)
        if earlier.key != row.key or earlier.origin != row.origin:
            raise QuantityGap("conflict")
    return found


def _matches(raw: object, key: str | int) -> bool:
    """外键类型和传输字形已经应用核验。仅整数声明允许按数值还原文本。"""
    if type(key) is int and type(raw) is str:
        raw = int(raw)
    return type(raw) is type(key) and raw == key


def _calculate(
    base: Calculation, values: list[tuple[dict, bool]], amount: str,
    deductions: tuple[str, ...], empty_means_zero: bool,
) -> Calculation:
    """逐列核实所有原值，仅对入选行求和。保留原始位数，一列缺量不撤回独立的其他列。"""
    allowed = empty_means_zero or any(included for _, included in values)
    gaps = list(base.gaps)
    totals, inputs = {}, {}
    for column in (amount, *deductions):
        field = column.rsplit(".", 1)[-1]
        parts = []
        try:
            for fields, included in values:
                part = _amount(fields[field])
                if included:
                    parts.append(part)
            if allowed:
                totals[column] = exact_sum(parts)
                inputs[column] = [(-coefficient, scale) for coefficient, scale in parts]
        except (QuantityGap, OverflowError) as exc:
            reason = "precision_exceeded" if isinstance(exc, OverflowError) else str(exc)
            gaps.append(reason if column == amount else f"{reason}:{column}")

    if not allowed:
        gaps.append("missing_zero_rule")
    difference = balance = None
    if base.baseline is not None and amount in totals:
        # 差额和余量都从一次基准和逐笔原值对齐，不能用低精度上下文做中间减法。
        parts = [_amount(format(base.baseline, "f")), *inputs[amount]]
        try:
            difference = exact_sum(parts)
            if deductions and all(name in totals for name in deductions):
                for name in deductions:
                    parts.extend(inputs[name])
                balance = exact_sum(parts)
        except OverflowError:
            gaps.append("difference_precision_exceeded" if difference is None else "balance_precision_exceeded")
    return replace(
        base, total=totals.get(amount), difference=difference, balance=balance, gaps=tuple(gaps),
        deductions=tuple((name, totals.get(name)) for name in deductions),
    )


def assess_lines(
    base: Calculation, rows: tuple[QuantityRow, ...], parents: dict[str | int, QuantityRow], *,
    amount: str, unit: str | None, fixed_unit: str | None, conditions: tuple[Condition, ...],
    parent_subject_key: str | None, parent_conditions: tuple[ParentCondition, ...],
    observed: datetime, empty_means_zero: bool, detail_parent_key: str | None = None,
    deductions: tuple[str, ...] = (),
) -> Calculation:
    """明细已在原批次核重后按主体分组。用明细键从整批反查结果取上级，按原始属性推导资格。"""
    expected = base.baseline_unit or fixed_unit
    if fixed_unit and expected != fixed_unit:
        raise QuantityGap("unit_mismatch")

    decisions, values = [], []
    for row in rows:
        fields = dict(row.properties)
        actual = _unit(fields[unit] if unit else fixed_unit)
        if expected is not None and expected != actual:
            raise QuantityGap("unit_mismatch")
        expected = actual
        parent = parents.get(row.key)
        checks = tuple((term, _check(term, fields, observed)) for term in conditions)
        parent_checks = ()
        if parent_subject_key is not None:
            if parent is None:
                raise QuantityGap("missing_parent")
            if detail_parent_key is not None and not _matches(fields[detail_parent_key], parent.key):
                raise QuantityGap("wrong_parent")
            facts = dict(parent.properties)
            # 上级同属须靠绑定的直接外键证明。即使本行已知不合格，也不能跳过这次核对。
            if not _matches(facts[parent_subject_key], row.origin):
                raise QuantityGap("wrong_subject")
            parent_checks = tuple((term, _check(term, facts, observed)) for term in parent_conditions)
        decision = LineDecision(row, parent, checks, parent_checks)
        decisions.append(decision)
        values.append((fields, decision.included))

    result = replace(base, decisions=tuple(decisions), unit=expected)
    if expected is None:
        raise QuantityGap("missing_unit")
    return _calculate(result, values, amount, deductions, empty_means_zero)
