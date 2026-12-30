"""只对同一上游、同一单位的原件做有条件的数量对照。核量器给出逐笔差额，超额不能冲抵。"""

from dataclasses import dataclass

from ontology_agent.agent.evidence.quantities import amount_parts, exact_sum

from .anchored_quantity import AnchoredEvidence
from .object_values import ObjectFact
from .quantity_presentation import number, subtotal


@dataclass(frozen=True)
class Coverage:
    """核实结果和建议分别交付。部分数量只能证明不足下界，不能当作完整需求。"""

    text: str = ""
    formula: str = ""
    gap: str = ""
    advice: str = ""


def compare_amounts(
    items: tuple[AnchoredEvidence, ...], resources: tuple[ObjectFact, ...], label: str,
) -> Coverage:
    """上游身份和完整范围已经核实。当前原值没有跨行相加声明，多键时只保留各自事实。"""
    if len(resources) != 1:
        return Coverage(gap=f"有多笔{label}，缺少可相加的依据，无法核实总量是否足够。")
    value = resources[0].value
    if value.value is None or not value.unit:
        return Coverage(gap=f"{label}缺少数值或单位，无法核对能否覆盖差额。")
    known = {row.key: row for row in items if row.difference is not None}
    if len({row.key for row in items}) != len(items):
        return Coverage(gap="部分记录重复，无法合计差额。")
    if not known:
        return Coverage(gap="没有已核实的差额，无法判断数量是否足够。")
    unit = value.unit
    if any(row.unit != unit for row in known.values()):
        return Coverage(gap=f"差额与{label}的单位不一致，无法直接比较。")
    positive = [row.difference for row in known.values() if row.difference > 0]
    try:
        # 与单笔核量共用定点对齐，不能让当前 Decimal 精度截断差值。
        parts = [amount_parts(format(n, "f")) for n in positive]
        available = amount_parts(str(value.value))
        if not available or None in parts:
            return Coverage(gap=f"无法按已核数值比较{label}与差额。")
        need = exact_sum(parts)
        delta = exact_sum([*parts, (-available[0], available[1])])
    except OverflowError:
        return Coverage(gap="数值超出可精确计算的范围，无法核实合计。")

    partial = len(known) < len(items)
    if partial and delta <= 0:
        return Coverage(gap="还有记录的差额未核实，无法判断数量是否足够。")
    gap = "部分差额未核实，只能确定短缺的下限。" if partial else ""
    count = len(positive)
    total = f"已核实的 {count} 笔缺口{'合计' if count > 1 else '为'} {number(need)} {unit}"
    limit = f"{label} {number(value.value)} {unit}只计一次"
    advice = ""
    if delta > 0:
        conclusion = f"即使全部可用，{'至少' if partial else ''}还差 {number(delta)} {unit}。"
        # 已核实为零时没有可供共用的量。正数仅供核实，不据此安排份额。
        if not partial and count > 1 and available[0] > 0:
            advice = f"建议确认{label} {number(value.value)} {unit}中有多少可供这 {count} 笔缺口共用。"
    elif need == 0:
        return Coverage("各笔都已达到基准，没有缺口。", "逐笔核实后没有正差额，无需扣减共享量。")
    elif delta == 0:
        conclusion = "若全部可用，正好补足缺口。"
    else:
        conclusion = f"若全部可用，补足缺口后还多 {number(delta.copy_abs())} {unit}。"
    formula = (f"只计正差额，{subtotal(positive, need, unit)}。同一条{label}只计一次，"
               f"{number(need)} − {number(value.value)} = {number(delta)} {unit}。")
    return Coverage(f"{conclusion}{total}，{limit}。", formula, gap, advice)
