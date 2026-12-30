"""按核准口径组织数量结论和算式。只格式化已经核实的值，不从报数或缺项补出事实。"""

from decimal import Decimal, localcontext
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .anchored_quantity import AnchoredEvidence
    from .batch_plan import BatchPlan


def number(value: Decimal | str | int) -> str:
    """只收掉定点小数末尾的零。Decimal.normalize 会按当前精度舍入长数。"""
    text = format(value, "f") if isinstance(value, Decimal) else str(value)
    return text.rstrip("0").rstrip(".") if "." in text else text


def subtotal(included: list, value: Decimal, unit: str) -> str:
    """只有多个加数才需要展开。原始精度和未计入的记录另列在来源中。"""
    total = f"{number(value)} {unit}"
    if len(included) < 2:
        return total
    return " + ".join(map(number, included)) + " = " + total


def quantities(plan: BatchPlan, item: AnchoredEvidence) -> dict:
    """按所问和必要输入选取已发布的量。未知项保留名称，独立核准的基准不随明细一起撤下。"""
    rule = plan.binding.rule
    spec = plan.item.definition["measure"]
    asked = {*plan.targets, *(c.part for c in plan.claims)}
    if any(c.covers_difference for c in plan.claims):
        asked.add("balance")
    if "balance" in asked:
        asked.update(("difference", *(c.ref.ref for c in rule.balance.deductions)))
    if "difference" in asked:
        asked.update(("baseline", "quantity"))
    values = {
        "baseline": (rule.baseline.definition["name"], item.baseline, item.baseline_unit),
        "quantity": (plan.label, item.total, item.unit),
        "difference": (spec["baseline"]["differenceName"], item.difference, item.unit),
    }
    if rule.balance:
        totals = dict(item.deductions)
        for column in rule.balance.deductions:
            values[column.ref.ref] = (column.definition["name"], totals.get(column.ref.ref), item.unit)
        values["balance"] = (rule.balance.name, item.balance, item.unit)
    if any(values[key][1] is None for key in asked) and item.baseline is not None:
        asked.add("baseline")
    return {key: value for key, value in values.items() if key in asked}


def _reported(actual: Decimal, stated: Decimal, unit: str) -> str:
    """核对报数只用于解释差异。允许差额为负，保留小数对齐和进位所需的全部位数。"""
    if actual == stated:
        return "与报数一致"
    with localcontext() as context:
        context.prec = max(actual.adjusted(), stated.adjusted()) - min(
            actual.as_tuple().exponent, stated.as_tuple().exponent,
        ) + 2
        delta = (actual - stated).copy_abs()
    direction = "多" if actual > stated else "少"
    return f"比报数 {number(stated)} {unit}{direction} {number(delta)} {unit}"


def _coverage(amount: Decimal, difference: Decimal, unit: str, separate: bool) -> str:
    """单项只与核准的正差额比较。报数不同要单列实际差额，相等时不重复同一个数字。"""
    if amount == difference:
        return "正好覆盖全部差额"
    if separate:
        return "不足以覆盖全部差额" if amount < difference else "超过了差额"
    verb = "不足以覆盖" if amount < difference else "超过"
    return f"{verb} {number(difference)} {unit}的差额"


def statement(plan: BatchPlan, item: AnchoredEvidence, values: dict, subject: str) -> tuple[str, bool]:
    """先回答扣减能否覆盖差额，再列出核过的基准和计入量，逐笔明细与计算过程留在依据中。"""
    covered = {c.part for c in plan.claims if c.covers_difference}
    requested = {*plan.targets, *(c.part for c in plan.claims)}
    single = len(item.deductions) == 1 and item.deductions[0][0] in covered
    compare = single and item.deductions[0][1] is not None and item.difference is not None and item.difference > 0
    statements = {}
    report = ""
    incompatible = False
    for part, (label, actual, unit) in values.items():
        if actual is None:
            continue
        if covered and part == "difference":
            # 该项已经核准为基准减主量。长口径名随展开算式保留。
            label = "差额"
        notes = []
        if part == "difference" and plan.requested_unit and plan.requested_unit != unit:
            # 用户指定的单位不参与计算或筛选。按行交付已核实的原单位数值，不自行换算。
            notes.append(f"与所问的“{plan.requested_unit}”单位不同，无法换算")
            incompatible = True
        for claim in plan.claims:
            if claim.part != part or claim.value is None:
                continue
            if claim.unit and claim.unit != unit:
                notes.append(f"报数 {number(claim.value)} {claim.unit}，单位不同，无法比较")
                incompatible = True
            elif not (covered and part == "difference" and actual == claim.value):
                notes.append(_reported(actual, claim.value, unit))
        if part == "difference" and actual < 0:
            notes.append(f"超出{values['baseline'][0]} {number(actual.copy_abs())} {unit}")
        if part == "quantity" and actual == 0 and not any(d.included for d in item.decisions):
            reason = "没有符合条件的明细" if item.decisions else "未找到明细"
            notes.append(f"{reason}，按口径计零")
        text = f"{label} {number(actual)} {unit}"
        if compare and part == "difference":
            if notes:
                report = f"实际{text}，{'，'.join(dict.fromkeys(notes))}"
            continue
        if notes:
            text += f"（{'，'.join(dict.fromkeys(notes))}）"
        statements[part] = text

    # 只用已核的扣减和差额作对照。多项扣减后的余量不能归给其中一项。
    lead = []
    if compare:
        part, amount = item.deductions[0]
        lead.extend((statements.pop(part), _coverage(amount, item.difference, item.unit, bool(report))))
    elif "difference" in statements:
        lead.append(statements.pop("difference"))
    for part, amount in item.deductions:
        if part not in statements:
            continue
        text = statements.pop(part)
        if part in covered and item.difference is not None and item.difference > 0:
            if amount == item.difference:
                text += "正好覆盖全部差额"
            elif amount > item.difference:
                text += "，超过了差额"
            else:
                text += "，单这一项不足以覆盖差额"
        lead.append(text)
    if "balance" in statements:
        balance = statements.pop("balance")
        if not single or "balance" in requested or item.balance > 0:
            lead.append(balance)

    # 单笔不让业务标签抢在用户所问的差额之前，多笔由调用者在每一行开头标明对象。
    lines = ["，".join(lead)] if lead else []
    if report:
        lines.append(report)
    if item.balance is not None and item.balance > 0 and "balance" in values:
        # 已核余量只说明数量关系。按发布口径列出所有减项，不把余量解读成某种业务状态。
        baseline = statements["baseline"]
        deductions = "、".join(values[part][0] for part, _ in item.deductions)
        owner = f"{subject}的" if subject else ""
        lines.append(f"余量按{owner}{baseline}减去{statements['quantity']}和{deductions}计算")
    elif statements:
        inputs = "，".join(statements.values())
        lines.append(f"{subject}的{inputs}" if subject else inputs)
    elif subject and lines and not covered:
        lines[0] = f"{subject}，{lines[0]}"
    return "".join(line + "。" for line in lines), incompatible
