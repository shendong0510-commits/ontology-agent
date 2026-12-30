"""在已消费的首问上等待一次原词事件执行。只接受这次执行实际登记的目标、底稿与停因。"""

from asyncio import to_thread
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from ontology_agent.domain.event_window import event_instant

from .clarification import QuestionGrant
from .event_delivery import CurrentAccess, DeliveryAccess, SourceCheck, SourceReview
from .event_mentions import EventPurpose
from .event_record import export_event_record
from .event_run import EventPlan, EventRun
from .first_lookup import FirstLookup
from .mention_proposals import MentionGrant, MentionInput
from .published_event import EventIntent
from .run_creation import FirstQuestion
from .run_reads import ReadUnavailable, RunRecord, WaitingRun
from .start_dispatch import StartAdmission, StartClaim, StartStore
from .waiting_event import WaitingTask, export_waiting_event

if TYPE_CHECKING:
    from .answer_dispatch import AnswerVisit


@dataclass(frozen=True, repr=False)
class EventQuestion(FirstQuestion):
    """只交给执行宿主的输入。观察时点不并入原条件，首问查重和写回始终使用原命令。"""

    as_of: str

    @classmethod
    def prepare(
        cls, original: FirstQuestion, *, created_at: datetime | None = None, waiting: EventRun | None = None,
    ) -> EventQuestion | None:
        """首问缺省时才采用受理时刻。补答沿用已核验的原计划，含过去未传显式条件的任务。"""
        if waiting is not None:
            observed = waiting.waiting_as_of
        elif "asOf" in original.context:
            observed = original.context["asOf"]
        elif isinstance(created_at, datetime) and created_at.utcoffset() is not None:
            observed = created_at.astimezone(UTC).isoformat()
        else:
            return None
        if event_instant(observed) is None or original.context.get("asOf", observed) != observed:
            return None
        return cls(original.question, original.context.copy(), observed)

    def business_date(self, session: FirstLookup) -> str | None:
        """仅在声明需要观察日时使用。目录未就绪或业务时区缺失时，不能借用 UTC 日期。"""
        if session.directory is None or session.check() or session.view.question != self.question:
            return None
        zone = session.directory_zone(session.view.zone)
        observed = event_instant(self.as_of)
        if zone is None or observed is None:
            return None
        try:
            return observed.astimezone(zone).date().isoformat()
        except OverflowError:
            return None


@dataclass(frozen=True, repr=False)
class EventVisit:
    """由受信宿主为本次访问装配。context 列出实际采用的条件，退出访问时由宿主释放资源。"""

    session: FirstLookup
    mentions: MentionGrant
    model: Callable[[MentionInput], Awaitable[object]]
    purpose: EventPurpose
    plan: EventPlan | EventIntent
    review: Callable[[SourceCheck], SourceReview | None]
    context: Mapping[str, str]
    display: Callable[[int], QuestionGrant | None] | None = None


@dataclass(frozen=True, repr=False)
class EventResult:
    """运行端内部的一次发布。待答底稿须另带任务预期，失败和拒绝只写固定分类。"""

    reason: str
    record: dict | None = None
    failure: str | None = None
    waiting: WaitingTask | None = None


class EventStore(StartStore, Protocol):
    """等待或结束只能使用仍持有这次启动资格的原任务。"""

    def finish(self, claim: StartClaim, question: FirstQuestion, result: EventResult) -> bool:
        """同时提交待办、任务、底稿与事件。迟到返回 False，提交未知向上抛出。"""
        ...


_INVALID = EventResult("failed", failure="invalid_registration")
_DENIED = EventResult("rejected", failure="permission_denied")
_FAILED = EventResult("failed", failure="execution_error")


def visit_check(
    visit: EventVisit | AnswerVisit, access: DeliveryAccess, original: FirstQuestion, as_of: str,
) -> Callable[[], EventResult | None]:
    """固定本次访问的任务、用途与输入。等待时连接会正常作废，退出后只复核原件和条件。"""
    task, plan, grant = visit.session.view, visit.plan, visit.purpose
    if type(grant) is not EventPurpose or type(plan) not in (EventPlan, EventIntent):
        return lambda: _INVALID
    purpose, source, revision = grant.purpose, grant.source, task.revision
    # 纯条件入口尚无字段计划。预填入口仍须由本次提议或原题提供实例词。
    if isinstance(plan, EventPlan) and plan.word is not None:
        return lambda: _INVALID
    conditions = plan.terms() if isinstance(plan, EventIntent) else plan

    def check() -> EventResult | None:
        if (
            visit.session.view is not task or task.task_id != access.owner.run_id or task.revision != revision
            or task.access is not visit.session.access or task.authorization != access.authorization
            or task.question != original.question or visit.context != original.context
            or visit.purpose is not grant or visit.plan is not plan or plan.as_of != as_of
            or isinstance(plan, EventIntent) and plan.terms() != conditions
        ):
            return _INVALID
        if reason := grant.check(task, purpose, source):
            return _INVALID if reason == "stale" else _DENIED
        return None

    return check


