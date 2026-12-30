"""核对整件计数的范围、行值和覆盖。供规划区分可补查的缺口和必须停止的冲突。"""

from ontology_agent.domain.reading import Claim, CountStatus, Observation, Scope, Target


def _present(value: str | None) -> bool:
    """空白标识无法定位原始依据。"""
    return isinstance(value, str) and bool(value.strip())


def assess_count(
    scope: Scope, target: Target, source: Observation | None, *, attempted: bool = False,
    previous: tuple[Observation, ...] = (), required_grain: str | None = None,
) -> tuple[Claim | None, CountStatus]:
    """只用完整回执求和。所有前序观察均可推翻合计，但不能补进合计。"""
    # 即使最新结果丢失，也要先识别权限、定义发布或清单已失效的旧组。
    if any(item.scope != scope for item in previous) or (source is not None and source.scope != scope):
        return None, "stale"
    if source is None or source.target != target:
        return None, "invalid" if attempted or previous else "missing"
    if any(item.target != target or item.coverage != "partial" for item in previous):
        return None, "invalid"
    observations = (*previous, source)
    # 首份完整回包也可能按批给出。仅兼容没有尝试、未指定粒度的独立完整缓存。
    if attempted or previous or source.coverage == "partial" or required_grain is not None:
        if not _present(required_grain) or any(item.grain != required_grain for item in observations):
            return None, "invalid"

    receipts = {item.receipt for item in observations}
    if len(receipts) != len(observations) or not all(_present(ref) for ref in receipts):
        return None, "invalid"

    # 同一份和跨份的行值按相同规则核对。部分结果之间只比较共有行。
    known: dict[str, int] = {}
    for item in observations:
        for key, quantity in item.rows:
            if not _present(key) or type(quantity) is not int or quantity < 0:
                return None, "invalid"
            if key in known and known[key] != quantity:
                return None, "conflict"
            known[key] = quantity

    if source.coverage == "partial":
        return None, "partial"
    if source.coverage != "complete":
        return None, "unknown_coverage"
    # 完整回执须覆盖所有已见行。同键同值已核对，可以按键去重。
    rows = dict(source.rows)
    if known.keys() != rows.keys():
        return None, "conflict"
    if not rows and not target.empty_means_zero:
        return None, "missing_zero_rule"
    return Claim(target, scope, sum(rows.values()), source.receipt), "verified"


def verify_count(scope: Scope, target: Target, source: Observation | None) -> Claim | None:
    """独立核验一份观察。None 只表示无法核准，不能据此决定补查。"""
    claim, _ = assess_count(scope, target, source)
    return claim
