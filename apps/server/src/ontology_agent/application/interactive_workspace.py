"""把隔离演练的只读操作接入现有工作台。每次领取重开目录，图中不保存问题、提议或业务结果。"""

from asyncio import CancelledError, current_task, sleep, timeout
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from random import uniform
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from ontology_agent.adapters.models.read_responses import ReadDispatch, ReadOutputLimit, TemporaryReadFailure, read_dispatch
from ontology_agent.adapters.models.read_tools import ReadCall, ReadPacket
from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.adapters.platform.discovery import read_time_left
from ontology_agent.agent.graph.routing import Progress, ReadCycle, build_read_graph
from ontology_agent.domain.selection import DefinitionRef
from ontology_agent.ports.mentions import ModelBudgetExceeded

from .derive_facts import Derivations
from .event_delivery import DeliveryAccess
from .event_result import EventQuestion
from .filtered_property import _digest
from .first_lookup import FirstLookup
from .group_review import GroupReport, directory_signature
from .measure_goals import MeasureCatalog, _preview_catalog
from .object_sets import ObjectSets
from .property_delivery import PropertyReport
from .read_catalog import ReadCatalog
from .run_creation import RunCreation
from .session_read import SessionRead
from .set_scope import ColumnPolicy
from .workspace_confirmation import MeaningQuestion, MeasurePrompt, ReadRemainder, RelatedSelection
from .workspace_profiles import WorkspaceProfile, WorkspaceProfiles
from .workspace_progress import observing_backoff, observing_reads
from .workspace_restatement import Restatement, WorkspaceGrant
from .workspace_scope import ScopeGrant

if TYPE_CHECKING:
    from .property_workspace import PropertyVisit


@dataclass(frozen=True, repr=False)
class InteractiveReads:
    """仅供隔离演练。每次重试都占用任务模型次数，严格核账或回放可设 retries=0。"""

    propose: Callable[[DeliveryAccess, ReadPacket], Awaitable[tuple[ReadCall, ...]]]
    catalog: Callable[[Mapping[CatalogRef, dict], MeasureCatalog], ReadCatalog]
    allow_column: ColumnPolicy | None = None
    retries: int = 1
    profiles: WorkspaceProfiles | None = None

    def __post_init__(self) -> None:
        if not callable(self.propose) or not callable(self.catalog) or (
            self.allow_column is not None and not callable(self.allow_column)
        ):
            raise ValueError("交互式只读访问配置不完整")
        if type(self.retries) is not int or not 0 <= self.retries <= 2:
            raise ValueError("只读模型重试次数须为 0、1 或 2")
        if self.profiles is not None and type(self.profiles) is not WorkspaceProfiles:
            raise ValueError("只读模型组合装配无效")


def _selection(
    pending: MeaningQuestion, selection: RelatedSelection | None, book: ReadCatalog, basis: tuple,
    sets: ObjectSets, visit: PropertyVisit,
) -> DefinitionRef | None:
    """原题中的选项号和标签必须同时成立。只从原题取稳定引用，不能按新目录顺序解释选择。"""
    from .interactive_execution import competitors

    prompt = pending.prompt
    if (
        not isinstance(prompt, MeasurePrompt) or not selection or selection.question_id != pending.question_id
        or pending.basis != basis or len(prompt.display) != len(prompt.labels)
        or dict(pending.choices).get(selection.choice_id) != selection.label
        or selection.label not in prompt.labels
    ):
        return None
    # 同一发布也可能失去一列或一条关系的授权。必须用新委托重建整组选择，不能只看选中的一项。
    current = competitors(
        sets, book, prompt.display, allow_measure=visit.allow_measure, allow_verdict=visit.allow_verdict,
    )
    if len(current) != len(prompt.display) or dict(current) != dict(zip(prompt.display, prompt.labels, strict=True)):
        return None
    return prompt.display[prompt.labels.index(selection.label)]


