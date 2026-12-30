"""只为本次已确认的一步事件核准范围和窗口。等待阶段仅保留条件值，签发与许可不跨访问。"""

from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ontology_agent.adapters.platform.query import _value
from ontology_agent.domain.event_window import EventReviewCutoff, event_instant, valid_review
from ontology_agent.domain.grounding import Mention

from .event_mentions import EventPurpose
from .first_lookup import FirstLookup
from .range_lookup import RangeSpec
from .scoped_identifier import IdentifierBinding, IdentifierGrant, bind_scoped_identifier
from .semantic_roles import SemanticBinding
from .window_rule import WindowBinding, WindowGrant, _bind_window


@dataclass(frozen=True, repr=False, kw_only=True)
class IntentTerms:
    """受信运行端给出的原条件。日历日与按观察时点取当地日互斥，即使最后对应同一天。"""

    as_of: str
    use_observation: bool
    day_source: str
    plant: str
    plant_source: str
    plant_version: str
    day: str | None = None
    today: bool = False
    review_cutoff: EventReviewCutoff | None = None

    def error(self) -> str | None:
        """只核对不依赖目录的条件。缺少业务依据时不得先请求模型或发出题目。"""
        observed = event_instant(self.as_of)
        if not observed or not valid_review(self.review_cutoff, observed):
            return "invalid_time"
        if self.use_observation is not True:
            return "not_authorized"
        if not all(type(s) is str and s.strip() for s in (
            self.day_source, self.plant, self.plant_source, self.plant_version,
        )):
            return "invalid_range"
        if type(self.today) is not bool or self.today != (self.day is None):
            return "invalid_day"
        if not self.today and _value("date", self.day) is None:
            return "invalid_day"
        return None

    def business_date(self, zone: str | None) -> str | None:
        """按原始偏移时刻换算目录当地日，不能由机器日期或补答时间替代。"""
        if self.error():
            return None
        if not self.today:
            return self.day
        if not zone:
            return None
        try:
            return event_instant(self.as_of).astimezone(ZoneInfo(zone)).date().isoformat()
        except (OverflowError, ValueError, ZoneInfoNotFoundError):
            return None


@dataclass(frozen=True, repr=False, kw_only=True)
class EventIntent(IntentTerms):
    """按发布定义推进事件的输入。页限由本次访问核准，不带列名、规则或解析回调。"""

    max_pages: int
    max_rows: int
    page_size: int | None = None

    def error(self) -> str | None:
        """派发前核对本次页限。调用方不能用布尔值代替数字，或把格式错误当成请求预算不足。"""
        if any(type(n) is not int or n < 0 for n in (self.max_pages, self.max_rows)):
            return "invalid_range"
        if self.page_size is not None and (type(self.page_size) is not int or not 1 <= self.page_size <= 200):
            return "invalid_range"
        return super().error()

    def terms(self) -> IntentTerms:
        """跨访问只比较原条件，不固定新访问的额度。"""
        return IntentTerms(
            as_of=self.as_of, use_observation=self.use_observation, day=self.day, today=self.today,
            day_source=self.day_source, plant=self.plant, plant_source=self.plant_source,
            plant_version=self.plant_version, review_cutoff=self.review_cutoff,
        )


@dataclass(frozen=True, repr=False)
class IntentConditions:
    """原题未决时不选字段。重新打开目录后还须按原时区核实当天。"""

    word: Mention
    terms: IntentTerms
    business_date: str

    @property
    def as_of(self) -> str:
        return self.terms.as_of


# 仅在最后一题已合法选定、开始核对发布定义之后，以下明确缺口才会消费答复。
_CONSUMED = {
    "incomplete", "missing", "missing_key", "no_match", "ambiguous", "inactive", "unsupported",
    "invalid_field", "invalid_link", "invalid_mention", "invalid_range", "invalid_day", "invalid_time",
    "limit", "budget",
}


class PublishedEvent:
    """在当前访问内顺序绑定两份依据。对外只交回停因，准备成功仍需在确认后重核。"""

    def __init__(self, session: FirstLookup, purpose: EventPurpose, intent: EventIntent, word: Mention):
        self.session, self.purpose, self.intent, self.word = session, purpose, intent, word
        self.identifier: IdentifierBinding | None = None
        self.window: WindowBinding | None = None
        self.grain: str | None = None
        self.retryable: bool | None = None

    async def prepare(self, binding: SemanticBinding) -> str | None:
        """只在两端和方向唯一时读取定义。不会发起对象请求，也不消费选择。"""
        session, intent = self.session, self.intent
        role = binding.roles
        args = session.view, role.purpose, role.source, intent.as_of
        grant = IdentifierGrant(
            *args, self.word, day=intent.day, today=intent.today, day_source=intent.day_source,
            plant=intent.plant, plant_source=intent.plant_source, plant_version=intent.plant_version,
            review_cutoff=intent.review_cutoff, allowed=self.purpose.allowed,
        )
        self.identifier = await bind_scoped_identifier(session, binding, grant)
        if self.identifier.stop:
            self.retryable = self.identifier.retryable
            return self.identifier.stop
        if self.identifier.current() is None:
            return "stale"
        # 范围核验已逐项比对本次目录和详情，包括关系终点。缺少粒度时不能用类型名代替。
        path, = binding.link.candidates
        grain = session.details[path.target].definition.get("grain")
        if type(grain) is not str or not grain.strip():
            return "incomplete"
        self.grain = grain
        window = WindowGrant(*args, use_observation=intent.use_observation, allowed=self.purpose.allowed)
        self.window = await _bind_window(session, binding, window, self.identifier)
        self.retryable = self.window.retryable
        return self.window.stop or self.check()

    def check(self) -> str | None:
        """两次绑定依赖同一签发。只在首读前取用，得到数据清单后交给已有读后核验。"""
        # 窗口依据的实时检查也核对同次范围，不能拿旧范围与新窗口拼接。
        return None if self.window and self.window.current() else "stale"

    def range_spec(self, session: FirstLookup) -> RangeSpec | None:
        """只交回已经核定的那份范围，不再调用范围绑定入口。"""
        if session is self.session and self.identifier and (basis := self.identifier.current()):
            return basis.spec
        return None

    def consumes(self, stop: str) -> bool:
        """连接或授权失效不能冒充业务缺口，包括同版原件在异步等待中被替换。"""
        if stop not in _CONSUMED:
            return False
        return not self.identifier or self.identifier.stop is not None or self.identifier.current() is not None
