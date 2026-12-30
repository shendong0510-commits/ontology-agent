"""为同源工作台装配受信身份、短期只读访问和受限提议。取证、确认和展示仍由原工作台负责。"""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from inspect import Parameter, signature
from threading import Lock
from typing import TYPE_CHECKING

from ontology_agent.adapters.models.protocol import BOUNDED_VERSIONS, discovery_round_limit
from ontology_agent.adapters.platform import ReadAccess, SdkTrace
from ontology_agent.application.bound_verdict import Background
from ontology_agent.application.event_delivery import DeliveryAccess, DeliveryOwner
from ontology_agent.application.event_result import EventQuestion
from ontology_agent.application.filtered_property import FilterScope
from ontology_agent.application.first_lookup import FirstLookup
from ontology_agent.application.grounding import InitialTask
from ontology_agent.application.historical_review import HistoricalReview
from ontology_agent.application.interactive_workspace import InteractiveReads
from ontology_agent.application.property_delivery import PropertyReview
from ontology_agent.application.property_workspace import DEFAULT_LEASE_SECONDS, PropertyVisit, PropertyWorkspace
from ontology_agent.application.published_event import EventIntent
from ontology_agent.application.run_creation import RunPrincipal
from ontology_agent.application.workspace_confirmation import (
    Confirm, MeaningPrompt, MeaningQuestion, MeasurePrompt, ReadBudgetExhausted, ReadRemainder,
)
from ontology_agent.application.workspace_progress import Diagnose, Execution, observing
from ontology_agent.application.workspace_restatement import Restate, RewrittenQuestion, WorkspaceGrant
from ontology_agent.application.workspace_scope import ScopeGrant, WorkspaceScope
from ontology_agent.domain.event_window import EventReviewCutoff

from .model_dispatch import ModelDispatch

if TYPE_CHECKING:
    from ontology_agent.application.object_plan import ValuePolicy
    from ontology_agent.application.path_plan import PathPolicy


_DEFAULT = sentinel("_DEFAULT")
INTERACTIVE_LEASE_SECONDS = 480


@dataclass(frozen=True, repr=False, kw_only=True)
class WorkspacePolicy:
    """受信应用核准的本次发布、提议范围和任务总额。小表与目录分别限字节，确认不重置余量。"""

    release: str
    zone: str
    kinds: tuple[str, ...]
    max_requests: int
    reads_left: int
    model_calls: int = 1
    max_pages: int = 8
    max_mentions: int = 12
    max_candidates: int = 16
    max_definitions: int = 128
    max_names: int = 16
    max_bytes: int = 4096
    directory_bytes: int = 1 << 20
    allow_trial: bool = False
    intent: EventIntent | None = None
    review_cutoff: EventReviewCutoff | None = None

    def __post_init__(self) -> None:
        limits = (
            self.max_requests, self.max_pages, self.max_mentions, self.max_candidates,
            self.max_definitions, self.max_names, self.max_bytes, self.directory_bytes,
        )
        if (
            type(self.kinds) is not tuple or not {"objectType", "property"} <= set(self.kinds)
            or not all(type(s) is str and s.strip() for s in (self.release, self.zone, *self.kinds))
            or any(type(n) is not int or n <= 0 for n in limits)
            or any(type(n) is not int or n < 0 for n in (self.reads_left, self.model_calls))
            or type(self.allow_trial) is not bool
        ):
            raise ValueError("工作台发布、提议范围或任务额度无效")
        if self.intent is not None and (
            type(self.intent) is not EventIntent or self.intent.error() or self.intent.max_pages > self.max_pages
            or self.review_cutoff is not None and self.review_cutoff != self.intent.review_cutoff
        ):
            raise ValueError("工作台条件与核准范围不一致")


