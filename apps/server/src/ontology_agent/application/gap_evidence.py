"""将主体已核明细对齐到另查的完整上级集合。首读与复核共用同一份逐笔核算。"""

from dataclasses import dataclass, replace
from decimal import Decimal

from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import (
    QuantityGap, _calculate, _check, baseline as check_baseline,
)
from ontology_agent.agent.evidence.quantities import amount_parts, exact_sum
from ontology_agent.domain.anchored_quantity import Calculation, LineDecision
from ontology_agent.domain.event_window import event_instant

from .anchored_quantity import AnchoredEvidence, BatchRule
from .measure_lookup import key


@dataclass(frozen=True, repr=False)
class ParentGap:
    """unit 随上级原值保留。included 始终按主体口径和单位，lines 同时保留排除依据。"""

    key: str | int
    eligible: bool | None
    baseline: Decimal | None
    unit: str | None
    included: Decimal | None
    difference: Decimal | None
    lines: tuple[LineDecision, ...]
    gap: str | None = None


@dataclass(frozen=True, repr=False)
class GapEvidence:
    """difference 为主体基准减上级基准合计。已证无上级时只返回空集合，不造零。"""

    parents: tuple[ParentGap, ...] = ()
    difference: Decimal | None = None
    gap: str | None = None


def _group(item: AnchoredEvidence, parents: dict) -> dict:
    """主体侧证明每笔上级的归属。明细侧连被排除的行也要能在同一集合找到原值。"""
    rule = item.rule
    upper = rule.parent_owner_link.target
    owner = rule.parent_subject_key.ref.ref.partition(".")[2]
    foreign = rule.detail_parent_key.ref.ref.partition(".")[2]
    subject = rule.detail_subject_key.ref.ref.partition(".")[2]
    unit = rule.unit.ref.ref.partition(".")[2]
    grouped = {k: [] for k in parents}
    for pk, props in parents.items():
        if key(upper, pk) != pk or key(rule.subject, props[owner]) != item.key:
            raise QuantityGap("conflict")

    seen = {}
    for line in item.decisions:
        row, old = line.row, line.parent
        fields = dict(row.properties)
        if (
            old is None or old.key not in parents or old.object_type != upper.name
            or row.object_type != rule.detail_link.target.name or fields[unit] != item.unit
            or old.origin != row.key or row.origin != item.key
            or key(rule.subject, fields[subject]) != item.key or key(upper, fields[foreign]) != old.key
            or any(not same_record(value, parents[old.key][name]) for name, value in old.properties)
        ):
            raise QuantityGap("conflict")
        # 同键同值的分支只记一次，不能按返回顺序选一条互相冲突的记录。
        facts = fields, old.key, line.checks, line.parent_checks
        if row.key in seen:
            if not same_record(seen[row.key], facts):
                raise QuantityGap("conflict")
            continue
        seen[row.key] = facts
        grouped[old.key].append(line)
    return grouped


def _parent(
    item: AnchoredEvidence, pk: str | int, props: dict, lines: tuple[LineDecision, ...],
    baseline: str | None, unit: str | None,
) -> ParentGap:
    """上级资格独立于明细存在性。没有获准的上级基准时，仍能给出已核实的计入量。"""
    rule = item.rule
    base = Calculation()
    gap = "missing_baseline"
    if baseline and unit:
        try:
            base = check_baseline(props.get(baseline), props.get(unit))
            gap = next(iter(base.gaps), None)
            if base.baseline_unit != item.unit:
                gap = "unit_mismatch"
        except QuantityGap as error:
            gap = str(error)

    result = ParentGap(pk, None, base.baseline, base.baseline_unit, None, None, lines)
    try:
        eligible = all(_check(term, props, event_instant(item.as_of)) for term in rule.parent_conditions)
    except (QuantityGap, KeyError):
        return replace(result, gap="unknown_condition")
    if not eligible:
        return replace(result, eligible=False, gap="ineligible")

    # 沿用 E13 的原判定、定点对齐和空集约定。这里比较主体主量，不扣余量中的其他列。
    values = [(dict(line.row.properties), line.included) for line in lines]
    checked = _calculate(
        base if not gap else Calculation(), values, rule.amount.ref.ref, (), rule.empty_means_zero,
    )
    if checked.gaps:
        gap = "missing_zero_rule" if "missing_zero_rule" in checked.gaps else "precision_exceeded"
    return replace(result, eligible=True, included=checked.total, difference=checked.difference, gap=gap)


def verify_gap(
    item: AnchoredEvidence, parents: dict[str | int, dict], *,
    baseline: str | None = None, unit: str | None = None,
) -> GapEvidence:
    """调用方先核实 E13 主项、完整上级页组和空组证据。可选基准与单位为本次获准的同行短列名。"""
    rule = item.rule
    if (
        type(rule) is not BatchRule or not rule.parent_owner_link or not rule.parent_subject_key
        or not rule.detail_parent_key or not rule.unit or item.difference is None
        or item.difference <= 0 or item.baseline is None or item.total is None
        or not item.unit or item.unit != item.baseline_unit
    ):
        return GapEvidence(gap="invalid_source")
    try:
        groups = _group(item, parents)
        checked = tuple(
            _parent(item, pk, parents[pk], tuple(lines), baseline, unit) for pk, lines in groups.items()
        )
        # 分组后的实计量必须能回到主项。这里不以差额倒推任何一笔，缺证的上级仍保留原缺口。
        parts = [amount_parts(format(row.included, "f")) for row in checked if row.included is not None]
        if exact_sum(parts) != item.total:
            return GapEvidence(gap="conflict")
    except (QuantityGap, KeyError, OverflowError):
        return GapEvidence(gap="conflict")
    if not checked:
        return GapEvidence()
    if gap := next((row.gap for row in checked if row.gap), None):
        return GapEvidence(checked, gap=gap)
    # 每笔上级基准只进一次合计。负差额保留在原笔，不能拿来填补另一笔的正差额。
    total = _calculate(
        Calculation(baseline=item.baseline), [(props, True) for props in parents.values()], baseline, (), False,
    )
    return GapEvidence(checked, total.difference, "precision_exceeded" if total.gaps else None)
