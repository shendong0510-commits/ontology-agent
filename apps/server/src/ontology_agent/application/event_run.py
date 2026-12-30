"""受控运行端在同一事件目标内接续原词、逐题补答和图内核验。只向调用者交回任务号。"""

from asyncio import CancelledError
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, Literal

from ontology_agent.adapters.platform import LookupPage
from ontology_agent.domain.event_window import (
    EventLink, EventPlantScope, EventReviewCutoff, WindowRule, event_instant, valid_plant_scope, valid_review,
)
from ontology_agent.domain.grounding import Mention

from .clarification import Clarification, QuestionGrant, begin_clarification
from .event_delivery import CurrentAccess, DeliveryAccess, EventDelivery, SourceCheck, SourceReview
from .event_mentions import EventMentions, EventPurpose, propose_event_mentions
from .first_lookup import FirstLookup, LookupInput
from .grounding import InitialTask
from .linked_event import check_event_range, prepare_linked_event
from .mention_proposals import MentionGrant, MentionInput, propose_mentions
from .published_event import EventIntent, IntentConditions, PublishedEvent
from .range_lookup import RangeInput, RangeSpec, range_conditions
from .run_reads import RunRecord, WaitingRun
from .semantic_roles import EventBatch, SemanticBinding, SemanticGrant, bind_semantics

if TYPE_CHECKING:
    from .waiting_event import WaitingTask, _Waiting, _WaitingIntent


@dataclass(frozen=True, repr=False)
class _Conditions:
    """只保留要在补答前逐项核对的条件。额度、回调和目录声明由下一次访问提供。"""

    word: Mention
    by: Literal["name", "code"] | None
    ranged: bool
    covered: bool
    start: str
    end: str
    actual: str
    grain: str
    rule: WindowRule
    as_of: str
    review_cutoff: EventReviewCutoff | None
    plant_scope: EventPlantScope | None


@dataclass(frozen=True, repr=False, kw_only=True)
class EventPlan:
    """受信运行端核准的查找和窗口口径。范围声明须用本次目录原件构造，关系只认本次签发。"""

    # 预标入口必须给出原词。按用途提议时由 G18 的本次核定填入，拒绝调用方覆盖。
    word: Mention | None = None
    start: str
    end: str
    actual: str
    grain: str
    rule: WindowRule
    as_of: str
    max_pages: int
    max_rows: int
    page_size: int | None = None
    by: Literal["name", "code"] | None = None
    covers: Callable[[LookupInput, LookupPage], bool] | None = None
    range_spec: Callable[[FirstLookup], RangeSpec] | None = None
    review_cutoff: EventReviewCutoff | None = None
    plant_scope: EventPlantScope | None = None

    def conditions(self) -> _Conditions | None:
        """跨访问只留原问题的条件值。额度与依赖本次访问的核权、目录回调均由运行端重新提供。"""
        scope = self.plant_scope
        # 布尔值和整数在 Python 中可能相等，位置和窗口端点的类型不能随补答改变。
        if (
            type(self.word) is not Mention or type(self.word.start) is not int or type(self.word.expansions) is not tuple
            or type(self.rule) is not WindowRule
            or not all(type(flag) is bool for flag in (
                self.rule.include_start, self.rule.include_end, self.rule.null_means_unseen,
            ))
            or not all(type(value) is str for value in (
                *self.word.terms, self.start, self.end, self.actual, self.grain,
                self.rule.source, self.rule.version, self.as_of,
            ))
            or self.by not in (None, "name", "code") or not valid_plant_scope(scope)
            or not valid_review(self.review_cutoff, event_instant(self.as_of))
        ):
            return None
        return _Conditions(
            self.word, self.by, self.range_spec is not None, self.covers is not None, self.start, self.end, self.actual,
            self.grain, self.rule, self.as_of, self.review_cutoff, scope,
        )

    def checked_range(self, session: FirstLookup) -> tuple[RangeSpec, tuple] | None:
        """每次访问仅构造一次。给首读保留当次原件，给等待登记保留纯值。"""
        if self.range_spec is None or self.covers is not None or self.by is not None or session.check():
            return None
        spec = self.range_spec(session)
        if (
            type(spec) is not RangeSpec or spec.as_of != self.as_of
            or spec.review_cutoff != self.review_cutoff or spec.plant_scope != self.plant_scope
        ):
            return None
        values = range_conditions(session, spec)
        return (spec, values) if values is not None else None


