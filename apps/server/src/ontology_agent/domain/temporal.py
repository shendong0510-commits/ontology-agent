"""只读定位用的业务钟点提议、受信定义和可在工具与证据间比较的时间条件。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal


@dataclass(frozen=True)
class TimeField:
    """当前视图中允许用于本次钟点等值筛选的属性及其定义出处。"""

    owner: str
    attribute: str
    source: str


@dataclass(frozen=True)
class ClockProposal:
    """语义提议只引用原文位置、片段与属性，不能提供日期、参数值或观察时点。"""

    start: int
    text: str
    attribute: str


@dataclass(frozen=True)
class TimeSpec:
    """服务端指定本轮合法用途和业务时区。未指定时区时按北京时间解释当天钟点。"""

    fields: tuple[TimeField, ...]
    proposal: ClockProposal
    zone: str = "Asia/Shanghai"


@dataclass(frozen=True)
class TimeCondition:
    """类型、属性、操作和值共同决定读取条件。出处保留供复核，不改变业务等值。"""

    owner: str
    attribute: str
    operator: Literal["eq"]
    value: datetime
    start: int = field(compare=False)
    text: str = field(compare=False)
    source: str = field(compare=False)
