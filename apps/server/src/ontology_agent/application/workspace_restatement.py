"""原任务只允许完整改写一次。仅保留展示片段、访问条件和剩余预算，改写不能继承旧的语义解释。"""

from collections.abc import Callable
from dataclasses import dataclass, field, fields
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from ontology_agent.adapters.models.protocol import discovery_round_limit
from ontology_agent.agent.delivery import same_record

from .event_delivery import DeliveryAccess
from .event_result import EventQuestion
from .goal_intake import GoalIntake
from .mention_proposals import MentionGrant

if TYPE_CHECKING:
    from .property_workspace import PropertyVisit


@dataclass(frozen=True, repr=False)
class RewrittenQuestion(EventQuestion):
    """仅交给新访问。新任务视图必须绑定这里的修订和完整问题，观察与上下文沿用首问。"""

    revision: str


@dataclass(repr=False)
class WorkspaceGrant(MentionGrant):
    """同源装配按任务签发总额。首问结束后用初始额度减去实际余量，改问不假定首问只耗一次。"""

    total_calls: int = field(init=False)

    def __post_init__(self) -> None:
        self.total_calls = self.calls_left


@dataclass(frozen=True, repr=False)
class RestatePrompt:
    """展示委托只核准这些来自用户原话的片段，不能从候选定义借名称。"""

    fragments: tuple[str, ...]

    def text(self) -> str:
        words = "、".join(f"“{word}”" for word in self.fragments)
        return f"我还不能确定{words}指什么。请写明对象、标识或筛选条件，以及想核实的内容。"


type Restate = Callable[[DeliveryAccess, RestatePrompt], bool]


def _access_gap(visit: PropertyVisit, *, new_access: bool) -> str | None:
    """新访问要再发现工具。列目录、取详情、取数各需一次，只能调用规则时还得先读规则正文。"""
    sdk = visit.session.access
    tools = dict(sdk.catalog)
    if "get_definitions" not in tools:
        return "unavailable"
    minimum = 3 if "query_objects" in tools else 4
    return "budget" if sdk.remaining < minimum + int(new_access) else None


def _terms(visit: PropertyVisit) -> tuple:
    """任务原件和连接必须更换。其余范围、时点与授权种类按值核对，额度另查。"""
    intent, scope = visit.intent, visit.filters
    filters = None if scope is None else tuple(
        getattr(scope, f.name) for f in fields(scope) if f.name not in ("task", "max_pages", "max_rows")
    )
    return (
        visit.review_cutoff, visit.session.allow_trial, visit.grant.kinds,
        (intent.terms(), intent.page_size) if intent else None, filters,
    )


def _limits(visit: PropertyVisit) -> tuple[int, ...]:
    """重新装配可以收紧上限，不能借改写补回提议次数或扩大可读的行页。"""
    grant = visit.grant
    limits = (
        grant.calls_left, grant.task.reads_left, visit.max_pages, grant.max_mentions, grant.max_type_options or 0,
    )
    for policy in (visit.intent, visit.filters):
        if policy is not None:
            limits += (policy.max_pages, policy.max_rows)
    return limits


@dataclass(frozen=True, repr=False)
class Restatement:
    """待答时保留可独立核对的纯值。问题号区分答复，输入修订区分新旧原话。"""

    access: DeliveryAccess
    prompt: RestatePrompt
    original: str
    as_of: str
    release: int
    zone: str
    terms: tuple
    limits: tuple[int, ...]
    remaining: int
    calls_used: int | None = field(default=None, kw_only=True)
    question_id: str = field(default_factory=lambda: token_urlsafe(16))
    goal_id: str = field(default_factory=lambda: token_urlsafe(16))
    revision: str = field(default_factory=lambda: token_urlsafe(16))

    @classmethod
    def issue(
        cls, access: DeliveryAccess, visit: PropertyVisit, question: EventQuestion, goal: GoalIntake,
    ) -> Restatement | str | None:
        """只为已核实的语义缺口出题。不适用时返回 None，无法重开访问时保留具体停因。"""
        session, grant = visit.session, visit.grant
        sdk = session.access
        if (
            goal.reason not in ("unsupported", "no_match", "clarify", "missing_condition")
            or not goal.mentions or goal.question != question.question or visit.confirmed
            or session.check() or not session.directory or session.directory.stop or session.definition_failure
            or sdk.data_snapshot is not None or getattr(session, "query", None) is not None
            or grant.allow_question is not True
        ):
            return None
        # unresolved 有时是一整句或未提议的残余语，不能借此扩大获准展示的片段。
        words = [t.mention for t in goal.mentions if t.role in ("subject", "focus")]
        missing = [t.mention for t in goal.mentions if t.mention in goal.unresolved]
        fragments = tuple(dict.fromkeys(m.text for m in (missing or words)))[:2]
        if not fragments:
            return None
        # 只有确实需要且能够展示的改写才检查重入余量，避免把无效提议说成额度不足。
        if type(grant.calls_left) is not int or grant.calls_left < 1 or not session.view.reads_left:
            return "budget"
        if stop := _access_gap(visit, new_access=True):
            return stop
        return cls(
            access, RestatePrompt(fragments), question.question, question.as_of,
            sdk.release, sdk.time_zone, _terms(visit), _limits(visit), sdk.remaining,
            calls_used=grant.total_calls - grant.calls_left if isinstance(grant, WorkspaceGrant) else None,
        )

    def question(self) -> dict:
        return {"questionId": self.question_id, "prompt": self.prompt.text()}

    def approved(self, restate: Restate) -> bool:
        """每次查看、受理或重新推进都要有当前读权、答复权与片段展示许可。"""
        return restate(self.access, self.prompt) is True

    def accepts(self, answer: dict) -> str | None:
        """HTTP 层已按首问的文字约束解析。登记时再核题型和实质变化，原文保留用于查重。"""
        text = answer.get("text")
        if (
            answer.keys() != {"expectedVersion", "text"} or type(text) is not str
            or not text.strip() or "\x00" in text or text.strip() == self.original.strip()
        ):
            return None
        return text

    def check(self, visit: PropertyVisit, question: RewrittenQuestion) -> str | None:
        """新访问的模型调用前验证修订、许可和余量。发布和时区等目录打开后再核对。"""
        task, sdk = visit.session.view, visit.session.access
        if (
            task.revision != self.revision or question.as_of != self.as_of or visit.confirmed
            or not same_record(_terms(visit), self.terms)
            or visit.filters is not None and visit.filters.task is not task
            or visit.session.directory is not None or visit.session._proposal_started
        ):
            return "restate_changed"
        if self.calls_used is not None:
            # 部署可以临时收紧任务总额。即使新上限更大，也只能使用待答时保存的余量。
            grant = visit.grant
            version = getattr(visit.names, "prompt_version", None)
            maximum = discovery_round_limit(version)
            if (
                not isinstance(grant, WorkspaceGrant) or type(grant.calls_left) is not int
                or type(self.calls_used) is not int or not 1 <= self.calls_used <= maximum
            ):
                return "budget"
            grant.calls_left = min(grant.calls_left, self.limits[0], max(0, grant.total_calls - self.calls_used))
        if (
            sdk.requests + sdk.remaining > self.remaining
            or any(type(n) is not int or not 0 <= n <= old for n, old in zip(_limits(visit), self.limits, strict=True))
            or not visit.grant.calls_left
        ):
            return "budget"
        return _access_gap(visit, new_access=False)
