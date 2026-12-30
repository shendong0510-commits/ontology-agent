"""只读骨架使用的内存契约。服务端提供已授权的视图，模型只看本轮允许的字段。"""

from dataclasses import dataclass, field
from typing import Literal

from .entities import EntityLookup
from .event_window import EventObservation, EventTarget
from .quantities import QuantityObservation, QuantityOutput, QuantityTarget
from .selection import LocalDefinition, SelectionMaterials
from .temporal import TimeCondition, TimeSpec


@dataclass(frozen=True)
class Scope:
    """服务端绑定的访问范围、定义发布和数据清单。三者不能相互替代。"""

    access: str
    release: str
    snapshot: str


@dataclass(frozen=True)
class Target:
    """读法、回执与交付共同核对的目标。定位出处用于复核，不改变读取含义。"""

    ref: str
    metric: str
    as_of: str
    unit: str
    empty_means_zero: bool = False
    object_type: str | None = None
    condition: TimeCondition | None = None
    sources: tuple[str, ...] = field(default=(), compare=False)


type ReadTarget = Target | EventTarget | QuantityTarget


@dataclass(frozen=True)
class GroundingInput:
    """服务端提供的候选范围和单项口径。time 只在本轮确无业务钟点条件时省略。"""

    lookup: EntityLookup
    metric: str
    as_of: str
    unit: str
    time: TimeSpec | None = None
    empty_means_zero: bool = False


@dataclass(frozen=True)
class GroundingStop:
    """必要定位条件未确定时显式阻止读图采用旧目标。内部流只传固定分类。"""

    reason: Literal["ambiguous", "unverified", "stale"]


@dataclass(frozen=True)
class ReviewedRef:
    """仅在请求明确承接上文时提供。当前身份复核后，仍须对齐所指类型。"""

    ref: str
    scope: Scope
    access: Literal["allowed", "denied", "unavailable"]
    status: Literal["unchanged", "changed", "unknown"] | None
    object_type: str | None = None


@dataclass(frozen=True)
class ReadOption:
    """ref 在任务内指向一份绑定请求。接入端核实输入来源、类型和必填项后才标记 inputs_verified。"""

    ref: str
    operation: str
    description: str
    target: ReadTarget
    scope: Scope | None = None
    signature: str = ""
    inputs_verified: bool = False
    output: Literal["rows", "aggregate"] | None = None
    grain: str = ""
    # 能独立取齐只说明这条读法适合当前任务，实际覆盖仍须核对回执。
    can_cover: bool = False
    # 明细读法还要独立声明原始行与列，不能从待证口径反推可用性。
    quantity: QuantityOutput | None = None


@dataclass(frozen=True)
class Observation:
    """上游核对权限、翻页和水位后给出覆盖分类。每次派发的结果都要标明实际业务键粒度。"""

    target: Target
    scope: Scope
    receipt: str
    coverage: Literal["complete", "partial", "unknown"]
    rows: tuple[tuple[str, int], ...]
    grain: str | None = None
    # 本组派发的结果必须指回对应读法。旧版独立完整缓存可以没有读法引用。
    option_ref: str | None = None


type CountStatus = Literal[
    "missing", "partial", "verified", "stale", "invalid", "conflict", "unknown_coverage", "missing_zero_rule",
]
type QuantityStatus = CountStatus | Literal["precision_exceeded"]


@dataclass(frozen=True)
class Claim:
    target: Target
    scope: Scope
    value: int
    receipt: str


@dataclass(frozen=True)
class View:
    """一次调用的授权输入。授权、目录与签名、请求绑定、口径、余额或进度改变时均须换版本。"""

    revision: str
    scope: Scope
    question: str
    candidates: tuple[ReadTarget, ...]
    options: tuple[ReadOption, ...]
    reads_left: int
    explicit_ref: str | None = None
    follow_up: ReviewedRef | None = None
    observation: Observation | EventObservation | QuantityObservation | None = None
    attempted: frozenset[str] = frozenset()
    # 旧内存样例直接提供 candidates。存在定位输入时，失败也不能采用预绑定目标。
    grounding: GroundingInput | GroundingStop | None = None
    # 同一目标的前序观察不含最新的 observation。更正时由服务端隔离旧组并重建尝试账。
    previous: tuple[Observation | QuantityObservation, ...] = ()
    # 当前连接实际开放的操作与签名，由运行方提供，不能从候选反推。
    catalog: tuple[tuple[str, str], ...] = ()
    required_grain: str | None = None
    # 仅多选使用。材料或出域许可变化时，服务端须更新视图版本。
    selection: SelectionMaterials | None = None
    # 关联事件与明细合计须核对起点、读取和当前任务属于同一组。
    task_id: str | None = None
    # 独立保留唯一一次事件派发。重入时不能仅凭观察自报的请求确认版本和绑定。
    event_request: ReadRequest | None = None
    # 明细可按缺口独立补查。每次实际派发先记账，重入时与各份观察按顺序核对。
    quantity_requests: tuple[ReadRequest, ...] = ()


@dataclass(frozen=True)
class ReadRequest:
    """派发时由运行端按版本和稳定引用核回预绑定请求，平台实参留在服务端。"""

    revision: str
    option_ref: str
    target: ReadTarget
    operation: str
    signature: str
    grain: str


@dataclass(frozen=True)
class ModelInput:
    """面向模型的最小投影。只提供安全的本轮别名和语义，移除身份、凭据和真实请求。"""

    prompt_version: str
    instruction: str
    question: str
    metric: str
    as_of: str
    unit: str
    object_type: str
    # 业务属性、运算符和带时区的时刻。原文位置与定义出处留在定位记录中。
    condition: tuple[str, str, str] | None
    required_grain: str
    choices: tuple[tuple[str, str], ...]
    empty_means_zero: bool
    definitions: tuple[LocalDefinition, ...]
    examples: tuple[str, ...]
