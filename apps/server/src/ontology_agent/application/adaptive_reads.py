"""受控原话入口。用原只读图核对按键或按条件读取的属性，核准后才提供事实和逐页来源。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from secrets import token_urlsafe
from typing import Protocol

from ontology_agent.adapters.platform import query_objects
from ontology_agent.agent.graph import build_read_graph
from ontology_agent.domain.event_window import EventReviewCutoff, valid_review
from ontology_agent.domain.property_reads import PropertyInput, PropertyOption, PropertyRequest, PropertyView
from ontology_agent.domain.selection import DefinitionRef, InputMeasurement, SelectionRecord

from .first_lookup import FirstLookup
from .filtered_goal import FilteredGoal
from .filtered_property import verify_filtered_property
from .goal_intake import GoalChoice, GoalIntake, PropertyGoal, intake_goals
from .grounding import DefinitionSession, InitialTask
from .linked_property import origin_key, verify_linked_property
from .mention_proposals import MentionGrant, MentionInput
from .property_evidence import PropertyEvidence, verify_property
from .value_mentions import ValueMention


@dataclass(repr=False)
class SelectionGrant:
    """原词许可不含选路。受信端另行批准本次定义摘要和已核进展，随时可撤回。"""

    task: InitialTask
    allow_definitions: bool
    allow_progress: bool


class PropertySelector(Protocol):
    """仅装配受控选择器。运行端本地计量最终输入，模型得到本轮提议材料。"""

    def measure_input(self, revision: str, request: PropertyInput) -> InputMeasurement | None: ...

    async def achoose(self, revision: str, request: PropertyInput) -> str | None: ...


@dataclass(frozen=True, repr=False)
class PropertyProgress:
    """按真实登记顺序区分核对中、已核实和受阻。标签只使用原话片段。"""

    ref: str
    label: str
    status: str
    reason: str


@dataclass(frozen=True, repr=False)
class Finding(PropertyProgress):
    """原值可能明确为空。受限命中只证明可见行，回看水位也不证明当时已经可见。"""

    value: str | int | bool | None
    limited_scope: bool
    reviewed: bool
    unit: str | None = None


@dataclass(frozen=True)
class PropertyResult:
    """同次访问内的交付入口。业务结果、进度和来源每次查看都须独立重核。"""

    status: str
    reason: str
    _intake: GoalIntake | None = field(default=None, repr=False)
    _findings: tuple[Finding, ...] = field(default=(), repr=False)
    _progress: tuple[PropertyProgress, ...] = field(default=(), repr=False)
    _evidence: tuple[tuple[str, PropertyEvidence], ...] = field(default=(), repr=False)
    _issued: Callable[[PropertyResult], bool] | None = field(default=None, repr=False)

    def current(self) -> tuple[Finding, ...] | None:
        """按原问顺序交付各独立结论。未核定目标或旧授权不再提供标签。"""
        if self._issued and self._issued(self) and self._intake.current():
            return self._findings
        return None

    def evidence(self, ref: str) -> PropertyEvidence | None:
        """仅凭本次结论引用回看已登记的来源，不触发重查。"""
        if self.current() is None:
            return None
        return next((item for key, item in self._evidence if key == ref), None)

    def progress(self) -> tuple[PropertyProgress, ...] | None:
        """按实际顺序回放当前获准的业务进度。"""
        return self._progress if self.current() is not None else None

    def clarification(self) -> GoalChoice | None:
        """只提供仍需用户区分的原词候选，不签发补答命令。"""
        return self._intake.clarification() if self._intake else None


def _option(ref: str, goal: PropertyGoal | FilteredGoal) -> PropertyOption:
    """从本体取必要语义。目录自由说明、平台标识、真实键参数和出处均不放入模型指令。"""
    owner, key, column = goal.owner.detail, goal.owner.primary_key, goal.attribute
    checked = tuple((DefinitionRef(*item.ref), item.request_id) for item in (owner, key, *goal.columns))
    if isinstance(goal, FilteredGoal):
        conditions = "、".join(f"{c.label.text}为{c.word.mention.text}" for c in goal.conditions)
        target = ""
        if step := goal.link:
            # 进度与缺口只回指原文，受权查看后再展示本体中的正式名称。
            target = f"所指{goal.related.text}"
            checked += tuple((DefinitionRef(*d.ref), d.request_id) for d in (
                step.link, step.target.detail, step.target.primary_key, *goal.target_columns,
            ))
        label = f"{goal.subject.mention.text}（{conditions}）{target}的{goal.focus.mention.text}"
        return PropertyOption(ref, label, "核实全部条件只命中一笔，再读取所问属性", checked)
    label = f"{goal.subject.mention.text}（{goal.key_source.text} {goal.reference.mention.text}）的{goal.focus.mention.text}"
    definition = (
        f"{owner.definition.get('name') or goal.subject.mention.text}，"
        f"按{key.definition.get('name') or goal.key_source.text}（{key.definition['baseType']}）"
        f"核对{column.definition.get('name') or goal.focus.mention.text}（{column.definition['baseType']}）的原值"
    )
    return PropertyOption(ref, label, definition, checked)


class _PropertyRun:
    """独占本次图的尝试、回执与余额。每次派发前按原目标重新核权，等待后再核准事实。"""

    def __init__(
        self, session: DefinitionSession, intake: GoalIntake, goals: tuple[PropertyGoal | FilteredGoal, ...],
        grant: MentionGrant, selection: SelectionGrant | None, selector: PropertySelector | None, max_pages: int,
        on_progress: Callable[[PropertyProgress], None] | None, review_cutoff: EventReviewCutoff | None,
    ):
        self.session, self.intake, self.grant = session, intake, grant
        self.task = grant.task
        self.access = session.access
        self.selection, self.selector = selection, selector
        self.pages_left = max_pages
        self.on_progress = on_progress
        self.review_cutoff = review_cutoff
        self.history: list[PropertyProgress] = []
        self.contexts: list[SelectionRecord] = []
        self.attempted: set[str] = set()
        self.evidence: dict[str, PropertyEvidence] = {}
        self.stop: str | None = None
        self.snapshot = None
        # 同一主键和属性在原问中重复出现只取一次。整数的不同字形在 L10 已按主键声明核准。
        unique = {}
        for goal in goals:
            if isinstance(goal, FilteredGoal):
                # 条件读取只签发一个目标。其键必须在整组核实后才知道。
                self.pages_left = min(self.pages_left, goal.scope.max_pages)
                unique[goal.attribute.ref] = goal
            else:
                unique.setdefault((goal.owner.name, goal.key, goal.attribute.ref), goal)
        self.goals = {token_urlsafe(12): goal for goal in unique.values()}
        self.options = {ref: _option(ref, goal) for ref, goal in self.goals.items()}
        # 目标引用保持不变，动作各有独立引用。只有已经证明的唯一命中才可生成后续动作。
        self.actions = {ref: ref for ref in self.goals}
        self.located: dict[str, tuple[PropertyEvidence, int]] = {}
        for ref, goal in self.goals.items():
            grain = goal.owner.detail.definition.get("grain")
            if type(grain) is not str or not grain.strip():
                self.evidence[ref] = PropertyEvidence("missing_grain")
            elif not goal.columns:
                # 只关闭本项，余下合法目标仍能独立派发。
                self.evidence[ref] = PropertyEvidence("missing_unit")

    def _allowed(self) -> bool:
        """原词和已核进展的授权范围不同。没有获准选路时，单项仍可就地取证。"""
        grant = self.selection
        return (
            type(grant) is SelectionGrant and grant.task is self.task
            and grant.allow_definitions is True and grant.allow_progress is True
        )

    def _findings(self, stop: str) -> tuple[Finding, ...]:
        """无合格回执的项只说明缺口。已成立项不随其他独立项的缺页或预算不足被改写。"""
        items = []
        for ref, option in self.options.items():
            item = self.evidence.get(ref, PropertyEvidence(stop))
            status = "verified" if item.reason in ("verified", "null") else "gap"
            items.append(Finding(
                ref, option.description, status, item.reason, item.value,
                any(source.row_scope != "all" for source in item.sources),
                any(source.review_cutoff is not None for source in item.sources),
                item.unit,
            ))
        return tuple(items)

    def current(self) -> PropertyView:
        """重建图视图。先核旧依据，再从实际发现的工具、未消费目标及累计余额形成候选。"""
        access = self.access
        signature = dict(access.catalog).get("query_objects")
        reads = self.task.reads_left - len(self.attempted)
        requests = min(access.remaining, self.pages_left)
        revision = f"{self.task.revision}/{len(self.attempted)}"
        pending = tuple(
            replace(self.options[ref], ref=action) for action, ref in self.actions.items()
            if ref not in self.evidence and action not in self.attempted
        )
        stop = self.stop
        if (
            not self.intake.current() or access.data_snapshot != self.snapshot
            or isinstance(self.session, FirstLookup) and self.session.query is not None
        ):
            stop = "stale"
        elif pending and not stop:
            if not signature:
                stop = "unavailable"
            elif reads <= 0 or requests <= 0:
                stop = "budget"
            elif len(pending) > 1:
                if self.selector is None:
                    stop = "no_selector"
                elif not self._allowed():
                    stop = "not_authorized"
        findings = self._findings("pending")
        return PropertyView(
            revision, self.task.question, self.intake.observed_at.isoformat(), self.snapshot, signature,
            reads, requests, frozenset(self.attempted), () if stop else pending,
            tuple(f.label for f in findings if f.status == "verified"),
            tuple(f.label for f in findings if f.status == "gap"), stop,
        )

    def measure_input(self, revision: str, request: PropertyInput) -> InputMeasurement | None:
        """只有获准的本地计量器能接触选路材料。计量失败不扣模型次数。"""
        if not self._allowed() or self.selector is None or not self.intake.current():
            self.stop = "not_authorized"
            return None
        if type(self.grant.calls_left) is not int or self.grant.calls_left < 1:
            self.stop = "model_budget"
            return None
        try:
            measurement = self.selector.measure_input(revision, request)
            return measurement if type(measurement) is InputMeasurement else None
        except Exception:
            return None

    def record_context(self, record: SelectionRecord) -> bool:
        """只登记服务端核查记录，测量失败也能区分预算和授权停因。"""
        if not self._allowed() or not self.intake.current() or self.current().revision != record.revision:
            return False
        self.contexts.append(record)
        if record.result != "ready":
            self.stop = self.stop or record.result
        return True

    async def achoose(self, revision: str, request: PropertyInput) -> str | None:
        """原词与选择共用模型次数。等待后复核许可，图还会核对完整候选及输入依据。"""
        left = self.grant.calls_left
        if not self._allowed() or not self.intake.current():
            self.stop = "not_authorized"
        elif type(left) is not int or left <= 0:
            self.stop = "model_budget"
        else:
            self.grant.calls_left -= 1
            try:
                proposal = await self.selector.achoose(revision, request)
            except Exception:
                self.stop = "model_error"
                return None
            if not self._allowed():
                self.stop = "not_authorized"
            elif type(self.grant.calls_left) is not int or self.grant.calls_left != left - 1:
                self.stop = "model_budget"
            else:
                return proposal
        return None

    def _record(self, ref: str, status: str, reason: str) -> None:
        """每条进度只引用获准原词及固定状态。订阅端不能据此直接取得原值。"""
        entry = PropertyProgress(ref, self.options[ref].description, status, reason)
        self.history.append(entry)
        if self.on_progress and self.intake.current():
            self.on_progress(entry)

    async def adispatch(self, request: PropertyRequest) -> bool:
        """每次只派发一个已具备依据的动作。先记尝试再等待，失败和取消都不通过换别名重试。"""
        action = request.option_ref
        if self.current().resolve(action) != request:
            return False
        ref = self.actions[action]
        self._record(ref, "checking", "pending")
        view = self.current()
        if view.resolve(action) != request:
            return False
        self.attempted.add(action)
        goal = self.goals[ref]
        prior = self.located.get(ref)
        before = self.access.requests
        if isinstance(goal, FilteredGoal):
            # 后续请求保留最初的起点筛选和数据清单。投影切到终点，键不能来自提议。
            result = await query_objects(
                self.access, goal.owner, where=goal.where, max_pages=view.requests_left, page_size=goal.scope.page_size,
                max_rows=prior[1] if prior else goal.scope.max_rows, select=goal.target_columns if prior else goal.columns,
                keys=(origin_key(prior[0]),) if prior else None, around=goal.link if prior else None,
            )
        else:
            result = await query_objects(
                self.access, goal.owner, keys=(goal.key,), select=goal.columns,
                max_pages=view.requests_left, max_rows=2,
            )
        self.pages_left -= self.access.requests - before
        if not self.intake.current():
            self.stop = result.stop or "stale"
            return False
        # 清单跨读取共用。不同类型可能落在不同表，数据版本只在各自页组内比较。
        self.snapshot = self.access.data_snapshot
        criteria = dict(
            observed_at=self.intake.observed_at, release=self.access.release, snapshot=self.snapshot,
            review_cutoff=self.review_cutoff,
        )
        if prior:
            item = verify_linked_property(goal, prior[0], result, **criteria)
        elif isinstance(goal, FilteredGoal):
            item = verify_filtered_property(goal, result, details=tuple(self.session.details.values()), **criteria)
            if item.reason == "located":
                remaining = goal.scope.max_rows - sum(len(page.items) for page in result.pages)
                if remaining > 0:
                    self.located[ref] = item, remaining
                    self.actions[token_urlsafe(12)] = ref
                    self._record(ref, "located", "unique")
                    return True
                item = PropertyEvidence("budget")
        else:
            item = verify_property(goal, result, **criteria)
        self.evidence[ref] = item
        status = "verified" if item.reason in ("verified", "null") else "gap"
        self._record(ref, status, item.reason)
        return True

    def finish(self, status: str) -> PropertyResult:
        """最终查看仍核权。中途停止的目标各自保留停因，不用缺失项冒充已核事实。"""
        view = self.current()
        if view.stop == "stale" or status == "stale" and not self.stop:
            return PropertyResult("stale", self.stop or "stale")
        stop = view.stop or ("verified" if not view.gaps else "no_choice")
        findings = self._findings(stop)
        for finding in findings:
            if finding.ref not in self.evidence or finding.ref not in self.attempted:
                self._record(finding.ref, finding.status, finding.reason)
        gap = next((item.reason for item in findings if item.status == "gap"), None)
        # 运行端只接收核验时签发的整份结果，替换结论或来源的副本不能沿用原授权。
        issued = PropertyResult(
            "limited" if gap else "answered", gap or "verified", self.intake,
            findings, tuple(self.history), tuple(self.evidence.items()), lambda result: result is issued,
        )
        return issued


async def run_properties(
    session: DefinitionSession, grant: MentionGrant, model: Callable[[MentionInput], Awaitable[object]], *,
    observed_at: datetime, confirmed: tuple[ValueMention, ...] = (),
    selector: PropertySelector | None = None, selection: SelectionGrant | None = None, max_pages: int = 8,
    review_cutoff: EventReviewCutoff | None = None,
    on_progress: Callable[[PropertyProgress], None] | None = None,
) -> PropertyResult:
    """一次原词提议后只在已有单图中执行。仅受信运行端可随原观察时点提供版本化回看依据。"""
    if failure := _preflight(session, grant, observed_at, max_pages, review_cutoff):
        return failure
    intake = await intake_goals(session, grant, model, observed_at=observed_at, confirmed=confirmed)
    return await _run_intake(session, grant, intake, selector, selection, max_pages, review_cutoff, on_progress)


def _preflight(
    session: DefinitionSession, grant: MentionGrant, observed_at: datetime, max_pages: int,
    review_cutoff: EventReviewCutoff | None, *, verdicts: bool = False,
) -> PropertyResult | None:
    """先确认存在数据能力。原话有多种解释时，不能按仅有的工具替用户排除其他读法。"""
    if session.check() or session.view is not grant.task or not isinstance(session.view, InitialTask):
        return PropertyResult("stale", "stale")
    if session.access.data_snapshot is not None or isinstance(session, FirstLookup) and session.query is not None:
        return PropertyResult("stale", "stale")
    if not valid_review(review_cutoff, observed_at):
        return PropertyResult("limited", "invalid_review")
    tools = dict(session.access.catalog)
    if "query_objects" not in tools and not (verdicts and {"get_rule", "call_function"} <= tools.keys()):
        return PropertyResult("limited", "unavailable")
    if type(max_pages) is not int or max_pages <= 0 or not grant.task.reads_left or not session.access.remaining:
        return PropertyResult("limited", "budget")
    return None


async def _run_intake(
    session: DefinitionSession, grant: MentionGrant, intake: GoalIntake, selector: PropertySelector | None,
    selection: SelectionGrant | None, max_pages: int, review_cutoff: EventReviewCutoff | None,
    on_progress: Callable[[PropertyProgress], None] | None = None,
) -> PropertyResult:
    """只供同次提议的内部交接，直接重核已签发目标，不再消费一次模型许可。"""
    goals = intake.current()
    if not goals:
        reason = "stale" if intake.reason == "bound" else intake.reason
        return PropertyResult(reason if reason in ("clarify", "stale") else "limited", reason, intake)
    run = _PropertyRun(session, intake, goals, grant, selection, selector, max_pages, on_progress, review_cutoff)
    graph = build_read_graph(run, run, asynchronous=True)
    # 按目标所需的证据组限定回流次数。关联组必须等原值定位完成后才有实际动作。
    groups = len(run.goals) + sum(isinstance(g, FilteredGoal) and g.link is not None for g in goals)
    result = await graph.ainvoke({}, {"recursion_limit": 2 * groups + 3})
    return run.finish(result["status"])
