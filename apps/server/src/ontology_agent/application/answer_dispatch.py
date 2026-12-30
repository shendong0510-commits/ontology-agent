"""一次领取一份待核答复。新访问内复核原题，只有派发决定已提交才允许继续读对象。"""

from asyncio import to_thread
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol

from .clarification import QuestionGrant
from .event_delivery import DeliveryAccess, DeliveryOwner, SourceCheck, SourceReview
from .event_mentions import EventPurpose
from .event_result import EventQuestion, EventResult, _DENIED, _FAILED, _INVALID, registered_result, visit_check
from .event_run import EventPlan
from .first_lookup import FirstLookup
from .published_event import EventIntent
from .run_creation import StoredRun
from .run_reads import ReadUnavailable
from .waiting_event import restore_waiting_event


@dataclass(frozen=True, repr=False)
class AnswerVisit:
    """宿主重建原用途、口径和访问。没有模型入口，也不接收旧访问的签发物。"""

    session: FirstLookup
    purpose: EventPurpose
    plan: EventPlan | EventIntent
    context: Mapping[str, str]


@dataclass(frozen=True, repr=False)
class AnswerClaim:
    """只供运行端持有。run 对应原题展示时的登记，收到命令的公开事件另占下一位置。"""

    run: StoredRun
    question_id: str
    answer: dict
    attempt: int
    holder: str


def answer_consumed(result: EventResult, *, dispatched: bool) -> bool:
    """派发已消费。派发前只认核准的新题或原目标空登记，不能按剩余额度推断已采用答复。"""
    return dispatched or result.reason in ("waiting_input", "insufficient_evidence", "budget_exhausted")


class AnswerWork(Protocol):
    """存储方法各自结束短事务，提交结果不明必须抛出异常。"""

    def claim(self) -> AnswerClaim | None:
        """仅领取未派发且仍有重核机会的答复。"""
        ...

    def dispatch(self, claim: AnswerClaim) -> bool:
        """消费答复并公开读前进度。只有本次刚提交成功才能返回 True。"""
        ...

    def finish(self, claim: AnswerClaim, result: EventResult, *, dispatched: bool, consumed: bool) -> bool:
        """发布下一题、未派发的空结论、读后结果或停因。迟到写回无效。"""
        ...


@dataclass(frozen=True, repr=False)
class AnswerDispatch:
    """显式处理一项。返回是否完成写回。暂不可用留给到期重领，派发后失联只能清理。"""

    store: AnswerWork
    authorize: Callable[[DeliveryOwner], DeliveryAccess | None]
    visit: Callable[[DeliveryAccess, EventQuestion], AbstractAsyncContextManager[AnswerVisit]]
    review: Callable[[SourceCheck], SourceReview | None]
    display: Callable[[DeliveryAccess, int], QuestionGrant | None]

    async def step(self) -> bool:
        claim = await to_thread(self.store.claim)
        if claim is None:
            return False
        return await _Attempt(self, claim).execute()


@dataclass(repr=False)
class _Attempt:
    """一次领取独享的核权与提交状态。不可把本次访问的签发物转给另一位持有人。"""

    worker: AnswerDispatch
    claim: AnswerClaim
    denied: bool = False
    deciding: bool = False
    dispatched: bool = False

    def current(self) -> DeliveryAccess | None:
        """原许可失效后锁定拒绝，即使随后换回旧身份也不能继续。"""
        access = self.claim.run.access
        if not self.denied:
            self.denied = self.worker.authorize(access.owner) != access
        return None if self.denied else access

    async def before_read(self, check: Callable[[], EventResult | None]) -> bool:
        """回执丢失或持有权已过期时保留 deciding，禁止继续读取和按失败补写。"""
        if self.current() is None or check():
            return False
        self.deciding = True
        if await to_thread(self.worker.store.dispatch, self.claim) is not True:
            return False
        self.deciding = False
        self.dispatched = True
        # 等待提交期间用途或输入也可能变化。已消费的版本保留，但不再进入对象读取。
        return self.current() is not None and check() is None

    async def advance(self) -> EventResult:
        """沿原登记恢复并执行。下一题及核定后的明确缺口直接公布，不产生读前决定。"""
        stored = self.claim.run
        if self.current() is None:
            return _DENIED
        task = stored.waiting_task()
        try:
            run = restore_waiting_event(
                stored.waiting_record, expected=task, current=self.current, review=self.worker.review,
                display=lambda version: self.worker.display(task.access, version),
            )
        except ValueError:
            # 新版底稿恢复时还会核权。明确拒绝由写回前的 current 决定。
            return _INVALID
        question = EventQuestion.prepare(stored.original, waiting=run)
        if question is None:
            return _INVALID
        as_of = question.as_of
        async with self.worker.visit(task.access, question) as visit:
            check = visit_check(visit, task.access, stored.original, as_of)
            if visit.session.view.revision != task.revision:
                return _INVALID
            if failure := check():
                return failure
            run_id = await run.answer(
                visit.session, visit.purpose, self.claim.question_id, self.claim.answer, visit.plan,
                before_read=partial(self.before_read, check),
            )
            result = _INVALID
            if run_id == task.access.owner.run_id:
                expected = replace(
                    task, version=task.version + 1, last_event_id=task.last_event_id + (3 if self.dispatched else 2),
                )
                result = registered_result(run, expected, allow_waiting=not self.dispatched)
        if failure := check():
            return failure
        if run_id is not None or self.deciding:
            return result
        # 未核定选择时没有可发布的业务登记。连接失效本身不能证明任务撤权。
        reason = run.stop[1] if run.stop else None
        if self.current() is None or reason in ("not_authorized", "unauthenticated", "forbidden", "invalid_purpose"):
            return _DENIED
        # 新入口核对规则时，原件被改写也会报 unavailable。没有临时故障依据时不能换访问重试。
        if reason == "unavailable" and isinstance(visit.plan, EventIntent) and run.retryable is not True:
            return _INVALID
        if (reason in ("rejected", "invalidated") and run.retryable is True) or reason in (
            "unavailable", "timeout", "disconnected", "http_error", "data_not_ready", "data_unavailable", "busy",
        ):
            raise ReadUnavailable
        return _DENIED if reason == "rejected" else _INVALID

    async def execute(self) -> bool:
        """未确认提交、授权不可用和外部取消均不得当作执行失败另写一次。"""
        try:
            result = await self.advance()
            if self.deciding:
                return False
            if self.current() is None:
                result = _DENIED
        except (ReadUnavailable, OSError):
            if self.deciding or self.dispatched:
                raise
            return False
        except Exception:
            if self.deciding:
                raise
            result = _FAILED
        consumed = answer_consumed(result, dispatched=self.dispatched)
        return await to_thread(
            self.worker.store.finish, self.claim, result, dispatched=self.dispatched, consumed=consumed,
        )
