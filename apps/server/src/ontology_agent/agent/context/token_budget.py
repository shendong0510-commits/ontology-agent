"""只按运行端对本次完整请求给出的上界，核对可用输入和预留输出。"""

from dataclasses import replace

from ontology_agent.domain.selection import InputMeasurement, SelectionRecord


def check_budget(record: SelectionRecord, usage: InputMeasurement | None) -> SelectionRecord:
    """核对本次计量并返回新记录。只有完整请求超限且带示例，图才会删掉示例再核一次。"""
    if usage is not None and usage.revision != record.revision:
        # 只记失效及发生在哪次核算，其他版本的计量不得并入当前依据。
        return replace(record, result="stale", measurements=(*record.measurements, None))

    checked = replace(record, measurements=(*record.measurements, usage))
    if usage is None or usage.unit != "tokens":
        return replace(checked, result="budget_unknown")

    # bool 是 int 的子类，不能把开关当作实际额度。零余额是已知超限。
    positive = (usage.input_upper_bound, usage.window, usage.reserved_output)
    if (
        any(type(value) is not int or value <= 0 for value in positive)
        or type(usage.available_input) is not int or usage.available_input < 0
    ):
        return replace(checked, result="budget_unknown")

    if usage.input_upper_bound > min(usage.available_input, usage.window - usage.reserved_output):
        return replace(checked, result="over_budget")
    return replace(checked, result="trimmed" if record.measurements else "ready")
