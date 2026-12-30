"""单条关联记录的时间窗判断。目标带核准的规则和定位依据，业务原件只由运行端保存。"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from .link_basis import LinkBasis
from .temporal import TimeCondition

if TYPE_CHECKING:
    from .reading import ReadRequest, Scope


def event_instant(value: str | None) -> datetime | None:
    """与平台 timestamp 的偏移、秒和小数位约束一致。拒绝会被解析器静默截短的时间。"""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:[Zz]|[+-]\d\d:[0-5]\d)", value, re.ASCII,
    ):
        return None
    try:
        return datetime.fromisoformat(value.upper())
    except ValueError:
        return None


@dataclass(frozen=True, repr=False)
class EventPlantScope:
    """受信端独立核准的单厂限定。角色指定首读中哪个等值条件代表所问工厂。"""

    plant: str
    source: str
    version: str
    condition_role: str


def valid_plant_scope(scope: EventPlantScope | None) -> bool:
    """等待补答只保留纯值，不跨连接传递候选或许可回调。"""
    return scope is None or (
        type(scope) is EventPlantScope and all(
            type(value) is str and value.strip()
            for value in (scope.plant, scope.source, scope.version, scope.condition_role)
        )
    )


@dataclass(frozen=True, repr=False)
class EventReviewCutoff:
    """受信运行端核准的事件回看。原始偏移和版本化出处随计划保留，不表示当时的数据库版本。"""

    cutoff: str
    source: str
    version: str


def valid_review(review: EventReviewCutoff | None, observed: datetime | None) -> bool:
    """没有核准声明时沿用实时口径。回看只能用于核准截止与观察时点相同的任务。"""
    return review is None or (
        type(review) is EventReviewCutoff and observed is not None and event_instant(review.cutoff) == observed
        and all(type(text) is str and text.strip() for text in (review.source, review.version))
    )


@dataclass(frozen=True)
class WindowRule:
    """已批准的解释口径。空值需有明确许可才可以解释为截至观察时未见。"""

    source: str
    version: str
    include_start: bool
    include_end: bool
    null_means_unseen: bool


@dataclass(frozen=True)
class EventLink:
    """从已定位对象出发的一步读法。三列均为同一终点类型上的局部属性名。"""

    name: str
    direction: Literal["forward", "reverse"]
    api_name: str
    target_type: str
    start: str
    end: str
    actual: str
    grain: str


@dataclass(frozen=True, repr=False)
class EventTarget:
    """运行端核准的单一起点。sources 依次是定义来源、查找回执和选中行所在页的请求。"""

    task_id: str
    scope: Scope
    ref: str
    object_type: str
    key: str | int
    as_of: str
    sources: tuple[str, str, str]
    lookup_page: int
    lookup_version: str
    link: EventLink
    rule: WindowRule
    condition: TimeCondition | None = None
    link_basis: LinkBasis | None = None
    review_cutoff: EventReviewCutoff | None = None
    plant_scope: EventPlantScope | None = None

    def matches(self, other: object) -> bool:
        """同一个键不能在整数和布尔值之间互换，原有等值条件默认忽略的出处也要核对。"""
        return (
            isinstance(other, EventTarget) and self == other and type(self.key) is type(other.key)
            and type(other.lookup_page) is int
            and valid_review(self.review_cutoff, event_instant(self.as_of))
            and valid_plant_scope(self.plant_scope)
            and (self.plant_scope is None or (
                self.link_basis is not None and self.object_type != self.link.target_type
                and (self.object_type, self.link.target_type, self.link.name, self.link.direction, self.link.api_name)
                == (self.link_basis.start.ref, self.link_basis.target.ref, self.link_basis.link.ref,
                    self.link_basis.direction, self.link_basis.api_name)
            ))
            and all(type(flag) is bool for flag in (
                other.rule.include_start, other.rule.include_end, other.rule.null_means_unseen,
            ))
            and (self.condition is None or self.condition.source == other.condition.source)
        )


@dataclass(frozen=True, repr=False)
class EventRow:
    """保留同一行的起止键、选列原值和实际页出处。缺列不能在归一时填成空值。"""

    origin: str | int
    key: str | int
    object_type: str
    properties: tuple[tuple[str, str | None], ...]
    page: int
    request_id: str
    receipt: str


EventGap = Literal[
    "incomplete", "restricted", "unresolved", "missing_start", "unlinked", "unknown_freshness",
    "stale", "read_failed",
]

type EventStatus = EventGap | Literal[
    "verified", "missing", "invalid", "no_record", "multiple_records", "missing_column", "invalid_window",
    "invalid_time", "unknown_null", "unconfirmed_as_of",
]


@dataclass(frozen=True, repr=False)
class EventObservation:
    """一次关联尝试的归一结果。运行端逐页核权和核水位，首份回执前中止可没有回执。"""

    request: ReadRequest
    scope: Scope
    coverage: Literal["complete"] | EventGap
    receipt: str | None = None
    request_ids: tuple[str, ...] = ()
    data_version: str | None = None
    rows: tuple[EventRow, ...] = ()

    @property
    def option_ref(self) -> str:
        return self.request.option_ref


@dataclass(frozen=True, repr=False)
class EventClaim:
    """只引用完整且唯一的一行。未见状态不推断最终结果，现存记录无法证明过去的系统可见性。"""

    status: Literal["early", "in_window", "late", "unseen_not_past_end", "unseen_past_end"]
    observation: EventObservation
    basis: Literal["current_records"] = "current_records"
