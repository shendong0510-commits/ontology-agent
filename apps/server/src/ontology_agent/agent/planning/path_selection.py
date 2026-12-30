"""按证据缺口确定下一步。简单目标无须构造多步计划或调用模型。"""

from typing import Literal

from ontology_agent.domain.event_window import EventStatus
from ontology_agent.domain.reading import CountStatus, QuantityStatus


def next_step(
    *, evidence: CountStatus | QuantityStatus | EventStatus, remaining: int, choices: int,
) -> Literal["deliver", "stop", "read", "select"]:
    """已核实的结果允许在读取额度耗尽后交付。预算的预留、扣减由运行服务负责。"""
    if evidence == "verified":
        return "deliver"
    if evidence not in {"missing", "partial"} or remaining <= 0 or choices == 0:
        return "stop"
    return "read" if choices == 1 else "select"
