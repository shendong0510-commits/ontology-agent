"""单进程首问宿主。按原话核实属性、判断、合计或关系变化，外部等待期间不占用登记锁。"""

import json
from asyncio import CancelledError, to_thread
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from secrets import token_urlsafe
from sys import float_info
from threading import Lock
from time import monotonic

from ontology_agent.adapters.models.protocol import CONNECTED_VERSIONS
from ontology_agent.adapters.platform.discovery import read_time_left
from ontology_agent.domain.event_window import EventReviewCutoff, event_instant

from .adaptive_reads import PropertySelector, SelectionGrant, _preflight, _run_intake
from .bound_verdict import Background
from .discovery_goals import DiscoveryGoals
from .event_delivery import DeliveryAccess, DeliveryOwner
from .event_result import EventQuestion, registered_result
from .event_run import EventRun
from .filtered_goal import FilteredGoal
from .filtered_property import FilterScope
from .first_lookup import FirstLookup
from .goal_intake import GoalIntake, intake_goals
from .grounding import DefinitionSession, InitialTask
from .historical_review import HistoricalReview
from .interactive_workspace import InteractiveReads, investigate
from .measure_goals import MeasureGoals, MeasureWords
from .group_review import GroupReport
from .measure_run import grouped_read
from .object_plan import ValuePolicy
from .mention_proposals import MentionGrant, MentionInput
from .name_proposal import NameLoader, proposed_words
from .path_goals import PathGoals
from .path_plan import PathPolicy
from .property_delivery import PropertyReport, PropertyReview
from .published_event import EventIntent, PublishedEvent
from .read_guide import guide_kind
from .run_creation import FirstQuestion, RunCreation, RunPrincipal, StoredRun, question_stage
from .session_parent import capture_parent
from .session_read import SessionRead
from .start_dispatch import StartAdmission, StartClaim
from .value_mentions import ValueMention
from .verdict import run_verdict
from .verdict_goal import BoundVerdict
from .verdict_review import VerdictReport, VerdictVisit
from .waiting_event import WaitingTask
from .workspace_confirmation import (
    Confirm, MeaningPrompt, MeaningQuestion, MeasurePrompt, ReadBudgetExhausted, ReadRemainder, RelatedSelection,
)
from .workspace_goals import (
    KeyedVerdict, NamedEvent, ProposedGroups, grouped_verdict, intake_workspace_goals, recheck_workspace_goals,
)
from .workspace_guide import GuidePolicy, GuideReport, GuideReview
from .workspace_profiles import WorkspaceProfile, WorkspaceProfiles
from .workspace_progress import Diagnose, Execution, Progress, authorized_summary, execution
from .workspace_restatement import Restate, Restatement, RewrittenQuestion
from .workspace_scope import InvalidScope, ScopeGrant, WorkspaceScope

DEFAULT_LEASE_SECONDS = 60


@dataclass(frozen=True, repr=False)
class PropertyVisit:
    """本次启动独占的连接与许可。事件判断与条件读取分别用 intent 和 filters，不能互借范围。"""

    session: DefinitionSession
    grant: MentionGrant
    model: Callable[[MentionInput], Awaitable[object]] | None
    selector: PropertySelector | None = None
    selection: SelectionGrant | None = None
    max_pages: int = 8
    review_cutoff: EventReviewCutoff | None = None
    confirmed: tuple[ValueMention, ...] = ()
    intent: EventIntent | None = None
    filters: FilterScope | None = None
    # 按本次任务批准用观察时点调用指名判断，独立于提词和属性读取许可。
    allow_verdict: Callable[[], bool] | None = None
    # 首问的外发许可不覆盖用户改写。由新访问为这一修订逐次核准。
    allow_restatement: Callable[[], bool] | None = None
    # 显式提供一份离线名称提议时，本次原问不再调用提词模型。
    names: NameLoader | None = None
    # 读取目录或提议口径不代表获准定位业务记录、核对明细。
    allow_measure: Callable[[], bool] | None = None


@dataclass(frozen=True, repr=False)
class _EventReport:
    """只保存本任务实际导出的事件底稿。查看时重新获取委托，不保留执行连接。"""

    access: DeliveryAccess
    reason: str
    record: str


type _Pending = MeaningQuestion | Restatement
type _Report = PropertyReport | _EventReport | VerdictReport | GroupReport | GuideReport | _Pending


def _group_ambiguity(group: ProposedGroups) -> ProposedGroups | GoalIntake:
    """只有单独一项未定所求能交回改写。有主项、跟进或可核口径时保留原组。"""
    if len(group.basis.goals) != 1:
        return group
    goal, = group.basis.goals
    if goal.operation != "unknown" or goal.gap != "ambiguous" or goal.intent or goal.depends_on is not None:
        return group
    words = group.words
    if stop := words.check():
        return words.stopped(stop)
    # 原焦点必须在本次核过的引文里，不能让改写题回落到另一个主体或限定词。
    focus = goal.focus.mention
    if not any(t.mention == focus for t in words.intake.mentions):
        return words.stopped("invalid_proposal")
    return words.stopped("clarify", focus)


def _ordinary_filter(visit: PropertyVisit, scope: ScopeGrant, intake: GoalIntake) -> bool:
    """无关类型沿用独立批准的 L15 读取。只有同厂、同日且实际下推了时刻的条件才有整组依据。"""
    goals = intake.current()
    if not goals or len(goals) != 1 or not isinstance(goals[0], FilteredGoal):
        return False
    goal, = goals
    grant, intent = goal.scope, visit.intent
    owners = (goal.owner.name, goal.link.target.name) if goal.link else (goal.owner.name,)
    return (
        scope.ordinary(*owners) and grant is visit.filters and grant.as_of == intent.as_of
        and grant.plant == intent.plant and grant.day == intent.day and grant.today == intent.today
        and grant.max_pages <= intent.max_pages and grant.max_rows <= intent.max_rows
        and any(c.property.definition.get("baseType") == "timestamp" and c.op == "eq" for c in goal.where)
    )


