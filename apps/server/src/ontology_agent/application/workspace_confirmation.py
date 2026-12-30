"""单进程内的一次口径确认。待答只留值，展示要重新授权，取数要重新核实定义和范围。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from .clarification import _distinct, chosen_id
from .event_delivery import DeliveryAccess
from .published_event import EventIntent, PublishedEvent
from .range_lookup import range_conditions

if TYPE_CHECKING:
    from ontology_agent.domain.selection import DefinitionRef
    from .local_names import OutputRef
    from .name_proposal import NameBasis
    from .object_plan import ValueAccess
    from .path_plan import PathAccess
    from .workspace_goals import MeaningCandidate


@dataclass(frozen=True, repr=False)
class MeaningPrompt:
    """展示方须核准所有显示文字。名称候选还要允许展示用户原问，不能用生成的追问替代。"""

    subject: str
    reference: str
    focus: str
    target: str
    rule: str
    day: str
    plant: str
    original: str | None = None
    # 判断起点确认另核准整组竞争定义及具体布尔项。原问供展示委托检查，不重复写进题干。
    display: tuple[DefinitionRef, ...] = ()
    output: OutputRef | None = None

    def text(self) -> str:
        if self.output is not None:
            return (
                f"“{self.reference}”是 {self.day} 厂区 {self.plant} 的{self.subject}短号吗？"
                f"确认后，我会查关联的{self.target}，核实“{self.output.label}”。"
            )
        if self.original is not None:
            return (
                f"关于你问的“{self.original}”，我可以查 {self.day} 厂区 {self.plant} 的"
                f"{self.subject} {self.reference} 及关联的{self.target}。"
                f"是否只核实“{self.rule}”？"
            )
        return (
            f"你提到“{self.focus}”，要按“{self.rule}”核实吗？"
            f"我会查 {self.day} 厂区 {self.plant} 的{self.subject} {self.reference} 及关联的{self.target}。"
        )


@dataclass(frozen=True, repr=False)
class MeasurePrompt:
    """合并说明有歧义的列、匹配方式和可选关系。页面只收题干与核准的选项。"""

    question: str
    display: tuple[DefinitionRef, ...]
    permission: tuple[DefinitionRef, ValueAccess] | None = None
    paths: tuple[tuple[DefinitionRef, PathAccess], ...] = ()
    # 规则筛选在等待期间仍需核准判断权限，多个关联选项的文字和定义由同一展示委托核准。
    requires_verdict: bool = False
    labels: tuple[str, ...] = ()

    def text(self) -> str:
        return self.question


type Confirm = Callable[[DeliveryAccess, MeaningPrompt | MeasurePrompt], bool]


@dataclass(frozen=True, repr=False)
class ReadRemainder:
    """交互式补答只保留剩余资源和已用次数。集合、临时号及查询底稿都不能跨访问恢复。"""

    requests_used: int
    calls: int
    calls_used: int
    reads_used: int
    pages: int
    rows: int
    history: int


class ReadBudgetExhausted(Exception):
    """新授权收紧到不足以重开访问时，连发现工具的请求也不派发。"""


@dataclass(frozen=True, repr=False)
class RelatedSelection:
    """按原题锁定选项，不把临时号或显示标签当成新的用户问题。"""

    question_id: str
    choice_id: str
    label: str

    def matches(self, receipt: tuple[str, str, dict]) -> bool:
        """原题在任务结束后会收起，仍可用登记的原答复核对问题回显。"""
        question, _, answer = receipt
        return (
            self.question_id == question and type(answer.get("expectedVersion")) is int and answer["expectedVersion"] == 1
            and chosen_id(answer, ((self.choice_id, self.label),)) == self.choice_id
        )


def _identifier() -> str:
    return token_urlsafe(16)


def _basis(prepared: PublishedEvent) -> tuple | None:
    """只比较与问题有关的值。新委托的请求号会变化，适用的比较边界和必要依赖不能变。"""
    origin, window = prepared.identifier.current(), prepared.window.current()
    if not origin or not window or origin.binding is not window.binding:
        return None
    session = prepared.session
    scope = range_conditions(session, origin.spec)
    if scope is None:
        return None
    dependencies = frozenset(
        (tuple(ref), frozenset(map(tuple, item.requires))) for ref, item in session.details.items()
    )
    return (
        dependencies, scope, prepared.grain,
        window.rule, window.start, window.end, window.actual, window.output,
    )


@dataclass(frozen=True, repr=False)
class MeaningQuestion:
    """一次选择绑定原任务、原词出处、核准口径与余量。临时编号不受新目录的顺序影响。"""

    access: DeliveryAccess
    prompt: MeaningPrompt | MeasurePrompt
    candidate: MeaningCandidate | NameBasis | ReadRemainder
    basis: tuple
    intent: EventIntent
    remaining: int
    reads_left: int
    goal_id: str = field(default_factory=_identifier)
    question_id: str = field(default_factory=_identifier)
    accept_id: str = field(default_factory=_identifier)
    decline_id: str = field(default_factory=_identifier)

    @classmethod
    def issue(
        cls, access: DeliveryAccess, candidate: MeaningCandidate, prepared: PublishedEvent,
    ) -> MeaningQuestion | None:
        """两份签发均有效才可提出建议。原话、正式名称和范围各有自己的出处。"""
        session, intent = prepared.session, prepared.intent
        day = intent.business_date(session.access.time_zone)
        basis = _basis(prepared)
        if not basis or not day:
            return None
        prompt = MeaningPrompt(
            candidate.subject, candidate.reference, candidate.focus, candidate.target, candidate.rule, day, intent.plant,
            candidate.question if candidate.names is not None else None,
        )
        return cls(
            access, prompt, candidate, basis, intent, session.access.remaining, session.view.reads_left,
        )

    def approved(self, confirm: Confirm) -> bool:
        """无记忆的逐次核权。任何一次授权都不能代替下一次查看或执行许可。"""
        if isinstance(self.prompt, MeasurePrompt) and self.prompt.labels:
            if len(self.prompt.labels) < 2 or not _distinct(self.prompt.text(), [*self.prompt.labels, "不采用"]):
                return False
        return confirm(self.access, self.prompt) is True

    def matches(self, prepared: PublishedEvent) -> bool:
        """重核成功才能进入读图，不能把同一规则名视作同一条发布依据。"""
        return prepared.intent.terms() == self.intent.terms() and _basis(prepared) == self.basis

    @property
    def choices(self) -> tuple[tuple[str, str], ...]:
        if isinstance(self.prompt, MeasurePrompt) and self.prompt.labels:
            # 编号只在这道题内有意义。核准后的顺序和每个标签随整组签发依据一起重核。
            options = tuple((f"{self.accept_id}_{i}", label) for i, label in enumerate(self.prompt.labels))
            return (*options, (self.decline_id, "不采用"))
        return ((self.accept_id, "按此核实"), (self.decline_id, "不采用"))

    def question(self) -> dict:
        """只返回原工作台题目结构，不向浏览器交出内部版本、定义标识或重核材料。"""
        return {
            "questionId": self.question_id, "prompt": self.prompt.text(),
            "choices": [{"choiceId": key, "label": label} for key, label in self.choices],
        }

    def accepts(self, answer: dict) -> bool | RelatedSelection | None:
        """在登记锁内再次选中原题。无效输入不视为拒绝，也不能推进任务。"""
        choices = self.choices
        selected = chosen_id(answer, choices)
        if selected is None or selected == self.decline_id:
            return None if selected is None else False
        if selected == self.accept_id:
            return True
        return RelatedSelection(self.question_id, selected, dict(choices)[selected])