def create_connected_workspace(
    *, authenticate: Callable[[str], RunPrincipal | None],
    visible: Callable[[RunPrincipal, DeliveryAccess], bool],
    authorize: Callable[[DeliveryOwner], DeliveryAccess | None],
    open_read: Callable[[DeliveryAccess, int], AbstractAsyncContextManager[ReadAccess]],
    policy: Callable[[DeliveryAccess, EventQuestion], WorkspacePolicy | None],
    proposals: ModelDispatch | InteractiveReads,
    review: PropertyReview,
    historical: HistoricalReview | None = None,
    scope: WorkspaceScope | None = None,
    confirm: Confirm | None = None,
    restate: Restate | None = None,
    filters: Callable[[InitialTask], FilterScope] | None = None,
    allow_measure: Callable[[DeliveryAccess], bool] | None = None,
    allow_verdict: Callable[[DeliveryAccess], bool] | None = None,
    background: Background | None = None,
    value_policy: ValuePolicy | None = None,
    path_policy: PathPolicy | None = None,
    review_requests: int = 8,
    guide_demo: bool = False,
    progress: bool = True,
    detailed_progress: bool | _DEFAULT = _DEFAULT,
    diagnose: Diagnose | None = None,
    show_question: Callable[[DeliveryAccess], bool] | None = None,
    lease_seconds: float | _DEFAULT = _DEFAULT,
    read_window_seconds: float | None = None,
) -> PropertyWorkspace:
    """执行工厂可声明关键字 trace。诊断和快照中的原问、改写分别显式启用并逐次核权。

    交互式只读自带首问引导。离线演示可用 guide_demo 显式启用，冻结的旧入口默认不变。
    交互式入口开启进展时默认附活动和耗时，可用 detailed_progress=False 关闭，技术采集仍需独立授权。
    每次领取默认给交互式取证 480 秒，旧入口 60 秒。若服务端已知从领取起有效的只读窗口，可用
    read_window_seconds 再收紧交互式时限。单次网络超时和任务额度仍独立生效。
    """
    if (
        not all(map(callable, (authenticate, visible, authorize, open_read, policy, review)))
        or type(proposals) not in (ModelDispatch, InteractiveReads) or type(review_requests) is not int or review_requests < 1
    ):
        raise ValueError("工作台授权或只读访问配置不完整")
    # 服务端在创建工作台时确定唯一协议。输入、模型失败和补答均不能切换。
    interactive = proposals if isinstance(proposals, InteractiveReads) else None
    if lease_seconds is _DEFAULT:
        lease_seconds = INTERACTIVE_LEASE_SECONDS if interactive else DEFAULT_LEASE_SECONDS
    if detailed_progress is _DEFAULT:
        detailed_progress = progress and interactive is not None
    # 启动时一次判断能力，不用捕获调用异常再领第二份委托。
    try:
        parameter = signature(open_read).parameters.get("trace")
        supports_trace = parameter is not None and parameter.kind in (
            Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY,
        )
    except Exception:
        supports_trace = False
    # 执行协程与查看线程可能同时领到连接。独占登记不跨网络等待持锁。
    active: set[ReadAccess] = set()
    lock = Lock()

    @asynccontextmanager
    async def opened(
        access: DeliveryAccess, budget: int = review_requests, *, attempt: Execution | None = None,
    ) -> AsyncIterator[ReadAccess]:
        """回看只用新目录复核原件，REST 另领委托。拒绝已用过或超出本次余量的访问。"""
        if budget <= 0:
            raise PermissionError("本次读取额度不足")
        async with AsyncExitStack() as stack:
            trace: SdkTrace | None = attempt.reading() if attempt else None
            if trace is not None:
                # 发现工具时就可能失败或取消，清理必须覆盖尚未交出访问的路径。
                stack.callback(trace.detach)
            opening = open_read(access, budget, trace=trace) if supports_trace else open_read(access, budget)
            sdk = await stack.enter_async_context(opening)
            with lock:
                if type(sdk) is not ReadAccess or sdk in active:
                    raise PermissionError("未取得独占只读访问")
                active.add(sdk)
            try:
                if (
                    sdk.stop or sdk.directory_id is not None or sdk.requests < 1
                    or sdk.requests + sdk.remaining > budget
                    or sdk._application != access.owner.application or sdk._ontology != access.owner.ontology
                    or not {"list_definitions", "get_definitions"} <= dict(sdk.catalog).keys()
                ):
                    raise PermissionError("本次只读访问不可用")
                yield sdk
            finally:
                if attempt is not None:
                    attempt.checked(sdk)
                sdk.invalidate()
                with lock:
                    active.remove(sdk)

    def rules_for(access: DeliveryAccess, question: EventQuestion) -> WorkspacePolicy | None:
        """引导与业务访问共用宿主核准。此处不打开连接或预留模型额度。"""
        rules = policy(access, question)
        if (
            type(rules) is not WorkspacePolicy or authorize(access.owner) != access
            or scope is None and question.context.keys() - {"asOf"}
            or rules.intent is not None and rules.intent.as_of != question.as_of
        ):
            return None
        return rules

    def guide_allowed(
        access: DeliveryAccess, question: EventQuestion, grant: ScopeGrant | None, visit: PropertyVisit | None,
    ) -> bool:
        rules = rules_for(access, question)
        if rules is None:
            return False
        if visit is not None:
            # 退出连接期间也可能换发布或收紧可见种类。旧目录不能按新访问的许可继续介绍。
            task = visit.session.view
            if (task.release, task.zone, visit.grant.kinds) != (rules.release, rules.zone, rules.kinds):
                return False
        if grant is None:
            return interactive is None and scope is None and guide_demo is True
        return grant.context == question.context and grant.same_terms(rules.intent)

    @asynccontextmanager
    async def visit(
        access: DeliveryAccess, question: EventQuestion, remaining: int | MeaningQuestion | None = None,
    ) -> AsyncIterator[PropertyVisit]:
        """原协议确认只恢复稳定提议。交互式补答在新目录中核准选择后按原剩余额度重新取证。"""
        rules = rules_for(access, question)
        if rules is None:
            raise PermissionError("本次任务或受信范围未获准")
        limit, reads = rules.max_requests, rules.reads_left
        if isinstance(remaining, MeaningQuestion):
            saved = remaining.candidate
            if not interactive or remaining.access != access or not isinstance(saved, ReadRemainder):
                raise PermissionError("本次补答与原任务不符")
            limit = min(remaining.remaining, limit - saved.requests_used)
            reads = min(remaining.reads_left, reads - saved.reads_used)
            if min(limit, reads, rules.model_calls - saved.calls_used) <= 0:
                raise ReadBudgetExhausted
        elif remaining is not None:
            limit = min(remaining, limit)
        rewriting = isinstance(question, RewrittenQuestion)
        confirming = remaining is not None and not rewriting
        async with opened(access, limit, attempt=observing(access)) as sdk:
            task = InitialTask(
                access.owner.run_id, question.revision if rewriting else "r1", question.question,
                access.authorization, sdk, reads, release=rules.release, zone=rules.zone,
            )

            def current() -> InitialTask | None:
                # 访问存续期间首次撤权即失效。工作台还会核对领取资格和受理时冻结的应用条件。
                if policy(access, question) != rules:
                    sdk.invalidate()
                return None if sdk.stop else task

            session = FirstLookup(
                sdk, current, max_bytes=rules.directory_bytes, max_candidates=rules.max_candidates,
                max_definitions=rules.max_definitions, allow_trial=rules.allow_trial,
            )
            if session.view is not task:
                raise PermissionError("任务许可已改变")
            calls = rules.model_calls
            if not interactive:
                calls = 0 if confirming else calls
                if proposals.prompt_version in BOUNDED_VERSIONS:
                    calls = min(calls, discovery_round_limit(proposals.prompt_version))
            grant = WorkspaceGrant(task, rules.kinds, rules.max_mentions, calls, True)
            names = None if interactive else proposals.bind(
                access, session, grant, max_names=rules.max_names, max_bytes=rules.max_bytes,
            )
            yield PropertyVisit(
                session, grant, names.model if names else None, max_pages=rules.max_pages, names=names,
                review_cutoff=rules.intent.review_cutoff if rules.intent else rules.review_cutoff,
                intent=rules.intent, filters=filters(task) if filters else None,
                allow_restatement=(lambda: current() is task) if rewriting else None,
                allow_verdict=(lambda: allow_verdict(access)) if allow_verdict else None,
                allow_measure=(lambda: allow_measure(access)) if allow_measure else None,
            )
            # 零额度的首问停在名称入口，改问可能更早停在待答核验。都没有预留或传输回执。
            if not interactive and not confirming and not grant.calls_left and (
                not calls and session._proposal_started or rewriting and not session._proposal_started
            ):
                proposals._observe(access, task.revision, 1, "model_budget")

    @asynccontextmanager
    async def review_verdict(access: DeliveryAccess) -> AsyncIterator[ReadAccess]:
        """目录可读不代表仍能查看判断。原件复核前后都核对当前函数授权。"""
        if not allow_verdict or allow_verdict(access) is not True:
            raise PermissionError("当前无权查看判断")
        async with opened(access) as sdk:
            yield sdk
        if allow_verdict(access) is not True:
            raise PermissionError("判断查看权限已变更")

    def confirm_visible(access: DeliveryAccess, prompt: MeaningPrompt | MeasurePrompt) -> bool:
        """待答时原连接已释放。刷新和提交规则筛选题仍需当前函数许可。"""
        if isinstance(prompt, MeasurePrompt) and prompt.requires_verdict:
            # 展示委托核实整组选项期间也可能撤权，不能凭核实前的许可展示或消费旧题。
            return (
                allow_verdict is not None and allow_verdict(access) is True
                and confirm(access, prompt) is True and allow_verdict(access) is True
            )
        return confirm(access, prompt) is True

    return PropertyWorkspace(
        authenticate=authenticate, authorize=authorize, visible=visible,
        visit=visit, resume=visit if confirm is not None or restate is not None else None,
        review=review, historical=historical, scope=scope,
        confirm=confirm_visible if confirm is not None else None, restate=restate,
        verdict_visit=review_verdict if allow_verdict is not None else None,
        measure_visit=opened if any(p is not None for p in (interactive, allow_measure, value_policy, path_policy)) else None,
        interactive=interactive, allow_measure=allow_measure, allow_verdict=allow_verdict,
        guide_policy=guide_allowed if interactive or guide_demo is True else None,
        background=background, value_policy=value_policy, path_policy=path_policy,
        progress=progress, detailed_progress=detailed_progress, diagnose=diagnose,
        show_question=show_question, lease_seconds=lease_seconds, read_window_seconds=read_window_seconds,
    )