@dataclass
class _Work:
    """首问与一次补答分别持有唯一推进资格。原受理时刻用于观察，单调时钟只用于判断过期。"""

    run: StoredRun
    created_at: datetime
    principal: RunPrincipal
    scope_grant: ScopeGrant | None
    receipt: tuple[str, str, dict] | None = None
    accepted: bool | str | RelatedSelection | None = None
    state: str = "pending"
    claim: StartClaim | None = None
    deadline: float = 0
    progress: Progress | None = None
    active: Execution | None = None
    # 原任务只有首问和一次补答。确认沿用原修订，完整改写另领一份修订。
    records: list[tuple[str, dict | None]] = field(default_factory=list)
    # 只有最终交付的修订可回看。与每次执行分开累计，不依赖查看次数增长记录数。
    reviews: dict[str, dict[str, int]] | None = field(default_factory=dict)

    def selected(self, choice: RelatedSelection) -> bool:
        """登记和派发之间不能换题、换号，也不能把一次选择用作改问。调用方持有登记锁。"""
        item = self.run.meaning
        return bool(
            item and self.receipt and self.run.input_revision is None and self.accepted == choice
            and choice.matches(self.receipt) and item.accepts(self.receipt[2]) == choice
        )

    def seal(self, result: str) -> None:
        """持登记锁收口，过期也不等外部网络。业务发布不依赖观测结果。"""
        attempt, self.active = self.active, None
        if self.progress is not None and self.state in ("waiting", "ended"):
            try:
                self.progress.finish(result)
            except (Exception, CancelledError):
                self.progress = None
        if attempt is not None and attempt.technical:
            try:
                report = attempt.seal(result)
            except (Exception, CancelledError):
                report = None
            self.records[-1] = attempt.revision, report

    def publish(self, report: _Report, *, expired: bool = False) -> None:
        """持锁同时推进位置和底稿。补答只能结束，不能再发一道题。"""
        if isinstance(report, (MeaningQuestion, Restatement)):
            if self.receipt is not None or self.run.last_event_id != 1:
                raise ValueError("本次任务不能再次提问")
            self.run = replace(
                self.run, status="waiting_input", last_event_id=2, goal_id=report.goal_id,
                meaning=report if isinstance(report, MeaningQuestion) else None,
                restatement=report if isinstance(report, Restatement) else None,
            )
            self.state, self.claim = "waiting", None
            self.seal("waiting_input")
            return
        # 只有补答通过重核且已实际登记派发，才可把新原值或判断关联到原目标。
        if self.run.pending and self.run.last_event_id == 4:
            if self.run.restatement and isinstance(report, PropertyReport):
                report = report.revised(self.run.goal_id)
            elif isinstance(report, VerdictReport):
                report = replace(report, goal=self.run.goal_id, revised=True)
        self.run = replace(
            self.run, status="ended", last_event_id=self.run.last_event_id + 1,
            version=2 if self.receipt else 1, end_reason=report.reason, meaning=None, restatement=None,
            properties=report if isinstance(report, PropertyReport) else None,
            guide=report if isinstance(report, GuideReport) else None,
            verdict=report if isinstance(report, VerdictReport) else None,
            measure=report if isinstance(report, GroupReport) else None,
            event_record=report.record if isinstance(report, _EventReport) else None,
            # 只保留本次确认缩小了判断范围这一事实。题干、旧展示标签和提议均不进入结果。
            confirmed_window=(
                isinstance(report, _EventReport) and self.accepted is True
                and self.run.meaning is not None and self.run.meaning.candidate.names is not None
            ),
        )
        self.state = "ended"
        self.claim = None
        self.seal("expired" if expired else report.reason)


