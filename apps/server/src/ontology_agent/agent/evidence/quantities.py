"""核实完整原始明细的资格与精确合计。前序部分观察可反驳完整结果，不能参与累加。"""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.quantities import (
    Equals, QuantityClaim, QuantityObservation, QuantityRow, QuantityTarget,
)
from ontology_agent.domain.reading import QuantityStatus, ReadOption, View


_DIGITS = 38


@dataclass(frozen=True)
class _Line:
    """同键按原值核对。两个状态即使都被排除也未必相容，实际时刻则比较同一瞬间。"""

    coefficient: int
    scale: int
    facts: tuple[str | bool | datetime | None, ...]
    failed: tuple[str, ...]


def _present(value: str | None) -> bool:
    return isinstance(value, str) and bool(value.strip())


def amount_parts(raw: object) -> tuple[int, int] | None:
    """非负定点文本拆为整数和小数位数；负量和无效字形都不能进入合计。"""
    if type(raw) is not str or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        return None
    whole, _, fraction = raw.partition(".")
    whole, fraction = whole.lstrip("0"), fraction.rstrip("0")
    # 小数点后有效数字之前的零仍占位。先限位再转整数，避免超长输入参与运算。
    if len(whole) + len(fraction) > _DIGITS:
        raise OverflowError
    return int(whole + fraction or "0"), len(fraction)


def _line(target: QuantityTarget, row: QuantityRow, observed: datetime) -> _Line | None:
    """校验同一行全部原值。任一列缺失或不合法时整行未知，不能凭另一个不满足的条件排除。"""
    rule = target.rule
    fields = dict(row.properties)
    if len(fields) != len(row.properties) or fields.get(rule.unit) != target.unit:
        return None
    amount = amount_parts(fields.get(rule.amount))
    if amount is None:
        return None

    facts, failed = [], []
    for term in rule.conditions:
        if term.field not in fields:
            return None
        value = fields[term.field]
        if isinstance(term, Equals):
            if type(value) is not type(term.value):
                return None
            passed = value == term.value
        elif value is None and term.null_means_unseen:
            passed = False
        else:
            value = event_instant(value)
            if value is None:
                return None
            passed = value <= observed
        facts.append(value)
        if not passed:
            failed.append(term.field)
    return _Line(*amount, tuple(facts), tuple(failed))


def exact_sum(parts: list[tuple[int, int]]) -> Decimal:
    """合计与差额共用定点对齐。只对减项取反，不能用调用方的 Decimal 精度舍入结果。"""
    scale = max((places for _, places in parts), default=0)
    total = 0
    for coefficient, places in parts:
        aligned = coefficient * 10 ** (scale - places)
        if abs(aligned) >= 10 ** _DIGITS:
            raise OverflowError
        total += aligned
    # 对齐后计入全部小数位，不再删除相加产生的末尾零来规避上限。
    if abs(total) >= 10 ** _DIGITS:
        raise OverflowError
    return Decimal(f"{total}e-{scale}")


def _matches_row(row: QuantityRow, target: QuantityTarget, source: QuantityObservation) -> bool:
    """页归属与起止键均须可回查。只有声明为整数的键能用整数，不接受布尔值。"""
    return (
        row.object_type == target.rule.object_type and type(row.origin) is type(target.key)
        and row.origin == target.key and row.receipt == source.receipt
        and type(row.page) is int and 1 <= row.page <= len(source.request_ids)
        and row.request_id == source.request_ids[row.page - 1]
        and (type(row.key) is int if target.rule.key_type == "integer" else _present(row.key))
    )


def assess_quantity(
    view: View, target: QuantityTarget, options: tuple[ReadOption, ...], *, pending_revision: str | None = None,
) -> tuple[QuantityClaim | None, QuantityStatus]:
    """用本轮仍合格的读法核对尝试账和回包。只有原始事实齐全、无冲突的完整观察可登记。"""
    if target.scope != view.scope or target.task_id != view.task_id or view.event_request is not None:
        return None, "stale"
    requests = view.quantity_requests
    latest = view.observation
    sources = view.previous if latest is None else (*view.previous, latest)
    # 最新观察丢失也不能掩盖旧请求或前序观察所属的口径已经失效。
    if (requests or sources) and (
        not options or target.rule.grain != view.required_grain
        or any(not target.matches(req.target) for req in requests)
        or any(
            not isinstance(item, QuantityObservation) or item.scope != view.scope
            or item.coverage == "stale" or not target.matches(item.request.target) for item in sources
        )
    ):
        return None, "stale"
    if latest is None:
        attempted = view.attempted or requests or view.previous or pending_revision is not None
        return None, "invalid" if attempted else "missing"

    # 按实际派发顺序与每次版本重核。图重建后仍须能识别无尝试的缓存、换回包和遗漏的观察。
    revisions = {req.revision for req in requests}
    if (
        len(requests) != len(sources) or len(requests) != len(view.attempted)
        or {req.option_ref for req in requests} != view.attempted
        or len(revisions) != len(requests) or view.revision in revisions or not all(map(_present, revisions))
        or (pending_revision is not None and pending_revision != requests[-1].revision)
    ):
        return None, "invalid"

    available = {option.ref: option for option in options}
    observed = event_instant(target.as_of)
    receipts, pages = {target.sources[1]}, {target.sources[2]}
    known = {}
    for request, source in zip(requests, sources, strict=True):
        option = available.get(request.option_ref)
        if (
            option is None or source.request != request or observed is None
            or request.operation != option.operation or request.signature != option.signature
            or request.grain != option.grain
        ):
            return None, "invalid"
        if source.coverage not in ("complete", "partial"):
            return None, "unknown_coverage"
        if (
            (source is not latest and source.coverage != "partial")
            or not _present(source.receipt) or source.receipt in receipts or not _present(source.data_version)
            or not source.request_ids or not all(map(_present, source.request_ids))
            or len(set(source.request_ids)) != len(source.request_ids) or not pages.isdisjoint(source.request_ids)
        ):
            return None, "invalid"
        receipts.add(source.receipt)
        pages.update(source.request_ids)
        current = {}
        for row in source.rows:
            if not _matches_row(row, target, source):
                return None, "invalid"
            try:
                line = _line(target, row, observed)
            except OverflowError:
                return None, "precision_exceeded"
            if line is None:
                return None, "invalid"
            if known.setdefault(row.key, line) != line:
                return None, "conflict"
            current[row.key] = line

    # 只检查本次去重后的行。量值非负，已见行对齐后若已超限，补齐缺页也无法恢复精度。
    try:
        value = exact_sum([(line.coefficient, line.scale) for line in current.values() if not line.failed])
    except OverflowError:
        return None, "precision_exceeded"
    if latest.coverage == "partial":
        return None, "partial"
    # 前序不满足资格的行也必须能在完整结果中找到，否则读法可能提前删过记录。
    if current.keys() != known.keys():
        return None, "conflict"
    if not target.empty_means_zero and all(line.failed for line in current.values()):
        return None, "missing_zero_rule"
    decisions = tuple((key, line.failed) for key, line in current.items())
    return QuantityClaim(value, latest, decisions), "verified"
