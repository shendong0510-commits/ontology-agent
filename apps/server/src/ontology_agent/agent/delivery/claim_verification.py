"""生成可复核的结构化结论。展示层只能引用已核验的事实，不能改写其数值和限定条件。"""

from dataclasses import dataclass
from datetime import datetime

from ontology_agent.domain.reading import Claim, Scope, Target


@dataclass(frozen=True)
class Statement:
    """核对业务条件的属性、比较方式与时刻，不把原文片段和内部定位出处带入展示。"""

    subject: str
    metric: str
    as_of: str
    value: int
    unit: str
    receipt: str
    object_type: str | None = None
    condition: tuple[str, str, datetime] | None = None


@dataclass(frozen=True)
class Presentation:
    statement: Statement
    draft_rejected: bool


def present(
    claim: Claim, *, current: Scope, target: Target, draft: Statement | None = None,
) -> Presentation | None:
    """服务端先复核可见性。范围或目标已变返回 None，只有措辞错误时才按原值回退。"""
    if current != claim.scope or target != claim.target:
        return None
    condition = target.condition
    expected = Statement(
        target.ref, target.metric, target.as_of, claim.value, target.unit, claim.receipt,
        target.object_type, (condition.attribute, condition.operator, condition.value) if condition else None,
    )
    rejected = draft is not None and (type(draft.value) is not int or draft != expected)
    return Presentation(expected, rejected)