class _Store:
    """仅限单进程演练。派发之前允许过期重领，之后即使没有收到结果也不能重放。"""

    def __init__(
        self, scope: WorkspaceScope | None, progress: bool, diagnose: Diagnose | None, lease_seconds: float,
        *, interactive: bool = False, detailed_progress: bool = False, profiles: WorkspaceProfiles | None = None,
    ):
        self._lease_seconds = lease_seconds
        self.scope = scope
        self._progress = progress
        self._detailed_progress = detailed_progress
        self._interactive = interactive
        self.profiles = profiles
        self._diagnose = diagnose
        self._lock = Lock()
        self._keys: dict[tuple[tuple[str, str, str], str], str] = {}
        self._work: dict[str, _Work] = {}

    def create_or_find(self, principal: RunPrincipal, key: str, question: FirstQuestion) -> StoredRun:
        """同主体同键只登记一次。由原入口在核权后比对首问，避免泄露冲突。"""
        # 即使重发也要核实当前条件。外部委托始终在登记锁外运行。
        grant = self.scope.freeze(principal, question.context) if self.scope is not None else None
        return self.register(principal, key, question, grant)

    def by_key(self, principal: RunPrincipal, key: str) -> StoredRun | None:
        """在核对新父引用前查原命令。同键重发可以找回仍在运行的任务。"""
        with self._lock:
            run_id = self._keys.get((principal.subject, key))
            return self._work[run_id].run if run_id else None

    def register(
        self, principal: RunPrincipal, key: str, question: FirstQuestion, grant: ScopeGrant | None,
        parent: StoredRun | None = None, profile_id: str | None = None,
    ) -> StoredRun:
        """锁外先核准完整条件和父任务。锁内以同一登记复核父子归属，并裁决并发重发和续问。"""
        if profile_id is not None and self.profiles is None:
            raise InvalidScope
        profile = self.profiles.bind(principal, profile_id) if self.profiles else None
        command = principal.subject, key
        with self._lock:
            if command in self._keys:
                return self._work[self._keys[command]].run
            if parent is None:
                session_id, parent_id = token_urlsafe(16), None
            else:
                session_id, parent_id = parent.access.owner.session_id, parent.access.owner.run_id
                work = self._work.get(parent_id)
                if (
                    work is None or work.run is not parent or work.state != "ended" or work.scope_grant != grant
                    or not parent.delivered_to(principal, session_id, parent_id, question.context)
                    or any(w.run.access.owner.session_id == session_id and w.run.read_only is True
                           and w.run.status != "ended" for w in self._work.values())
                ):
                    raise InvalidScope
            owner = DeliveryOwner(*principal.subject, session_id, token_urlsafe(16))
            access = DeliveryAccess(owner, principal.authorization, principal.revision)
            run = StoredRun(
                access, 1, 1, "running", True, deepcopy(question), parent_run_id=parent_id,
                requested_profile_id=profile_id, profile=profile,
            )
            self._work[owner.run_id] = _Work(run, datetime.now(UTC), principal, grant)
            self._keys[command] = owner.run_id
            return run

    def recent(
        self, principal: RunPrincipal, session_id: str | None,
    ) -> tuple[tuple[StoredRun, datetime], ...]:
        """按登记顺序截取候选。即使系统时钟倒退也不改变先后，逐项可见性另在锁外核定。"""
        with self._lock:
            return tuple(
                (work.run, work.created_at) for work in reversed(self._work.values())
                if work.principal.subject == principal.subject
                and (session_id is None or work.run.access.owner.session_id == session_id)
            )

    def matches(self, access: DeliveryAccess, context: dict[str, str], grant: ScopeGrant | None) -> bool:
        """同一内存服务可保留其他受理条件的记录。同源页面只接纳启动时核准的那一组。"""
        with self._lock:
            work = self._work.get(access.owner.run_id)
            return (
                work is not None and work.run.access == access and work.scope_grant == grant
                and work.run.original is not None and work.run.original.context == context
            )

    def approved(self, access: DeliveryAccess, principal: RunPrincipal | None = None) -> bool:
        """查看时按当前主体复核。执行时另核启动资格，再按登记的无凭据主体取得当前依据。"""
        if self.scope is None:
            return True
        with self._lock:
            work = self._work.get(access.owner.run_id)
            if not work or work.run.access != access or work.scope_grant is None or not work.run.original:
                return False
            original = work.run.original
        return self.scope.expected(principal or work.principal, original.context) == work.scope_grant

    def find(self, principal: RunPrincipal, run_id: str) -> StoredRun | None:
        found = self.lookup(principal, run_id, "", "")
        return found[0] if found else None

    def session_access(self, principal: RunPrincipal, session_id: str) -> DeliveryAccess | None:
        """只为手选行动核对已有会话。不能凭会话号读取旧题，也不从这里取得行动权限。"""
        with self._lock:
            for work in self._work.values():
                access = work.run.access
                owner = access.owner
                if (
                    owner.session_id == session_id and (owner.user, owner.application, owner.ontology) == principal.subject
                    and (access.authorization, access.revision) == (principal.authorization, principal.revision)
                ):
                    return access
        return None

    def lookup(
        self, principal: RunPrincipal, run_id: str, question_id: str, key: str,
    ) -> tuple[StoredRun, dict | None] | None:
        """查证时同时取最新任务位置和原键参数。补答即使已结束也保留最小查重依据。"""
        with self._lock:
            work = self._work.get(run_id)
            if work:
                owner = work.run.access.owner
                if (owner.user, owner.application, owner.ontology) == principal.subject:
                    receipt = work.receipt
                    original = receipt[2].copy() if receipt and receipt[:2] == (question_id, key) else None
                    return work.run, original
            return None

    def receive(
        self, expected: StoredRun, question_id: str, key: str, answer: dict,
    ) -> tuple[StoredRun, dict | None] | None:
        """原子登记一次已获准的补答。首问原文始终保留，不能被改写后的输入覆盖。"""
        with self._lock:
            work = self._work.get(expected.access.owner.run_id)
            if not work or work.run.access != expected.access:
                return None
            if work.receipt:
                qid, saved_key, original = work.receipt
                return work.run, original.copy() if (qid, saved_key) == (question_id, key) else None
            item = expected.pending
            if (
                work.run is not expected or work.state != "waiting" or item is None
                or (expected.version, expected.last_event_id) != (1, 2)
                or question_id != item.question_id or answer.get("expectedVersion") != expected.version
                or (accepted := item.accepts(answer)) is None
            ):
                return work.run, None
            work.receipt = question_id, key, answer.copy()
            work.accepted = accepted
            revision = item.revision if isinstance(item, Restatement) else expected.input_revision
            work.run = replace(expected, status="running", last_event_id=3, input_revision=revision)
            work.state = "pending"
            return work.run, answer.copy()

    def claim(self) -> StartClaim | None:
        """每次领取时固定截止点。模型回包不续期，重领不改变原始受理时间。"""
        with self._lock:
            now = monotonic()
            for work in self._work.values():
                if work.state == "pending" or work.state == "claimed" and work.deadline <= now:
                    attempt = work.claim.attempt + 1 if work.claim else 1
                    work.claim = StartClaim(work.run.access, attempt, token_urlsafe(16), work.created_at)
                    work.state, work.deadline = "claimed", now + self._lease_seconds
                    return work.claim
            return None

    def _held(self, claim: StartClaim, state: str) -> _Work | None:
        work = self._work.get(claim.access.owner.run_id)
        if work and work.claim is claim and work.state == state and monotonic() < work.deadline:
            return work
        return None

    def dispatch(self, claim: StartClaim) -> bool:
        with self._lock:
            if work := self._held(claim, "claimed"):
                work.state = "dispatched"
                return True
            return False

    def consume(self, claim: StartClaim) -> FirstQuestion | None:
        with self._lock:
            if work := self._held(claim, "dispatched"):
                work.state = "consumed"
                # 先为本次执行占位。即使此后的观测装配失败，也不能只拿另一轮拼出完整记录。
                if self._diagnose is not None:
                    work.records.append((work.run.input_revision or "r1", None))
                return deepcopy(work.run.original)
            return None

    def active(self, claim: StartClaim, parent_id: str | None) -> bool:
        """核对执行资格时在锁外复核原组合。收回模型许可不应一并收回历史结论的查看权。"""
        with self._lock:
            work = self._held(claim, "consumed")
            if work is None or work.run.parent_run_id != parent_id:
                return False
            if self.profiles is None:
                return True
            principal, profile = work.principal, work.run.profile
        if not self.profiles.permits(principal, profile):
            return False
        # 本地核权过程中也可能过期。外发前仍须持有原领取和同一组合。
        with self._lock:
            return (self._held(claim, "consumed") is work and work.run.profile is profile
                    and work.run.parent_run_id == parent_id)

    def observe(self, claim: StartClaim) -> Execution | None:
        """同一个任务可有两次执行。每次都只认仍在期限内的当前消费人。"""
        if not self._progress and self._diagnose is None:
            return None

        def stage(name: str) -> None:
            with self._lock:
                if (current := self._held(claim, "consumed")) and current.active is attempt and current.progress:
                    try:
                        current.progress.start(name)
                    except (Exception, CancelledError):
                        current.progress = None

        with self._lock:
            if not (work := self._held(claim, "consumed")):
                return None
            # 若首问采集损坏，补答不能另开从 1 开始的序列冒充原任务的后续进展。
            if self._progress and work.receipt is None and work.progress is None:
                work.progress = Progress(detailed=self._detailed_progress)
            attempt = Execution(
                claim.access, work.run.input_revision or "r1", 2 if work.receipt else 1,
                claim.attempt, stage, self._diagnose is not None, interactive=self._interactive,
                detailed_progress=self._detailed_progress,
            )
            work.active = attempt
            return attempt

    def progress(self, principal: RunPrincipal, run_id: str, version: int, position: int) -> dict | None:
        """只给本次已核准的位置附上阶段，不能把补答时的新活动拼进迟到的旧问题。"""
        with self._lock:
            work = self._work.get(run_id)
            if (
                work and work.progress and work.principal.subject == principal.subject
                and (work.run.version, work.run.last_event_id) == (version, position)
                and not (work.state == "consumed" and work.active is None)
            ):
                return work.progress.snapshot()
            return None

    def questions(self, run: StoredRun) -> tuple[str, str | None] | None:
        """锁内只比对原登记。选项也可以用文字提交，须由已受理的答复类型区分完整改写。"""
        with self._lock:
            work = self._work.get(run.access.owner.run_id)
            if work is None or work.run is not run or run.original is None:
                return None
            original, accepted = run.original.question, work.accepted
            if type(original) is not str or not original.strip() or "\x00" in original:
                return None
            stage = question_stage(run.status, run.version, run.last_event_id)
            if stage == "first":
                if work.receipt is None and accepted is None and run.input_revision is None:
                    return original, None
                return None
            if stage != "answer" or not work.receipt:
                return None
            if type(accepted) is bool and run.input_revision is None:
                return original, None
            if isinstance(accepted, RelatedSelection) and run.input_revision is None and accepted.matches(work.receipt):
                return original, None
            if (
                type(accepted) is str and accepted.strip() and accepted.strip() != original.strip()
                and "\x00" not in accepted and run.input_revision
                and work.receipt[2] == {"expectedVersion": 1, "text": accepted}
            ):
                return original, accepted
            return None

    def reviewed(self, access: DeliveryAccess, version: int, detail: bool, elapsed_ns: int | None) -> None:
        """只认本次读取的登记版本。只替换两个累计值，旧快照在锁外核权时仍保持一致。"""
        with self._lock:
            work = self._work.get(access.owner.run_id)
            if (
                not work or work.run.access is not access or work.run.version != version
                or work.run.status != "ended" or work.reviews is None or not work.records
            ):
                return
            name = "evidence" if detail else "snapshot"
            if type(elapsed_ns) is not int or elapsed_ns < 0:
                work.reviews = None
                return
            prior = work.reviews.get(name, {})
            count = prior.get("count", 0) + 1
            total = prior.get("elapsed_ns", 0) + elapsed_ns
            if max(count, total) >= 2**63:
                work.reviews = None
                return
            work.reviews[name] = {"count": count, "elapsed_ns": total}

    def diagnostics(
        self, subject: str, run_id: str, revision: str, *, project: Callable[[dict], object] | None = None,
    ) -> object | None:
        """锁内仅截取已封存的记录，排查授权回调在锁外执行。"""
        if not all(type(s) is str and s.strip() for s in (subject, run_id, revision)):
            return None
        with self._lock:
            work = self._work.get(run_id)
            if work is None or self._diagnose is None or work.active and work.active.revision == revision:
                return None
            owner = work.run.access.owner
            records = tuple(report for current, report in work.records if current == revision)
            # 丢失锚点的交互记录不能降格为原静态协议，绕过区间和白名单检查。
            if self._interactive and any(type(record) is not dict or "started_ns" not in record for record in records):
                return None
            reviews = None
            if revision == (work.run.input_revision or "r1"):
                if work.reviews is None:
                    return None
                reviews = work.reviews.copy() or None
        return authorized_summary(self._diagnose, subject, owner, revision, records, reviews=reviews, project=project)

    def cancelled(self, claim: StartClaim) -> None:
        """取消仍交给调用者。保留受限调用记录，原任务状态继续由失联清理裁决。"""
        with self._lock:
            if work := self._held(claim, "consumed"):
                work.seal("cancelled")

    def command(
        self, claim: StartClaim,
    ) -> tuple[
        bool, _Pending | None, bool | str | RelatedSelection | None, ScopeGrant | None, WorkspaceProfile | None,
        RunPrincipal, str | None, float,
    ] | None:
        """按本次领取识别首问或补答，不能依据访问中传来的问题文字分流。"""
        with self._lock:
            work = self._held(claim, "consumed")
            if not work:
                return None
            if isinstance(work.accepted, RelatedSelection) and not work.selected(work.accepted):
                return None
            # 首问时无选择权限不发题。允许提问也不能免去后续每次展示和提交的核权。
            eligible = work.principal.can_read is True and work.principal.can_answer is True
            return (eligible and work.receipt is None, work.run.pending, work.accepted, work.scope_grant,
                    work.run.profile, work.principal, work.run.parent_run_id, work.deadline)

    def begin_read(self, claim: StartClaim, item: _Pending, selection: RelatedSelection | None = None) -> bool:
        """重核选择或改写许可后登记派发。此后即使结果未知，也不重领这次读取。"""
        with self._lock:
            work = self._held(claim, "consumed")
            if not work or work.run.pending is not item or (work.run.version, work.run.last_event_id) != (1, 3):
                return False
            if selection is not None:
                if not work.selected(selection):
                    return False
            elif isinstance(item, Restatement):
                if type(work.accepted) is not str or work.run.input_revision != item.revision:
                    return False
            elif work.accepted is not True:
                return False
            work.run = replace(work.run, version=2, last_event_id=4)
            return True

    def _close(self, claim: StartClaim, state: str, report: _Report) -> bool:
        with self._lock:
            if work := self._held(claim, state):
                work.publish(report)
                return True
            return False

    def reject(self, claim: StartClaim, *, dispatched: bool) -> bool:
        return self._close(claim, "dispatched" if dispatched else "claimed", PropertyReport(claim.access, "rejected"))

    def fail(self, claim: StartClaim) -> bool:
        return self.finish(claim, PropertyReport(claim.access, "failed"))

    def finish(self, claim: StartClaim, report: _Report) -> bool:
        return report.access == claim.access and self._close(claim, "consumed", report)

    def expire_one(self) -> bool:
        """派发后失联只发布失败。迟到的回调不再持有原资格。"""
        with self._lock:
            for work in self._work.values():
                if work.state in ("dispatched", "consumed") and work.deadline <= monotonic():
                    work.publish(PropertyReport(work.run.access, "failed"), expired=True)
                    return True
            return False