type _Model = Callable[[MentionInput], Awaitable[object]]
type _Grant = SemanticGrant | EventPurpose
_MAX_POSITION = 9007199254740991


def _end_reason(reason: str) -> str:
    """只能依据实际停止原因归类。末次成功请求用完余额、页数上限和图的 limited 都不证明超支。"""
    if reason in ("delivered", "cancelled"):
        return reason
    if reason in ("model_budget", "budget"):
        return "budget_exhausted"
    if reason in ("invalid_purpose", "not_authorized", "unauthenticated", "forbidden", "rejected"):
        return "rejected"
    if reason in (
        "failed", "model_error", "invalid_proposal", "protocol", "contract", "invalid_cursor",
        "data_unavailable", "unavailable", "invalidated", "registration_failed", "position_exhausted",
    ):
        return "failed"
    return "insufficient_evidence"


class EventRun:
    """每个已授权任务由运行服务唯一持有一个实例。进程内排他，读取方只取完整登记。"""

    def __init__(
        self, access: DeliveryAccess, *, current: CurrentAccess, review: Callable[[SourceCheck], SourceReview | None],
        version: int = 1, last_event_id: int = 1, display: Callable[[int], QuestionGrant | None] | None = None,
    ):
        if not all(isinstance(s, str) and s.strip() for s in (access.authorization, access.revision)):
            raise ValueError("缺少任务授权范围或代次")
        if (
            type(version) is not int or not 0 <= version <= _MAX_POSITION
            or type(last_event_id) is not int or not 0 <= last_event_id < _MAX_POSITION
        ):
            raise ValueError("命令版本或下一事件位置无效")
        self._access, self._current, self._display = access, current, display
        self._version, self._last_event_id = version, last_event_id
        self._delivery = EventDelivery(access.owner, current=self._authorized, review=review)
        self._record: RunRecord | WaitingRun | None = None
        self._conditions: _Conditions | IntentConditions | None = None
        self._range: tuple | None = None
        self._event: EventBatch | None = None
        self._lock = Lock()
        self._stage = "admission"
        self.stop: tuple[str, str] | None = None
        # 仅供执行器处理本次未消费的答复，不进入待答底稿。
        self.retryable: bool | None = None
        self._discarded = False

    @contextmanager
    def _waiting(self, task: WaitingTask):
        """与推进共用非阻塞锁。导出期间不消费答复，交出底稿前再次核对执行权。"""
        if not self._lock.acquire(blocking=False):
            raise ValueError
        try:
            record = self._record
            if (
                type(record) is not WaitingRun or record.delivery is not None or record.status != "waiting_input"
                or not record.read_only or record.owner != task.access.owner
                or self._access != task.access or not self._authorized()
                or self._version != record.version or record.version != task.version
                or self._last_event_id != record.last_event_id or record.last_event_id != task.last_event_id
                or self.goal_id != record.goal_id or record.goal_id != task.goal_id
                or self._event is None or type(self._conditions) not in (_Conditions, IntentConditions)
                or self._event.instance != self._conditions.word
            ):
                raise ValueError
            # 新入口的未消费停因只说明上次访问为何未受理，原题未推进，仍可按原值交接。
            if self.stop is not None and not (
                type(self._conditions) is IntentConditions and self.stop[0] == "clarification"
            ):
                raise ValueError
            roles = self._event.roles
            yield roles, self._conditions, self._range, record.pending._snapshot(task, roles)
            if not self._authorized():
                raise ValueError
        finally:
            self._lock.release()

    @classmethod
    def _resume(
        cls, saved: _Waiting | _WaitingIntent, *, current: CurrentAccess,
        review: Callable[[SourceCheck], SourceReview | None],
        display: Callable[[int], QuestionGrant | None],
    ) -> EventRun:
        """仅恢复已核实的静止登记。使用新锁和新核权入口，不重新发布题目或增加事件位置。"""
        task = saved.task
        run = cls(
            task.access, current=current, review=review, display=display,
            version=task.version, last_event_id=task.last_event_id,
        )
        run._delivery = EventDelivery._waiting_target(
            task.access.owner, task.goal_id, current=run._authorized, review=review,
        )
        run._event = EventBatch(saved.conditions.word, saved.roles)
        run._conditions = saved.conditions
        run._range = saved.scope if saved.version == 1 else None
        pending = Clarification._restore(task, saved.roles, saved.choices)
        run._record = WaitingRun(
            task.access.owner, task.version, task.last_event_id, task.goal_id, pending, run._question,
        )
        return run

    @property
    def goal_id(self) -> str:
        """交付前即可引用的目标号，读接口仍须按本次授权查看。"""
        return self._delivery.goal_id

    @property
    def waiting_as_of(self) -> str | None:
        """只从已登记的当前待答口径提供观察时点，恢复方不直接解析底稿字段。"""
        if isinstance(self._record, WaitingRun) and self._conditions is not None:
            return self._conditions.as_of
        return None

    def find(self, access: DeliveryAccess, run_id: str) -> RunRecord | WaitingRun | None:
        """供 RunReads 按当前读权查找。登记后换授权代次仍由交付层逐项复核可见性。"""
        if access.owner != self._access.owner or run_id != access.owner.run_id or self._current() != access:
            return None
        record = self._record
        if isinstance(record, WaitingRun) and record.version != record.pending.version:
            return None
        return record

    def _authorized(self) -> DeliveryAccess | None:
        """推进和登记只允许原授权代次。"""
        return self._access if self._current() == self._access else None

    def _question(self) -> QuestionGrant | None:
        """按运行端已受理的命令版本重新核权。展示许可既不能换人，也不能代替版本推进。"""
        if self._display is None or not self._authorized():
            return None
        grant = self._display(self._version)
        if grant and grant.access == self._access and grant.version == self._version:
            return grant
        return None

    def _matches(self, session: FirstLookup, grant: _Grant) -> bool:
        """阻止其他任务、应用或授权的输入占用这次推进机会。"""
        task, owner = session.view, self._access.owner
        return (
            isinstance(task, InitialTask) and grant.task is task and task.access is session.access
            and task.task_id == owner.run_id and task.authorization == self._access.authorization
            and (session.access._application, session.access._ontology) == (owner.application, owner.ontology)
            and session.current() is task and self._authorized() is not None
        )

    @contextmanager
    def _visit(self, session: FirstLookup):
        """把本次推进资格并入会话已有的实时核验。模型等待、定义补取和图派发后都可能已经撤权。"""
        current = session.current

        def checked():
            return current() if self._authorized() else None

        session.current = checked
        try:
            yield
        finally:
            if session.current is checked:
                session.current = current

    def _clarify(self, session: FirstLookup, result: EventMentions, plan: EventPlan | EventIntent) -> str:
        """仅在首问有多种解释时固定查找口径和原词。签发、核权回调与模型端口随访问释放。"""
        if isinstance(plan, EventIntent):
            terms = plan.terms()
            day = terms.business_date(session.access.time_zone)
            if day is None:
                return self._finish("invalid_day")
            self._conditions = IntentConditions(result.instance, terms, day)
        else:
            self._conditions = plan.conditions()
            if self._conditions is None:
                return self._finish("unverified")
        if isinstance(plan, EventPlan) and plan.range_spec is not None:
            checked = plan.checked_range(session)
            if checked is None:
                return self._finish("invalid_range")
            self._range = checked[1]
        pending = begin_clarification(session, result.binding, current=self._question)
        if pending is None:
            return self._finish("unverified")
        if result.instance is not None:
            self._event = EventBatch(result.instance, result.binding.roles)
        return self._wait(pending)

    def _wait(self, pending: Clarification) -> str:
        """登记本题时访问已作废。同一目标只投影待答项，不附上空的交付登记。"""
        # 必须给答复留出一个有效版本和下一次公布位置，否则会发出永远无法受理的题。
        if self._version == _MAX_POSITION or self._last_event_id + 1 == _MAX_POSITION:
            self._stage = "clarification"
            return self._finish("position_exhausted")
        owner = self._access.owner
        self._last_event_id += 1
        self._record = WaitingRun(owner, self._version, self._last_event_id, self.goal_id, pending, self._question)
        return owner.run_id

    def _finish(self, reason: str, *, published: bool = False) -> str:
        """一次公布版本、位置与结束原因，调用方不能拼接停因或直接取得登记原件。"""
        owner = self._access.owner
        if reason in ("stale", "registration_failed") and not self._authorized():
            reason = "not_authorized"
        self.stop = self._stage, reason
        self._last_event_id += 1
        end = _end_reason(reason)
        if published and (reason in (
            "conflict", "state_conflict", "stale", "timeout", "disconnected", "http_error", "data_not_ready",
            "busy", "snapshot_expired",
        ) or reason == "rejected" and self.retryable is True):
            end = "failed"
        self._record = RunRecord(owner, self._version, self._last_event_id, end, self._delivery)
        return owner.run_id

    def _unconsumed(self, reason: str, retryable: bool | None = None) -> None:
        """未消费不改题目和位置。连接失效不代表任务撤权，二者分别交给执行器处理。"""
        if reason == "stale" and not self._authorized():
            reason = "not_authorized"
        self.stop, self.retryable = ("clarification", reason), retryable

    async def _answer_binding(
        self, session: FirstLookup, grant: _Grant, plan: EventPlan | EventIntent, pending: Clarification,
        reply: tuple[str, dict], published: PublishedEvent | None,
    ) -> tuple[SemanticBinding, RangeSpec | None]:
        """重核原条件。已选字段的范围只构造一次，尚未选字段时核对原业务日并等待末题签发。"""
        approval, check_use = grant, None
        if isinstance(grant, EventPurpose):
            roles = self._event.roles
            approval = SemanticGrant(session.view, roles, grant.allowed)
            check_use = partial(grant.check, session.view, roles.purpose, roles.source)
        spec = None

        def check_scope() -> bool:
            nonlocal spec
            if published:
                return plan.business_date(session.access.time_zone) == self._conditions.business_date
            checked = plan.checked_range(session)
            if checked is None:
                return False
            spec, values = checked
            return values == self._range

        result = await pending.answer(
            session, approval, *reply, current=self._question, check_use=check_use,
            check_scope=check_scope if published or plan.range_spec is not None else None, _published=published,
        )
        return result, spec

    async def start(
        self, session: FirstLookup, mentions: MentionGrant, model: _Model, grant: _Grant, plan: EventPlan | EventIntent,
    ) -> str | None:
        """EventIntent 只与 EventPurpose 配合，从原话提议三个角色。预填计划仍可使用预标入口。"""
        if mentions.task is not session.view:
            return None
        return await self._advance(session, grant, plan, proposal=(mentions, model))

    @classmethod
    def _confirmed(cls, task: WaitingTask, current: CurrentAccess) -> EventRun:
        """只在原选择已经重核且登记派发后建立。继承原目标，展示仍由后续的新委托复核。"""
        run = cls(
            task.access, current=current, review=lambda _: None,
            version=task.version, last_event_id=task.last_event_id - 1,
        )
        run._delivery = EventDelivery._waiting_target(
            task.access.owner, task.goal_id, current=run._authorized, review=lambda _: None,
        )
        return run

    async def _start_named(
        self, session: FirstLookup, grant: EventPurpose, plan: EventIntent, result: EventMentions,
        *, prepared: PublishedEvent | None = None,
    ) -> str | None:
        """共同入口只交回本次已唯一核定的实例和两端。不得再次提议或凭规则名代替绑定。"""
        binding = result.binding
        batch = session._proposal[0] if session._proposal else None
        if (
            type(batch) is not EventBatch or batch.focus is None or result.instance is not batch.instance
            or batch.roles is not binding.roles or binding.reason != "bound" or not session.owns_binding(binding)
            or grant.check(session.view, binding.roles.purpose, binding.roles.source)
        ):
            return None
        if prepared is not None and (
            prepared.session is not session or prepared.purpose is not grant or prepared.intent is not plan
            or prepared.word is not result.instance or not prepared.window
            or (window := prepared.window.current()) is None or window.binding is not binding
        ):
            return None
        return await self._advance(session, grant, plan, named=result, prepared=prepared)

    async def answer(
        self, session: FirstLookup, grant: _Grant, question_id: str, answer: dict, plan: EventPlan | EventIntent,
        *, before_read: Callable[[], Awaitable[bool]] | None = None,
    ) -> str | None:
        """持久执行器已登记收到答复，须由它在同一访问确认读前决定。未确认时丢弃本次恢复的实例。"""
        return await self._advance(session, grant, plan, reply=(question_id, answer), before_read=before_read)

    async def _advance(
        self, session: FirstLookup, grant: _Grant, plan: EventPlan | EventIntent, *,
        proposal: tuple[MentionGrant, _Model] | None = None, reply: tuple[str, dict] | None = None,
        before_read: Callable[[], Awaitable[bool]] | None = None,
        named: EventMentions | None = None, prepared: PublishedEvent | None = None,
    ) -> str | None:
        """首问和答复共用同一推进权。补答受理的分界只看原登记的命令版本。"""
        if not self._lock.acquire(blocking=False):
            return None
        admitted = False
        deciding = False
        intent = type(plan) is EventIntent
        published = None
        resuming = reply is not None and isinstance(self._record, WaitingRun) and isinstance(
            self._conditions, IntentConditions,
        )
        try:
            event = isinstance(grant, EventPurpose)
            if self._discarded or not self._matches(session, grant):
                if resuming:
                    self._unconsumed("stale")
                return None
            if resuming:
                self.stop, self.retryable = None, None
                if not intent or not event:
                    self._unconsumed("stale")
                    return None
            if event != (intent or plan.word is None):
                return None
            with self._visit(session):
                record = self._record
                if isinstance(record, WaitingRun) and event != (self._event is not None):
                    return None
                spec = None
                if proposal is not None or named is not None:
                    if record is not None:
                        return record.owner.run_id
                    admitted = True
                    # 等待补答前就固定口径。精确查找的额外核权不能用来申请回看或限定单厂。
                    if intent:
                        if stop := plan.error():
                            return self._finish(stop)
                    elif (plan.review_cutoff is not None or plan.plant_scope is not None) and (
                        plan.range_spec is None or plan.covers is not None or plan.by is not None
                        or not valid_plant_scope(plan.plant_scope)
                        or not valid_review(plan.review_cutoff, event_instant(plan.as_of))
                    ):
                        return self._finish("invalid_range")
                    result = named if named is not None else await self._bind(session, grant, *proposal)
                    binding = result.binding
                    if result.instance is not None and not intent:
                        plan = replace(plan, word=result.instance)
                    if binding.reason == "clarify":
                        return self._clarify(session, result, plan)
                    if intent and binding.reason == "bound":
                        self._stage = "definitions"
                        # 用户确认前后的访问相互独立。刚重核过的本次签发直接交接，不再读一次定义。
                        published = prepared or PublishedEvent(session, grant, plan, result.instance)
                        stop = published.check() if prepared else await published.prepare(binding)
                        if stop:
                            self.retryable = published.retryable
                            return self._finish(stop, published=True)
                else:
                    if not isinstance(record, WaitingRun) or intent != resuming:
                        return None
                    if intent:
                        if (
                            plan.error() or plan.terms() != self._conditions.terms
                            or self._event.instance != self._conditions.word
                        ):
                            self._unconsumed("stale")
                            return None
                        published = PublishedEvent(session, grant, plan, self._event.instance)
                    else:
                        if event:
                            plan = replace(plan, word=self._event.instance)
                        if plan.conditions() != self._conditions:
                            return None
                    pending = record.pending
                    binding, spec = await self._answer_binding(session, grant, plan, pending, reply, published)
                    if pending.version == record.version:
                        if intent:
                            self._unconsumed(*(session.definition_failure or (binding.reason, published.retryable)))
                        elif before_read is not None:
                            # 只给本次持久执行器区分暂时不可用、明确失权与原条件失效。
                            self.stop = "clarification", binding.reason
                        return None
                    # 在下一个等待点之前撤下旧题。此后同一份答复绝不能再消费一次。
                    admitted = True
                    self._stage = "clarification"
                    self._version = pending.version
                    self._record = None
                    if before_read is not None:
                        self._last_event_id += 1  # 收到答复的进度已在外部提交。
                    if binding.reason == "clarify":
                        return self._wait(pending)
                if binding.reason != "bound":
                    reason = binding.reason
                    if intent and session.definition_failure:
                        reason, self.retryable = session.definition_failure
                    return self._finish(reason, published=intent)
                if published:
                    # 只有同一访问的两份签发仍有效，才可能确认一次完整计划。
                    origin, window = published.identifier.current(), published.window.current()
                    if not origin or not window:
                        return self._finish("stale", published=True)
                    plan = EventPlan(
                        word=origin.word, as_of=window.as_of, grain=published.grain, rule=window.rule,
                        start=window.start, end=window.end, actual=window.actual, plant_scope=origin.plant_scope,
                        review_cutoff=origin.spec.review_cutoff, max_pages=plan.max_pages, max_rows=plan.max_rows,
                        page_size=plan.page_size, range_spec=published.range_spec,
                    )
                if before_read is not None:
                    deciding = True
                    if await before_read() is not True:
                        return None
                    deciding = False
                    self._last_event_id += 1
                reason = await self._read(session, binding, plan, spec, published)
                # 首读交接时覆盖检查也可能撤权。底层只知道原件失效，停因由持有用途许可的运行端复核。
                if event and reason != "delivered":
                    denial = grant.check(session.view, binding.roles.purpose, binding.roles.source)
                    if denial in ("not_authorized", "invalid_purpose"):
                        reason = denial
                return self._finish(reason, published=intent)
        except CancelledError:
            if admitted and not deciding:
                self._finish("cancelled")
            raise
        except Exception:
            if resuming and not admitted:
                self.stop = "clarification", "failed"
            if deciding or (before_read is not None and not admitted):
                # 派发提交未知不能按执行失败覆写。重核期的授权故障由持久执行器独立处理。
                raise
            # 外部服务异常可能含原件。只登记阶段和固定分类，不能靠重入再发起读取。
            return self._finish("failed") if admitted else None
        finally:
            if deciding:
                # 派发确认结果不明时不得重新启动这个已撤题的实例，也不能推断已经查过对象。
                self._discarded = True
            if deciding or (resuming and not admitted) or (intent and admitted and session.query is None):
                session.access.invalidate()
            self._lock.release()

    async def _bind(
        self, session: FirstLookup, grant: _Grant, mentions: MentionGrant, model: _Model,
    ) -> EventMentions:
        """只在首次推进提议原词，补答沿原登记重核整组含义。"""
        if isinstance(grant, EventPurpose):
            self._stage = "proposal"
            return await propose_event_mentions(session, mentions, grant, model)
        if grant.allowed is not True:
            return EventMentions(SemanticBinding("not_authorized"))
        self._stage = "proposal"
        batch = await propose_mentions(session, mentions, model)
        if batch.reason != "checked":
            return EventMentions(SemanticBinding(batch.reason))
        self._stage = "binding"
        return EventMentions(await bind_semantics(session, batch, grant))

    async def _read(
        self, session: FirstLookup, binding: SemanticBinding, plan: EventPlan, spec: RangeSpec | None,
        published: PublishedEvent | None,
    ) -> str:
        """范围首读前后沿用同一条签发关系。原图核准和交付登记各自成功才能交付。"""
        self._stage = "lookup"
        if published and (stop := published.check()):
            return stop
        if binding.target is None or binding.link is None or plan.word is None:
            return "incomplete"
        if (plan.range_spec is None) == (plan.covers is None):
            return "unverified"
        path, = binding.link.candidates
        link = EventLink(
            path.link.ref, path.direction, path.api_name, path.target.ref, plan.start, plan.end, plan.actual, plan.grain,
        )
        limits = dict(max_pages=plan.max_pages, max_rows=plan.max_rows, page_size=plan.page_size)
        if plan.range_spec is None:
            result = await session.lookup(binding.start, plan.word, by=plan.by, **limits)
        else:
            # 预填计划的补答已核过范围。按发布定义生成的计划只交回已核定原件。
            if spec is None:
                spec = plan.range_spec(session)
            if not isinstance(spec, RangeSpec) or spec.as_of != plan.as_of or plan.by is not None:
                return "invalid_range"

            async def preflight(query: RangeInput) -> str | None:
                """保留原首读核验。最后一次定义等待后仍需持有原来的两份绑定。"""
                stop = await check_event_range(session, binding.target, link, plan.rule, binding.link, query)
                return stop or (published.check() if published else None)

            result = await session.range_lookup(
                binding.start, plan.word, spec, review_cutoff=plan.review_cutoff, plant_scope=plan.plant_scope,
                preflight=preflight, **limits,
            )
        if result not in ("exact", "range"):
            return result

        self._stage = "prepare"
        run = await prepare_linked_event(
            session, binding.target, link, plan.rule, as_of=plan.as_of,
            covers=plan.covers, selected_link=binding.link, review_cutoff=plan.review_cutoff,
            plant_scope=plan.plant_scope, **limits,
        )
        if isinstance(run, str):
            return run

        self._stage = "graph"
        status = (await run.ainvoke())["status"]
        if status != "answered":
            return run.stop or status
        self._stage = "delivery"
        return "delivered" if self._delivery.register(run) else "registration_failed"