def registered_result(run: EventRun, expected: WaitingTask, *, allow_waiting: bool) -> EventResult:
    """首问和补答只发布原任务、目标与预期进度下的实际登记，不接收调用方拼装的结果。"""
    access = expected.access
    owner = access.owner
    record = run.find(access, owner.run_id)
    if isinstance(record, WaitingRun):
        if not allow_waiting:
            return EventResult("failed", failure="unsupported_wait")
        if expected.last_event_id > 9007199254740988:
            return _INVALID
        try:
            body = export_waiting_event(run, expected=expected)
        except ValueError:
            return _INVALID
        if record.pending.question(current=record.current) is None:
            return _DENIED
        return EventResult("waiting_input", body, waiting=expected)
    if (
        type(record) is not RunRecord or record.owner != owner or record.read_only is not True
        or record.status != "ended" or type(record.version) is not int or record.version != expected.version
        or type(record.last_event_id) is not int or record.last_event_id != expected.last_event_id
        or record.delivery.goal_id != expected.goal_id
    ):
        return _INVALID
    if record.end_reason == "rejected":
        return _DENIED
    if record.end_reason == "failed":
        return _FAILED
    try:
        body = export_event_record(
            record.delivery, owner=owner, authorization=access.authorization, end_reason=record.end_reason,
        )
    except ValueError:
        return _INVALID
    return EventResult(record.end_reason, body)


@dataclass(frozen=True, repr=False)
class EventDispatch(StartAdmission):
    """运行端自己创建任务并等待推进。只有显式装配等待能力才保存待答登记。"""

    store: EventStore
    visit: Callable[[DeliveryAccess, EventQuestion], AbstractAsyncContextManager[EventVisit]]
    allow_waiting: bool = False

    async def _advance(self, claim: StartClaim, question: FirstQuestion, current: CurrentAccess) -> EventResult:
        """推进前记住原目标。任务号仅供定位，交付内容须来自同一目标的实际登记。"""
        access = claim.access
        owner = access.owner
        prepared = EventQuestion.prepare(question, created_at=claim.created_at)
        if prepared is None:
            return _INVALID
        as_of = prepared.as_of
        async with self.visit(access, prepared) as visit:
            check = visit_check(visit, access, question, as_of)
            if failure := check():
                return failure
            # 图可能把授权异常归入普通停因。展示服务明确不可用时仍须向调用方报告。
            unavailable = False

            def display(version: int) -> QuestionGrant | None:
                nonlocal unavailable
                try:
                    return visit.display(version)
                except (OSError, ReadUnavailable) as exc:
                    unavailable = True
                    raise ReadUnavailable from exc

            show = display if self.allow_waiting and visit.display is not None else visit.display
            run = EventRun(access, current=current, review=visit.review, display=show)
            goal = run.goal_id
            revision = visit.session.view.revision
            run_id = await run.start(visit.session, visit.mentions, visit.model, visit.purpose, visit.plan)
            if unavailable:
                raise ReadUnavailable
            if run_id != owner.run_id:
                return _INVALID
            expected = WaitingTask(access, question.question, revision, goal, 1, 2)
            result = registered_result(run, expected, allow_waiting=self.allow_waiting)
        # 直接结束也要复核，不能让执行途中替换的时点进入交付底稿。
        return check() or result

    async def step(self) -> bool:
        """最多执行一项。返回是否已消费启动资格，最终进度以原任务为准。取消和提交不明向上传播。"""
        item = await to_thread(self._take)
        if item is None:
            return False
        claim, question = item
        denied = unavailable = False

        def current() -> DeliveryAccess | None:
            # 图和登记可能把核权异常收成普通停因。保留首次失权或超时，不能靠下一次成功回查抹掉。
            nonlocal denied, unavailable
            if unavailable:
                raise ReadUnavailable
            if not denied:
                try:
                    denied = self.authorize(claim.access.owner) != claim.access
                except (OSError, ReadUnavailable) as exc:
                    unavailable = True
                    raise ReadUnavailable from exc
            return None if denied else claim.access

        try:
            result = await self._advance(claim, question, current)
        except ReadUnavailable:
            raise
        except Exception:
            result = _FAILED
        if current() is None:
            result = _DENIED
        # 写回失败或提交回执丢失都只能查原记录，不能按执行失败再写一次。
        await to_thread(self.store.finish, claim, question, result)
        return True