class PropertyWorkspace:
    """交给 create_app 的只有 creation。推进与清理均由受信执行者单独调用。"""

    def __init__(
        self, *, authenticate: Callable[[str], RunPrincipal | None],
        visible: Callable[[RunPrincipal, DeliveryAccess], bool],
        authorize: Callable[[DeliveryOwner], DeliveryAccess | None],
        visit: Callable[[DeliveryAccess, EventQuestion], AbstractAsyncContextManager[PropertyVisit]],
        review: PropertyReview,
        historical: HistoricalReview | None = None,
        verdict_visit: VerdictVisit | None = None,
        confirm: Confirm | None = None,
        restate: Restate | None = None,
        resume: Callable[
            [DeliveryAccess, EventQuestion, int | MeaningQuestion], AbstractAsyncContextManager[PropertyVisit],
        ] | None = None,
        scope: WorkspaceScope | None = None,
        background: Background | None = None,
        measure_visit: VerdictVisit | None = None,
        value_policy: ValuePolicy | None = None,
        path_policy: PathPolicy | None = None,
        interactive: InteractiveReads | None = None,
        guide_policy: GuidePolicy | None = None,
        allow_measure: Callable[[DeliveryAccess], bool] | None = None,
        allow_verdict: Callable[[DeliveryAccess], bool] | None = None,
        progress: bool = False,
        detailed_progress: bool = False,
        diagnose: Diagnose | None = None,
        show_question: Callable[[DeliveryAccess], bool] | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        read_window_seconds: float | None = None,
    ):
        # 两个上限都从领取开始。先分别校验再取较短者，避免错误配置被另一个上限掩盖。
        limits = (lease_seconds,)
        if read_window_seconds is not None:
            if interactive is None:
                raise ValueError("只有交互式只读任务可指定平台读取窗口")
            limits += (read_window_seconds,)
        if any(type(n) not in (int, float) or not 0 < n <= float_info.max for n in limits):
            raise ValueError("工作台领取时限与平台读取窗口必须是有限的正秒数")
        if type(progress) is not bool or diagnose is not None and not callable(diagnose):
            raise ValueError("进展或独立排查授权配置无效")
        if type(detailed_progress) is not bool or detailed_progress and not progress:
            raise ValueError("只有启用进展后才能开启活动和耗时展示")
        if show_question is not None and not callable(show_question):
            raise ValueError("展示问题需要逐次核准")
        answers = confirm is not None or restate is not None
        if answers != (resume is not None):
            raise ValueError("口径确认或问题改写需同时装配当前展示授权和新访问")

        def allowed(principal: RunPrincipal, access: DeliveryAccess) -> bool:
            # 原词标签和来源都按原代次核准。换权后不借用旧授权打开或查重。
            return (
                principal.authorization == access.authorization and principal.revision == access.revision
                and visible(principal, access) is True and self._store.approved(access, principal)
            )

        def confirm_current(access: DeliveryAccess, prompt: MeaningPrompt | MeasurePrompt) -> bool:
            """刷新题干和接收答复同样要有本组显示权限，不能等到查询时才发现失权。"""
            if not isinstance(prompt, MeasurePrompt):
                return confirm(access, prompt) is True
            if prompt.permission:
                owner, expected = prompt.permission
                if value_policy is None or value_policy(access, owner) != expected:
                    return False

            def visible_paths() -> bool:
                if interactive and any(ref.kind == "query" for ref in prompt.display):
                    if not allow_measure or allow_measure(access) is not True:
                        return False
                return all(path_policy and path_policy(access, ref) == right for ref, right in prompt.paths)

            # 核准题干和选项期间若有任一候选撤权，整组旧选择都不能再展示或消费。
            return visible_paths() and confirm(access, prompt) is True and (not prompt.labels or visible_paths())

        def questions(run: StoredRun) -> tuple[str, str | None] | None:
            # 先在登记锁外核准本次展示，不向委托发送用户原话。
            return self._store.questions(run) if show_question(run.access) is True else None

        self._store = _Store(
            scope, progress, diagnose, min(limits), interactive=interactive is not None,
            detailed_progress=detailed_progress, profiles=interactive.profiles if interactive else None,
        )
        self.creation = RunCreation(
            authenticate, self._store, allowed, property_review=review, historical=historical, verdict_visit=verdict_visit,
            confirm=confirm_current if confirm else None, restate=restate, answers=self._store if answers else None,
            scope=scope, background=background, measure_visit=measure_visit, value_policy=value_policy,
            allow_column=interactive.allow_column if interactive else None,
            guides=GuideReview(guide_policy, visit) if guide_policy else None,
            allow_measure=allow_measure, allow_verdict=allow_verdict,
            path_policy=path_policy, progress=self._store.progress if progress else None,
            questions=questions if show_question is not None else None,
            reviewed=self._store.reviewed if diagnose is not None and interactive is not None else None,
        )
        self._admission = StartAdmission(self._store, authorize)
        self._visit = visit
        self._resume = resume
        self._interactive = interactive

    def expire_one(self) -> bool:
        """在受信端清理至多一项已过期的派发。"""
        return self._store.expire_one()

    def diagnostics(self, subject: str, run_id: str, input_revision: str) -> dict | None:
        """仅供受信部署排查。同一次确认沿用首问修订，改写后须对新修订单独核权。"""
        report = self._store.diagnostics(subject, run_id, input_revision)
        return report if type(report) is dict else None

    async def _execute(
        self, visit: PropertyVisit, question: EventQuestion, claim: StartClaim, bound: Callable[[], bool],
        can_ask: bool, pending: _Pending | None, scope: ScopeGrant | None, selection: RelatedSelection | None,
        profile: WorkspaceProfile | None, followup: SessionRead | None,
    ) -> _Report:
        """只在显式装配历史复核后启用共同入口。一次提议产生一个核准结果，不试跑两种读取。"""
        session, grant, access = visit.session, visit.grant, claim.access
        if self._interactive:
            return await investigate(
                self._interactive, visit, access, question, self.creation, scope, can_ask, pending, selection,
                bound=bound, begin=lambda: self._store.begin_read(claim, pending, selection), profile=profile,
                followup=followup,
            )
        if isinstance(pending, MeaningQuestion) and isinstance(pending.candidate, ReadRemainder):
            return PropertyReport(access, "rejected")
        observed = event_instant(question.as_of)
        origin = (
            isinstance(pending, MeaningQuestion) and isinstance(pending.prompt, MeaningPrompt)
            and pending.prompt.output is not None
        )
        restoring = origin or isinstance(pending, MeaningQuestion) and isinstance(pending.prompt, MeasurePrompt)
        if isinstance(pending, Restatement):
            if failure := pending.check(visit, question):
                return PropertyReport.gap(access, question.as_of, failure, goal_id=pending.goal_id)
        elif pending:
            # 即使新连接初始配置更宽，也不得恢复旧额度或把旧选择套在新时点、范围上。
            intent = visit.intent
            if (
                type(intent) is not EventIntent or intent.error() or intent.terms() != pending.intent.terms()
                or visit.confirmed != (() if restoring else pending.candidate.confirmed)
                or visit.review_cutoff != intent.review_cutoff
                or intent.as_of != question.as_of or not isinstance(session, FirstLookup)
            ):
                return PropertyReport.gap(access, question.as_of, "meaning_changed", goal_id=pending.goal_id)
            if (
                session.access.requests + session.access.remaining > pending.remaining
                or session.view.reads_left > pending.reads_left or intent.max_pages > pending.intent.max_pages
                or intent.max_rows > pending.intent.max_rows
            ):
                return PropertyReport.gap(access, question.as_of, "budget", goal_id=pending.goal_id)
        verdicts = self.creation.verdict_visit is not None and visit.allow_verdict is not None
        if failure := _preflight(session, grant, observed, visit.max_pages, visit.review_cutoff, verdicts=verdicts):
            if pending:
                return PropertyReport.gap(access, question.as_of, failure.reason, goal_id=pending.goal_id)
            return PropertyReport.capture(access, question.as_of, visit.review_cutoff, failure)
        common = self.creation.historical is not None
        scoped = self.creation.scope is not None
        if isinstance(pending, Restatement) and (not bound() or not self._store.begin_read(claim, pending)):
            return PropertyReport(access, "rejected")
        measures = self.creation.measure_visit is not None and visit.allow_measure is not None
        # 仍保留全部冻结声明。允许已有条件入口核对定义，派发前按实际起点和终点复核是否无关。
        check_filter = (
            scope is not None and self.creation.value_policy is not None and visit.filters is not None
            and type(visit.names) in (MeasureGoals, PathGoals, DiscoveryGoals)
        )
        if restoring:
            # 整体补看和起点确认都要核对当前端口的实际版号。保留早期离线核量省略端口的行为。
            if type(visit.names) is DiscoveryGoals:
                changed = pending.candidate.version != visit.names.prompt_version
            elif type(visit.names) in (MeasureGoals, PathGoals):
                changed = pending.candidate.version != visit.names.packet_type.prompt_version
            else:
                changed = origin or pending.candidate.version in CONNECTED_VERSIONS
            if changed:
                return PropertyReport.gap(access, question.as_of, "meaning_changed", goal_id=pending.goal_id)
            if origin or pending.prompt.requires_verdict:
                # 判断恢复只认本次判断许可，不借核量许可，也不向重开的发现端口补发提议。
                if not verdicts or visit.allow_verdict() is not True:
                    return PropertyReport.gap(access, question.as_of, "not_authorized", goal_id=pending.goal_id)
            elif not measures and not (pending.prompt.permission or pending.prompt.paths):
                return PropertyReport.gap(access, question.as_of, "not_authorized", goal_id=pending.goal_id)
            result = await proposed_words(session, grant, observed, retained=pending.candidate)
            if isinstance(result, GoalIntake) or not isinstance(result[0], MeasureWords):
                return PropertyReport.gap(access, question.as_of, "meaning_changed", goal_id=pending.goal_id)
            goal = ProposedGroups(*result)
        elif isinstance(pending, MeaningQuestion):
            goal = await recheck_workspace_goals(
                session, grant, pending.candidate, observed_at=observed, confirmed=visit.confirmed,
            )
        elif common or visit.filters is not None or scoped or visit.names is not None:
            goal = await intake_workspace_goals(
                session, grant, visit.model, observed_at=observed, confirmed=visit.confirmed,
                suggest=can_ask and self.creation.confirm is not None,
                filters=visit.filters, events=common, require_range=scoped and not check_filter,
                names=visit.names, measures=measures,
                scope=scope,
            )
        else:
            goal = await intake_goals(session, grant, visit.model, observed_at=observed, confirmed=visit.confirmed)
        if not bound():
            return PropertyReport(access, "rejected")
        if isinstance(goal, ProposedGroups):
            # 只有整组恰为一项已核判断，才交给原判断核验器。其他组合保留各自目标及共同限定。
            goal = grouped_verdict(session, goal)
        if origin and (not isinstance(goal, BoundVerdict) or not goal.choice):
            return PropertyReport.gap(access, question.as_of, "meaning_changed", goal_id=pending.goal_id)
        if isinstance(goal, ProposedGroups):
            if not common or self.creation.measure_visit is None:
                return PropertyReport.gap(access, question.as_of, "unsupported")
            # 先核准组合入口。改写后仍有同类歧义时只说明缺口，不能再次出题。
            if self.creation.restate is not None and (can_ask or isinstance(pending, Restatement)):
                goal = _group_ambiguity(goal)
        if isinstance(goal, ProposedGroups):
            return await grouped_read(
                session, goal, access, question.as_of, visit.intent, visit.review_cutoff,
                visit.allow_measure, visit.max_pages, self.creation.historical.max_requests,
                pending, self.creation.confirm, can_ask,
                lambda: bound() and self._store.begin_read(claim, pending, selection),
                scope=scope, policy=self.creation.value_policy, path_policy=self.creation.path_policy,
                allow_verdict=visit.allow_verdict if verdicts else None, selection=selection,
            )
        if isinstance(pending, MeaningQuestion) and not origin and (
            not isinstance(goal, NamedEvent) or pending.candidate != goal.candidate
        ):
            return PropertyReport.gap(access, question.as_of, "meaning_changed", goal_id=pending.goal_id)
        if isinstance(goal, NamedEvent):
            if scope and scope.snapshots:
                binding = goal.mentions.binding
                if not all(
                    end and len(end.candidates) == 1 and scope.ordinary(end.candidates[0].ref.ref)
                    for end in (binding.start, binding.target)
                ):
                    return PropertyReport.gap(access, question.as_of, "snapshot_required")
            return await self._judgment(visit, question, claim, bound, goal, pending)
        # 主键直查不能落实整组限制。独立批准的按日筛选需同时证明没有遗漏两端的时间用途。
        if scoped and (
            isinstance(goal, KeyedVerdict) or isinstance(goal, GoalIntake) and (
                goal.reason == "unscoped" or goal.reason == "bound" and not (
                    check_filter and _ordinary_filter(visit, scope, goal)
                )
            )
        ):
            return PropertyReport.gap(access, question.as_of, "unscoped")
        if isinstance(goal, (KeyedVerdict, BoundVerdict)):
            if scope and isinstance(goal, BoundVerdict) and not scope.ordinary(goal.start.ref, goal.owner.ref):
                return PropertyReport.gap(access, question.as_of, "snapshot_required")
            if not verdicts:
                return PropertyReport.gap(access, question.as_of, "not_authorized")
            proof = await run_verdict(
                session, goal, question.as_of, visit.review_cutoff, visit.allow_verdict,
                intent=visit.intent, max_pages=visit.max_pages, history_limit=self.creation.historical.max_requests,
                reader=access, background=self.creation.background,
                pending=pending if origin else None, confirm=self.creation.confirm if can_ask or origin else None,
                begin=lambda: bound() and self._store.begin_read(claim, pending),
            )
            if isinstance(proof, MeaningQuestion):
                return proof
            if isinstance(proof, str):
                if proof == "unknown_watermark":
                    proof = "verdict_watermark"
                elif proof in ("contract", "data_issue", "incomplete"):
                    proof = "verdict_incomplete"
                return PropertyReport.gap(access, question.as_of, proof, goal_id=pending.goal_id if origin else None)
            return VerdictReport(access, proof)
        if can_ask and self.creation.restate is not None:
            item = Restatement.issue(access, visit, question, goal)
            if isinstance(item, str):
                return PropertyReport.gap(access, question.as_of, item)
            if item:
                if not item.approved(self.creation.restate):
                    return PropertyReport.gap(access, question.as_of, "not_authorized")
                return item
        if visit.filters is not None:
            if goal.reason in ("no_filter", "invalid_clock", "invalid_scope"):
                return PropertyReport.gap(access, question.as_of, goal.reason)
            if goal.reason in ("missing_condition", "unsupported", "no_match"):
                return PropertyReport.gap(access, question.as_of, "filter_conditions")
        if common:
            if goal.reason == "clarify":
                return PropertyReport.gap(access, question.as_of, "workspace_ambiguity")
            if goal.reason in ("unsupported", "missing_condition", "no_match", "inactive"):
                return PropertyReport.gap(access, question.as_of, "workspace_conditions")
            if goal.reason in ("incomplete", "invalid_link", "conflict"):
                return PropertyReport.gap(access, question.as_of, "workspace_definitions")
        result = await _run_intake(
            session, grant, goal, visit.selector, visit.selection, visit.max_pages, visit.review_cutoff,
        )
        return PropertyReport.capture(access, question.as_of, visit.review_cutoff, result)

    async def _judgment(
        self, visit: PropertyVisit, question: EventQuestion, claim: StartClaim, bound: Callable[[], bool],
        goal: NamedEvent, pending: _Pending | None,
    ) -> _Report:
        """只执行本次核准的窗口判断。缺范围或版本依据时停止，不能改查一列充当回答。"""
        session, intent, access = visit.session, visit.intent, claim.access

        def gap(reason: str) -> PropertyReport:
            return PropertyReport.gap(access, question.as_of, reason, goal_id=pending.goal_id if pending else None)

        def current() -> DeliveryAccess | None:
            return access if bound() else None

        if (
            not isinstance(session, FirstLookup) or type(intent) is not EventIntent or intent.error()
            or intent.as_of != question.as_of or intent.review_cutoff != visit.review_cutoff
            or not intent.business_date(session.access.time_zone)
        ):
            return gap("missing_scope")
        if session.view.reads_left < 2 or session.access.remaining < 2 or not intent.max_pages or not intent.max_rows:
            return gap("budget")
        prepared = None
        if goal.candidate is not None:
            # 只读定义。即使只是建议，范围编号、依赖、实际规则和时间列也必须成立。
            prepared = PublishedEvent(session, goal.purpose, intent, goal.mentions.instance)
            if stop := await prepared.prepare(goal.mentions.binding):
                if stop in ("budget", "limit", "forbidden", "not_authorized", "unauthenticated", "unavailable"):
                    return gap(stop)
                return gap("meaning_changed" if pending else "rule_unavailable")
            if not pending:
                # 重开访问需再核同批定义，另需起点与关联各一次读取。刷新不计作新访问。
                if session.access.remaining < session.access.requests + 2:
                    return gap("budget")
                item = MeaningQuestion.issue(access, goal.candidate, prepared)
                if not item or not item.approved(self.creation.confirm):
                    return gap("workspace_conditions")
                return item
            if not isinstance(pending, MeaningQuestion) or not pending.matches(prepared):
                return gap("meaning_changed")
            if not pending.approved(self.creation.confirm) or not bound() or not self._store.begin_read(claim, pending):
                return PropertyReport(access, "rejected")
        if pending:
            # 选择已重核原口径，改写已按新原话核准路径。两者都继承原任务的目标和进度。
            expected = WaitingTask(access, question.question, session.view.revision, pending.goal_id, 2, 5)
            run = EventRun._confirmed(expected, current)
        else:
            # 此处只登记。历史复核在每次 GET 重新绑定，不向执行访问借用展示权。
            run = EventRun(access, current=current, review=lambda _: None)
            expected = WaitingTask(access, question.question, session.view.revision, run.goal_id, 1, 2)
        run_id = await run._start_named(session, goal.purpose, intent, goal.mentions, prepared=prepared)
        if run_id != access.owner.run_id or not bound():
            return PropertyReport(access, "rejected")
        result = registered_result(run, expected, allow_waiting=False)
        if result.reason == "insufficient_evidence" and run.stop:
            if run.stop[0] == "definitions":
                return gap("rule_unavailable")
            if run.stop == ("graph", "unknown_null"):
                # 只说明比较缺了什么。规则没有授权把空值解释成未发生或超时。
                return gap("unknown_null")
        if result.record is None:
            return PropertyReport(access, result.reason)
        return _EventReport(access, result.reason, json.dumps(result.record, ensure_ascii=False, allow_nan=False))

    async def step(self) -> bool:
        """最多消费一条首问或答复。返回是否消费，任务终态以登记为准。取消不补派。"""
        item = await to_thread(self._admission._take)
        if item is None:
            return False
        claim, original = item
        access = claim.access
        permitted = True

        def current() -> bool:
            # 一旦发现过期或撤权，本次执行不能靠下一次许可恢复。
            nonlocal permitted
            if permitted:
                # 先收回许可，避免核权抛错后被外层转成普通停因时再次放行。
                permitted = False
                permitted = (
                    self._admission.authorize(access.owner) == access
                    and self._store.approved(access) and self._store.active(claim, parent_id)
                )
            return permitted

        try:
            observed = self._store.observe(claim)
        except (Exception, CancelledError):
            observed = None
        token = execution.set(observed)
        window = None
        try:
            question = EventQuestion.prepare(original, created_at=claim.created_at)
            command = self._store.command(claim)
            if command is None or question is None:
                self._store.finish(claim, PropertyReport(access, "rejected"))
                return True
            can_ask, pending, accepted, scope_grant, profile, principal, parent_id, deadline = command
            if self._interactive:
                # 工具发现、分页读取与下一轮提议共用同一单调截止点。进展和排查均可关闭。
                window = read_time_left.set(lambda: deadline - monotonic())
            if not current():
                self._store.finish(claim, PropertyReport(access, "rejected"))
                return True
            # 只识别完整首问。补答、改写、取证失败或模型提议均没有进入引导的通道。
            guides = self.creation.guides
            if pending is None and guides and (kind := guide_kind(question.question)) is not None:
                if guides.permitted(access, question, scope_grant, None) is True and current():
                    self._store.finish(claim, GuideReport(access, kind, question.as_of, scope_grant))
                else:
                    self._store.finish(claim, PropertyReport(access, "rejected"))
                return True
            rewriting = isinstance(pending, Restatement)
            selection = accepted if isinstance(accepted, RelatedSelection) else None
            if rewriting:
                if (
                    type(accepted) is not str or not pending.approved(self.creation.restate)
                    or pending.original != question.question or pending.as_of != question.as_of or not current()
                ):
                    self._store.finish(claim, PropertyReport(access, "rejected"))
                    return True
                question = RewrittenQuestion(accepted, question.context, question.as_of, pending.revision)
            elif pending:
                if accepted is False:
                    reason = "read_declined" if isinstance(pending.candidate, ReadRemainder) else "declined"
                    self._store.finish(claim, PropertyReport.gap(
                        access, question.as_of, reason, goal_id=pending.goal_id,
                    ))
                    return True
                if ((accepted is not True and selection is None)
                        or not pending.approved(self.creation.confirm) or not current()):
                    self._store.finish(claim, PropertyReport(access, "rejected"))
                    return True
            # 只在业务接续时复核直接父轮。父资格内部已检查本次领取，不能把组合后的回调传回父核验。
            followup = None
            if self._interactive and parent_id is not None:
                try:
                    parent = await capture_parent(
                        self.creation, principal, access.owner.session_id, parent_id, question.context, current=current,
                    )
                except PermissionError:
                    self._store.finish(claim, PropertyReport(access, "rejected"))
                    return True
                if parent:
                    followup = SessionRead(parent)
            eligible = followup.current if followup else current
            expected = deepcopy(question)
            if pending:
                # 旧协议重开时只认剩余请求数。新入口还须用已花费的次数检查当前总额是否收紧。
                allowance = pending if self._interactive else pending.remaining
                opening = self._resume(access, question, allowance)
            else:
                opening = self._visit(access, question)
            async with opening as visit:
                session, grant = visit.session, visit.grant
                task = session.view
                revision = task.revision
                prior = session.current
                filters = visit.filters

                def conditions() -> tuple:
                    return (
                        visit.intent, visit.review_cutoff, visit.confirmed, visit.max_pages,
                        grant.kinds, grant.max_mentions, grant.max_type_options, session.allow_trial,
                    )

                terms = deepcopy(conditions())
                allow_verdict = visit.allow_verdict
                allow_measure = visit.allow_measure
                allow_restatement = visit.allow_restatement
                names = visit.names

                def unchanged() -> bool:
                    # 委托退出时可以正常关闭连接，但不能篡改时点、替换任务或收回原词许可。
                    return (
                        visit.session is session and visit.grant is grant and visit.filters is filters
                        and isinstance(task, InitialTask) and task is session.view and grant.task is task
                        and task.access is session.access and task.task_id == access.owner.run_id and task.revision == revision
                        and task.authorization == access.authorization and task.question == expected.question
                        and task.access._application == access.owner.application
                        and task.access._ontology == access.owner.ontology
                        and grant.allow_question is True and question == expected
                        and (scope_grant is None or (
                            (scope_grant.same_terms(visit.intent)
                             if self._interactive or self.creation.value_policy or self.creation.path_policy
                             else scope_grant.matches(visit.intent))
                            and scope_grant.terms.review_cutoff == visit.review_cutoff
                            and scope_grant.terms.as_of == question.as_of and scope_grant.context == question.context
                        ))
                        and conditions() == terms and visit.allow_verdict is allow_verdict
                        and visit.allow_measure is allow_measure
                        and visit.allow_restatement is allow_restatement and visit.names is names
                    )

                def bound() -> bool:
                    # 打开新目录、提词及业务派发都经过 session.current。等待中撤权不能再恢复。
                    nonlocal permitted
                    if rewriting and permitted:
                        permitted = (
                            allow_restatement is not None and allow_restatement() is True
                            and pending.approved(self.creation.restate)
                            and (session.directory is None or (
                                session.access.release == pending.release and session.access.time_zone == pending.zone
                            ))
                        )
                    return eligible() and unchanged() and prior() is task

                # 让既有的读前、模型返回后与每个目标派发前的视图核对也检查启动资格。
                session.current = lambda: task if bound() else None
                try:
                    if not bound():
                        report = PropertyReport(access, "rejected")
                    else:
                        report = await self._execute(
                            visit, question, claim, bound, can_ask, pending, scope_grant, selection, profile, followup,
                        )
                        # 先有真实核验底稿，再进入登记前的原访问、范围和授权检查。提议或空查不能冒充核实。
                        if observed is not None and getattr(report, "reason", None) == "delivered":
                            try:
                                observed.publish("verify")
                            except (Exception, CancelledError):
                                observed.failed = True
                        if not bound():
                            report = PropertyReport(access, "rejected")
                finally:
                    session.current = prior
            if isinstance(report, (MeaningQuestion, Restatement)):
                approval = self.creation.restate if isinstance(report, Restatement) else self.creation.confirm
                if report.approved(approval):
                    # 与本次委托持有的原条件彻底分离，接续时按值比较。
                    report = deepcopy(report)
                else:
                    reason = "not_authorized" if isinstance(report, Restatement) else "workspace_conditions"
                    report = PropertyReport.gap(access, question.as_of, reason)
            if not eligible() or not unchanged():
                report = PropertyReport(access, "rejected")
            self._store.finish(claim, report)
        except ReadBudgetExhausted:
            self._store.finish(claim, PropertyReport.gap(access, question.as_of, "budget", goal_id=pending.goal_id))
        except CancelledError:
            try:
                self._store.cancelled(claim)
            except (Exception, CancelledError):
                pass
            raise
        except Exception:
            self._store.fail(claim)
        finally:
            if window is not None:
                read_time_left.reset(window)
            execution.reset(token)
        return True