async def investigate(
    proposals: InteractiveReads, visit: PropertyVisit, access: DeliveryAccess, question: EventQuestion,
    service: RunCreation, scope: ScopeGrant | None, can_ask: bool, pending: MeaningQuestion | Restatement | None,
    selection: RelatedSelection | None, *, bound: Callable[[], bool], begin: Callable[[], bool],
    profile: WorkspaceProfile | None = None, followup: SessionRead | None = None,
) -> GroupReport | PropertyReport | MeaningQuestion:
    """在同一领取内根据核过的结果继续查证。挂起只存竞争项与余量，补答从空工作集重新开始。"""
    from .interactive_execution import Investigation

    session, grant, intent = visit.session, visit.grant, visit.intent
    goal = pending.goal_id if pending else token_urlsafe(16)

    def gap(reason: str) -> PropertyReport:
        return PropertyReport.gap(access, question.as_of, reason, goal_id=goal)

    if (proposals.profiles is None) != (profile is None):
        return gap("not_authorized")
    if (
        not isinstance(session, FirstLookup) or not isinstance(grant, WorkspaceGrant)
        or not scope or not scope.same_terms(intent) or scope.context != question.context
        or intent.as_of != question.as_of or intent.review_cutoff != visit.review_cutoff
        or not service.historical or not service.measure_visit or not bound()
    ):
        return gap("unscoped")
    sdk = session.access
    history = service.historical.max_requests
    used = 0
    if pending:
        if (
            not isinstance(pending, MeaningQuestion) or not isinstance(pending.candidate, ReadRemainder)
            or pending.access != access or not service.confirm or pending.intent.terms() != intent.terms()
            or sdk.requests + sdk.remaining > pending.remaining
        ):
            return gap("meaning_changed")
        saved = pending.candidate
        used = saved.calls_used
        # 新访问可收紧任务上限，不能把重新签发的总额当作剩余次数。
        grant.calls_left = min(saved.calls, grant.total_calls - used)
        history = min(history, saved.history)
    if grant.calls_left <= 0 or type(history) is not int or history < 2:
        return gap("budget")
    measures = await _preview_catalog(session, grant, session.max_candidates, session.max_bytes)
    if isinstance(measures, str):
        return gap(measures)
    directory = session.directory
    rows = {
        ref: deepcopy(row) for ref, row in zip(directory.refs, directory.items, strict=True)
        if ref.kind in grant.kinds
    }
    book = proposals.catalog(rows, measures)
    issued = {r.key: r for r in rows}
    if type(book) is not ReadCatalog or any(issued.get(r.key) is not r for r in book.refs.values()):
        return gap("workspace_definitions")

    def basis() -> tuple:
        # 同版改名、关系换向、候选增减或口径正文改动均会改变原题。仅换请求号不影响选择。
        return (
            sdk.release, sdk.time_zone, grant.kinds, session.allow_trial, directory_signature(rows),
            measures.state, _digest([m.definition for m in sorted(measures.items, key=lambda m: m.ref)]),
            _digest(book.view(book.refs).checked()), book.deadline_inclusive,
            *((followup.basis,) if followup else ()),
        )

    def check() -> str | None:
        if (task := current_task()) and task.cancelling():
            raise CancelledError
        if not bound() or not measures.current(session):
            return "not_authorized"
        return None

    sets = ObjectSets(
        session, access, intent, scope, service.path_policy, service.value_policy, check, history,
        allow_column=proposals.allow_column,
    )
    if followup and not followup.bind(sets, book, visit.allow_measure, visit.allow_verdict):
        return gap("not_authorized")
    chosen = None
    if pending:
        chosen = _selection(pending, selection, book, basis(), sets, visit)
        if not chosen or not pending.approved(service.confirm):
            return gap("meaning_changed")
        if session.view.reads_left > pending.reads_left:
            return gap("budget")
        sets.pages = min(saved.pages, sets.pages - (pending.intent.max_pages - saved.pages))
        sets.remaining_rows = min(saved.rows, sets.remaining_rows - (pending.intent.max_rows - saved.rows))
    if stop := sets.check():
        return gap(stop)
    if not sets.limits()[0]:
        return gap("budget")
    if pending and not begin():
        return gap("not_authorized")
    derive = Derivations(session, access, intent, scope, check, history, measures, sets=sets)
    case = Investigation(
        sets, derive, book, allow_measure=visit.allow_measure, allow_verdict=visit.allow_verdict, chosen=chosen,
        followup=followup,
    )
    # 重开的访问至少要再次发现工具、取得原目录与口径、核实定义并读取一组记录。
    reopen_cost = sdk.requests + 2
    limit = grant.calls_left
    attempts = 0
    calls: tuple[ReadCall, ...] = ()
    failure = None
    stop_reason = None
    report = None
    time_left = read_time_left.get()
    turn_start = None
    shortest = float("inf")
    closing = False
    reserve = 2.0  # 留给原件核对和交付。

    def budget_current() -> bool:
        """一次独占领取内只认逐次扣减后的余额。不能在回调或退避期间重新填满。"""
        return (
            type(grant.calls_left) is int and grant.calls_left == limit - attempts
            and type(grant.total_calls) is int and grant.total_calls >= used + limit
        )

    async def propose(retry_index: int) -> tuple[ReadCall, ...]:
        """每次尝试重核已有事实与当前阶段。只剩一次时撤下取证工具，单次首包仍可同批取证和交付。"""
        nonlocal attempts
        if not budget_current() or grant.calls_left <= 0:
            raise ModelBudgetExceeded
        final = attempts > 0 and (closing or grant.calls_left == 1 or not sets.limits()[0])
        packet = case.packet(final=final, last_read=not final and grant.calls_left == 2)
        if sets.check():
            raise PermissionError
        stage = "verify" if final and case.facts else "understand"
        if not final and packet.feedback and packet.feedback[-1]["tool"] == "inspect":
            stage = "expand"
        session._proposal_started = True
        attempts += 1
        grant.calls_left -= 1
        available = True

        def dispatch() -> bool:
            # 回调若在预留和发出之间挂起，仍须在核准报文字节前检查领取时限、快照和查看权限。
            nonlocal available
            if not available:
                return False
            available = False
            return budget_current() and case._permitted()

        try:
            # 不把选择写入原问或工具，重试和补答只使用登记时绑定的模型与档位。
            target = ReadDispatch(dispatch, current=bound) if profile is None else ReadDispatch(
                dispatch, profile.requested_model, profile.effort, bound,
            )
            with observing_reads(access, used + attempts, stage, retry_index), read_dispatch.set(target):
                batch = await proposals.propose(access, packet)
                if not budget_current():
                    raise ModelBudgetExceeded
                if type(batch) is not tuple or any(type(c) is not ReadCall for c in batch):
                    raise ValueError("invalid_proposal")
                return batch
        finally:
            available = False

    async def reason(_: Progress) -> Progress:
        """只为已确认的临时传输故障另开尝试。工具执行、核验和平台调用均在重试范围外。"""
        nonlocal calls, failure, stop_reason, turn_start, shortest, closing
        transport_failed = False
        try:
            for retry in range(proposals.retries + 1):
                if sets.check():
                    return {"status": "stale"}
                remaining = time_left() if time_left else None
                if remaining is not None and turn_start is not None and not retry:
                    # 一次长补查不代表整理已有结果也要这么久。能容纳本任务最快一轮时，
                    # 仍可在原额度内单独交付，不能因上轮慢而直接失去建议与重点。
                    elapsed = turn_start - remaining
                    shortest = min(shortest, elapsed)
                    if case.facts and remaining <= shortest + reserve:
                        raise ModelBudgetExceeded
                    closing = bool(case.facts) and remaining <= elapsed + reserve
                turn_start = remaining
                # 只截断本次模型等待。外部取消仍向上传播，实际过期仍由授权检查拦截。
                guard = timeout(remaining - reserve if remaining is not None and case.facts else None)
                try:
                    async with guard:
                        calls = await propose(retry)
                    break
                except TimeoutError:
                    if not guard.expired():
                        raise
                    raise ModelBudgetExceeded
                except TemporaryReadFailure as exc:
                    transport_failed = True
                    if sets.check():
                        return {"status": "stale"}
                    # 末次只能整理已有事实。若尚无事实，不能拿它再查一次或凭空交付。
                    if (
                        retry == proposals.retries or not budget_current() or grant.calls_left <= 0
                        or grant.calls_left == 1 and not case.facts
                    ):
                        raise
                    # 两轮分别等待 0.5–1、1–2 秒。服务端要求更久时停止，避免提前再发。
                    delay = max(uniform(0.5, 1.0) * 2**retry, exc.retry_after or 0.0)
                    if delay > 2.0:
                        raise
                    if time_left and time_left() <= delay + (reserve if case.facts else 0):
                        raise ModelBudgetExceeded
                    with observing_backoff(access, retry + 1):
                        await sleep(delay)
        except ModelBudgetExceeded:
            failure = "budget"
            # 退避余额不足、额度被外部改写都不能作为提前交付建议的依据。
            if not transport_failed and budget_current():
                stop_reason = "budget"
            return {"status": "limited"}
        except ReadOutputLimit:
            failure = "read_model_error"
            stop_reason = "output_limit"
            return {"status": "limited"}
        except PermissionError:
            # 外发许可失效后不再请求模型。仍由交付端核对已有结果的独立查看与取证权限。
            failure = "not_authorized"
            return {"status": "limited"}
        except Exception:
            failure = "read_model_error"
            return {"status": "limited"}
        return {"status": "stale" if sets.check() else "read"}

    async def execute(_: Progress) -> Progress:
        """模型等待期间可能失去授权。原提议只在本次领取内消费一次。"""
        nonlocal calls
        if sets.check():
            return {"status": "stale"}
        batch, calls = calls, ()
        await case.accept(batch)
        return {"status": "continue"}

    async def verify(state: Progress) -> Progress:
        """先检查失效与具体停因，再决定继续、挂起或保住已有依据。"""
        nonlocal report, failure
        if state["status"] == "stale" or sets.check():
            return {"status": "stale"}
        if case.options and can_ask and service.confirm and pending is None:
            if grant.calls_left and sdk.remaining >= reopen_cost and sets.limits()[0]:
                refs, labels = zip(*case.options, strict=True)
                prompt = MeasurePrompt(
                    "这次核对要按哪一项理解？", refs, labels=labels,
                    requires_verdict=any(ref.kind == "function" for ref in refs),
                )
                remaining = ReadRemainder(
                    sdk.requests, grant.calls_left, attempts, session.view.reads_left - sets._reads,
                    sets.pages, sets.remaining_rows, sets.history,
                )
                report = MeaningQuestion(access, prompt, remaining, basis(), intent, sdk.remaining, sets._reads, goal)
                return {"status": "clarify"}
            failure = "budget"
        reason = stop_reason
        if not case.done and not failure:
            if grant.calls_left:
                return {"status": "continue"}
            reason = "budget"
        result = case.finish(goal, pending is not None, reason)
        if isinstance(result, GroupReport):
            # 尚需补查时，模型可能已暂选部分结果。保留该选择和原件，但不能算完整交付。
            report = replace(result, partial=True) if failure == "budget" else result
            return {"status": "answered"}
        if result in ("unresolved_type", "missing_input"):
            result = failure or ("workspace_ambiguity" if case.options else result)
        report = gap(result)
        return {"status": "limited"}

    graph = build_read_graph(ReadCycle(reason, execute, verify), asynchronous=True)
    state = await graph.ainvoke({}, {"recursion_limit": 3 * limit + 1})
    if state["status"] == "stale" or not report or sets.check():
        return gap("not_authorized")
    return report
