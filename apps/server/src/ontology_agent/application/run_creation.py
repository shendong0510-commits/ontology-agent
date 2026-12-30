"""在没有预绑定任务号的情况下受理首问。重发和刷新都按当前许可核实原登记。"""

from asyncio import CancelledError
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import KW_ONLY, dataclass
from time import monotonic_ns
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol

from .clarification import QuestionGrant
from .event_delivery import DeliveryAccess, DeliveryOwner, SourceCheck, SourceReview
from .event_record import restore_event_record
from .historical_review import HistoricalReview
from .run_reads import ReadRequest, ReadUnavailable, RunRecord
from .waiting_event import WaitingTask, restore_waiting_event

if TYPE_CHECKING:
    from .bound_verdict import Background
    from .batch_review import BatchReport
    from .interactive_review import InteractiveReport
    from .object_links import ObjectLookup
    from .object_plan import ValuePolicy
    from .object_review import ObjectReport
    from .set_scope import ColumnPolicy
    from .path_plan import PathPolicy
    from .path_review import PathReport
    from .successor_review import SuccessorReport
    from .measure_review import MeasureReport
    from .property_delivery import PropertyReport, PropertyReview
    from .run_answers import AnswerStore
    from .verdict_review import VerdictReport, VerdictVisit
    from .workspace_confirmation import Confirm, MeaningQuestion
    from .workspace_guide import GuideReport, GuideReview
    from .workspace_profiles import WorkspaceProfile
    from .workspace_restatement import Restate, Restatement
    from .workspace_scope import WorkspaceScope
    from .workspace_sessions import WorkspaceSessions


@dataclass(frozen=True, repr=False)
class RunPrincipal:
    """由受信认证端给出。授权范围用非凭据引用表示，条件只列当前应用声明且获准的字段。"""

    user: str
    application: str
    ontology: str
    authorization: str
    revision: str
    _: KW_ONLY
    can_create: bool
    can_read: bool
    context_fields: Mapping[str, Literal["text", "date-time"]]
    can_answer: bool = False

    def __post_init__(self) -> None:
        # 主体和授权依据不能以缺省值共用同一条命令或接受不完整的核权。
        for value in (*self.subject, self.authorization, self.revision):
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError("主体或授权依据无效")
            value.encode("utf-8")
        # 不共享接入方可变的条件表，否则请求内权限变化会同时改写比较基线。
        object.__setattr__(self, "context_fields", MappingProxyType(dict(self.context_fields)))

    @property
    def subject(self) -> tuple[str, str, str]:
        """换票、换代或缩权均不能改变同一命令的去重范围。"""
        return self.user, self.application, self.ontology


@dataclass(frozen=True, repr=False)
class FirstQuestion:
    """已检查的只读原话与条件。字典按键值比较，保持用户原文和时区偏移。"""

    question: str
    context: dict[str, str]


@dataclass(frozen=True, repr=False)
class StoredRun:
    """一次读取的原授权依据与当前任务进度。原话只供核验，展示须另行授权。"""

    access: DeliveryAccess
    version: int
    last_event_id: int
    status: str
    read_only: bool
    original: FirstQuestion | None = None
    end_reason: str | None = None
    event_record: str | None = None
    waiting_record: str | None = None
    input_revision: str | None = None
    goal_id: str | None = None
    properties: PropertyReport | None = None
    meaning: MeaningQuestion | None = None
    verdict: VerdictReport | None = None
    restatement: Restatement | None = None
    confirmed_window: bool = False
    measure: MeasureReport | ObjectReport | PathReport | BatchReport | SuccessorReport | InteractiveReport | None = None
    # 会话关系只留在任务登记，不能成为发给执行者的 FirstQuestion 或模型上下文。
    parent_run_id: str | None = None
    # 原命令是否明确选档用于幂等比较。实际执行和历史只认受理时绑定的完整组合。
    requested_profile_id: str | None = None
    profile: WorkspaceProfile | None = None
    guide: GuideReport | None = None

    def delivered_to(
        self, principal: RunPrincipal, session_id: str, run_id: str, context: dict[str, str],
    ) -> bool:
        """核对内存父任务实际交付时的归属和位置。可见性另核，续问不读取或沿用旧结论。"""
        owner = DeliveryOwner(*principal.subject, session_id, run_id)
        if (
            self.access != DeliveryAccess(owner, principal.authorization, principal.revision)
            or self.read_only is not True or self.status != "ended" or self.end_reason != "delivered"
            or self.original is None or self.original.context != context
            or question_stage(self.status, self.version, self.last_event_id) is None
            or (self.version, self.last_event_id) == (2, 4)  # 补答未取得派发资格。
        ):
            return False
        if self.guide is not None and (
            (self.version, self.last_event_id) != (1, 2) or self.confirmed_window
            or any(item is not None for item in (
                self.meaning, self.restatement, self.waiting_record, self.goal_id, self.input_revision,
            ))
        ):
            return False
        reports = [item for item in (self.properties, self.verdict, self.measure, self.guide) if item is not None]
        if self.event_record is not None:
            return not reports and bool(self.event_record)
        return len(reports) == 1 and reports[0].access == self.access and reports[0].reason == "delivered"

    @property
    def pending(self) -> MeaningQuestion | Restatement | None:
        """题型取自实际登记。不能从收到的 text 或选项是否缺失推断改写权限。"""
        if self.restatement is not None and self.meaning is not None:
            return None
        return self.restatement or self.meaning

    def waiting_task(self) -> WaitingTask:
        """用任务行的独立列核对底稿。出题时还要容纳受理、读前决定和读后结果三个位置。"""
        if (
            self.status != "waiting_input" or self.end_reason is not None or self.event_record is not None
            or self.original is None or not self.input_revision or not self.goal_id
            or type(self.version) is not int or not 1 <= self.version < 9007199254740991
            or type(self.last_event_id) is not int or not 2 <= self.last_event_id <= 9007199254740988
        ):
            raise ValueError("待答进度无效")
        return WaitingTask(
            self.access, self.original.question, self.input_revision, self.goal_id, self.version, self.last_event_id,
        )


class RunStore(Protocol):
    """实现方在返回前结束事务，不向存储层传入用户凭据或外部核权回调。"""

    def create_or_find(self, principal: RunPrincipal, key: str, question: FirstQuestion) -> StoredRun:
        """同一主体的该键只登记一次。冲突时返回原记录，不能提前暴露内容是否一致。"""
        ...

    def find(self, principal: RunPrincipal, run_id: str) -> StoredRun | None:
        """按主体和任务编号共同定位，缺失时不泄露其他人的记录。"""
        ...


class RunConflict(Exception):
    """当前允许查看的原任务已用该键接收了另一份内容。"""


def question_stage(status: str, version: int, position: int) -> Literal["first", "answer"] | None:
    """单进程仅能补答一次。受理先推进事件，未派发即结束也有已受理的答复。"""
    if type(version) is not int or type(position) is not int:
        return None
    if version == 1 and (status, position) in (("running", 1), ("waiting_input", 2), ("ended", 2)):
        return "first"
    if (status, version, position) in (("running", 1, 3), ("running", 2, 4), ("ended", 2, 4), ("ended", 2, 5)):
        return "answer"
    return None


type ReviewTime = Callable[[DeliveryAccess, int, bool, int | None], None]


@contextmanager
def _review_time(report: ReviewTime | None, run: StoredRun, detail: bool) -> Iterator[None]:
    """只计实际进入交互原件复核的等待，失败和取消仍按原路径传播。观测不接收原件或来源号。"""
    if report is None:
        yield
        return
    start = None
    with suppress(Exception, CancelledError):
        start = monotonic_ns()
    try:
        yield
    finally:
        elapsed = None
        if start is not None:
            with suppress(Exception, CancelledError):
                elapsed = monotonic_ns() - start
        with suppress(Exception, CancelledError):
            report(run.access, run.version, detail, elapsed)


@dataclass(frozen=True, repr=False)
class RunCreation:
    """接入方按凭据实时确认主体，再按原会话、任务和授权依据判断当前可见性。"""

    authenticate: Callable[[str], RunPrincipal | None]
    store: RunStore
    visible: Callable[[RunPrincipal, DeliveryAccess], bool]
    review: Callable[[SourceCheck], SourceReview | None] | None = None
    display: Callable[[DeliveryAccess, int], QuestionGrant | None] | None = None
    answers: AnswerStore | None = None
    historical: HistoricalReview | None = None
    property_review: PropertyReview | None = None
    confirm: Confirm | None = None
    verdict_visit: VerdictVisit | None = None
    restate: Restate | None = None
    scope: WorkspaceScope | None = None
    background: Background | None = None
    measure_visit: VerdictVisit | None = None
    value_policy: ValuePolicy | None = None
    path_policy: PathPolicy | None = None
    progress: Callable[[RunPrincipal, str, int, int], dict | None] | None = None
    questions: Callable[[StoredRun], tuple[str, str | None] | None] | None = None
    # 一次回答可能同时采用普通列、独立快照和多种判断。回看逐项询问当前许可。
    allow_column: ColumnPolicy | None = None
    allow_measure: Callable[[DeliveryAccess], bool] | None = None
    allow_verdict: Callable[[DeliveryAccess], bool] | None = None
    reviewed: ReviewTime | None = None
    object_link: ObjectLookup | None = None
    guides: GuideReview | None = None

    def __post_init__(self) -> None:
        if self.questions is not None and (self.property_review is None or not callable(self.questions)):
            raise ValueError("恢复问题需要工作台和独立展示授权")
        if (self.value_policy is not None or self.path_policy is not None) and self.measure_visit is None:
            raise ValueError("按组核实需要当前定义访问")
        if self.scope is not None and (
            self.property_review is None or getattr(self.store, "scope", None) is not self.scope
        ):
            raise ValueError("完整应用条件需要同一工作台的受理与复核")
        if (self.verdict_visit is not None or self.measure_visit is not None) and (
            self.property_review is None or self.historical is None
        ):
            raise ValueError("判断和合计需要工作台首问和历史重读委托")
        if self.property_review is not None and (self.review is not None or self.display is not None):
            raise ValueError("共同首问只支持历史复核和独立的口径确认，不能混用原事件待答")
        if self.historical is not None and self.review is not None:
            raise ValueError("历史复核和受控复核不能同时装配")
        if self.display is not None and not self.reads_events:
            raise ValueError("待答恢复需要装配事件读取")
        if self.confirm is not None and (
            self.answers is None or self.historical is None or self.property_review is None
        ):
            raise ValueError("口径确认需要共同首问、补答和历史复核")
        if self.restate is not None and (self.answers is None or self.property_review is None):
            raise ValueError("改写需要工作台首问与补答")
        if self.answers is not None and not self.accepts_questions:
            raise ValueError("补答需要装配待答恢复")

    @property
    def accepts_questions(self) -> bool:
        """原事件消歧、口径确认和改写共用当前题协议，各自重核待答底稿。"""
        return self.display is not None or self.confirm is not None or self.restate is not None

    @property
    def reads_events(self) -> bool:
        """事件快照和详情共用同一套来源复核，失败时没有备用入口。"""
        return self.review is not None or self.historical is not None

    def bind(self, token: str) -> RunRequest | None:
        """凭据只留在单次请求的复核函数内，变更后一律重新发起请求。"""
        try:
            principal = self.authenticate(token)
        except OSError as exc:
            raise ReadUnavailable from exc
        if principal is None:
            return None
        return RunRequest(principal, self, lambda: self.authenticate(token) == principal)


@dataclass(frozen=True, repr=False)
class RunRequest:
    """只在本次请求内可用。短事务之前和之后的授权复核都在数据库连接外完成。"""

    principal: RunPrincipal
    service: RunCreation
    current: Callable[[], bool]

    def _visible(self, run: StoredRun) -> bool:
        """在投影前后均检查任务读权。身份或任务服务不可用与单项来源复核失败分开处理。"""
        try:
            return self.current() and self.service.visible(self.principal, run.access) is True and self.current()
        except OSError as exc:
            raise ReadUnavailable from exc

    def _reference(self, run: StoredRun | None) -> dict | None:
        """先核归属和当前可见性。不能凭异参冲突判断一条已失权的原话是否存在。"""
        if run is None or run.read_only is not True:
            return None
        if run.status not in ("running", "ended") and not (run.status == "waiting_input" and self.service.accepts_questions):
            return None
        owner = run.access.owner
        if (owner.user, owner.application, owner.ontology) != self.principal.subject:
            return None
        if not self._visible(run):
            return None
        return {
            "sessionId": owner.session_id, "runId": owner.run_id, "status": run.status,
            "version": run.version, "lastEventId": run.last_event_id,
        }

    def submit(self, key: str, question: FirstQuestion) -> dict | None:
        """接收正文期间也可能发生撤权。提交结果不明时由接入方使用原键查证。"""
        try:
            if self.principal.can_create is not True or not self.current():
                return None
            run = self.service.store.create_or_find(self.principal, key, question)
            ref = self._reference(run)
            if ref is not None:
                if run.original is None:
                    raise ReadUnavailable
                # 普通首问不带模型或父任务参数。共用登记时也不能借同键取回另一份命令。
                if run.original != question or run.requested_profile_id is not None or run.parent_run_id is not None:
                    raise RunConflict
            return ref
        except OSError as exc:
            raise ReadUnavailable from exc

    def _event(self, run: StoredRun, claim_id: str | None) -> dict | None:
        """仅在任务可见后重建登记。原授权核实底稿来源，本次身份核实每一项展示权限。"""
        if not self.service.reads_events:
            return None
        if (
            run.status != "ended" or type(run.version) is not int
            or not (run.version == 1 and run.last_event_id == 2
                    or self.service.answers is not None and run.version > 1 and run.last_event_id >= 4)
            or run.end_reason not in ("delivered", "insufficient_evidence", "budget_exhausted")
        ):
            raise ValueError("事件进度无效")
        owner = run.access.owner
        access = DeliveryAccess(owner, self.principal.authorization, self.principal.revision)
        visible = True
        review = self.service.review

        def current() -> DeliveryAccess | None:
            # 等待委托或重读时一旦发现失权，本次查看不能借后续恢复的许可重新放行。
            nonlocal visible
            visible = visible and self._visible(run)
            return access if visible else None

        def check_source(check: SourceCheck) -> SourceReview | None:
            return review(check) if review is not None else None

        delivery = restore_event_record(
            run.event_record, owner=owner, authorization=run.access.authorization, end_reason=run.end_reason,
            current=current, review=check_source,
        )
        # 还原前不接触委托。仅单条登记可在一次投影内共用两组页的复核结果。
        if self.service.historical is not None and len(delivery._entries) == 1:
            review = self.service.historical.bind(current)
        record = RunRecord(
            owner, run.version, run.last_event_id, run.end_reason, delivery, confirmed_window=run.confirmed_window,
        )
        return ReadRequest(access, current, lambda *_: record).read(owner.run_id, claim_id)

    def _waiting(self, run: StoredRun) -> dict | None:
        """复用原待答投影。授权代次变化后仍可查证受理，但不能据此继续展示原题。"""
        access = DeliveryAccess(run.access.owner, self.principal.authorization, self.principal.revision)
        if access != run.access:
            return None
        if self.service.confirm is not None or self.service.restate is not None:
            item = run.pending
            approve = self.service.restate if run.restatement is not None else self.service.confirm
            if (
                self.principal.can_read is not True or self.principal.can_answer is not True
                or item is None or item.access != access or item.goal_id != run.goal_id
                or (run.version, run.last_event_id) != (1, 2) or not self._visible(run)
                or approve is None or not item.approved(approve)
            ):
                return None
            ref = self._reference(run)
            if ref is None:
                return None
            goal = {"goalId": run.goal_id, "kind": "fact", "coverage": "unknown"}
            return {**ref, "readOnly": True, "goals": [goal], "claims": [], "pending": item.question()}
        if self.service.display is None:
            return None

        def current() -> DeliveryAccess | None:
            return access if self._visible(run) else None

        def display(version: int) -> QuestionGrant | None:
            try:
                return self.service.display(access, version)
            except OSError as exc:
                # 区分展示授权服务故障与明确撤权。原预绑定读取仍沿用自己的错误处理。
                raise ReadUnavailable from exc

        # 待答底稿尚无交付断言。看题和补答只核本次展示许可，不开启历史委托。
        review = self.service.review if self.service.review is not None else lambda _: None
        restored = restore_waiting_event(
            run.waiting_record, expected=run.waiting_task(), current=current, review=review, display=display,
        )
        return ReadRequest(access, current, restored.find).read(access.owner.run_id)

    def _questions(self, run: StoredRun) -> tuple[str, str | None] | None:
        """展示许可独立于看任务和依据的权限。展示服务故障只撤下原话与改写。"""
        try:
            return self.service.questions(run)
        except (Exception, CancelledError):
            return None

    def read(
        self, run_id: str, claim_id: str | None = None, *, sessions: WorkspaceSessions | None = None,
    ) -> dict | None:
        """首问进度、任务与直接详情使用同一次业务读取，刷新不派发执行。"""
        try:
            if self.principal.can_read is not True or not self.current():
                return None
            recover = claim_id is None and self.service.questions is not None
            guarded = recover or sessions is not None
            run = self.service.store.find(self.principal, run_id)
            for attempt in range(2):
                if run is None or run.access.owner.run_id != run_id:
                    return None
                ref = self._reference(run)
                if ref is None:
                    return None
                # 来源复核可能耗时。只在业务投影前后均获准、且仍是同一份登记时展示文字。
                texts = self._questions(run) if recover else None
                if run.status == "waiting_input":
                    if claim_id is not None:
                        return None
                    snapshot = self._waiting(run)
                else:
                    snapshot = self._project(run, ref, claim_id, sessions.ontology_label if sessions else None)
                if snapshot is None or claim_id is not None:
                    return snapshot
                if self.service.progress is not None and run.guide is None:
                    # 观测暂不可用时保留业务结果。
                    try:
                        progress = self.service.progress(self.principal, run_id, run.version, run.last_event_id)
                        if progress is not None:
                            snapshot["progress"] = progress
                    except (Exception, CancelledError):
                        pass
                if texts and self._questions(run) == texts:
                    snapshot["question"], revised = texts
                    if revised is not None:
                        snapshot["revisedQuestion"] = revised
                if sessions is not None:
                    snapshot.update(sessions.metadata(self, run))
                if not guarded and run.status != "waiting_input":
                    return snapshot
                if guarded and not self._visible(run):
                    return None
                # 展示核准期间可能已有答复。用最新登记核对原位置，最多重新投影一次。
                latest = self.service.store.find(self.principal, run_id)
                if latest is run or not guarded and latest == run:
                    return snapshot if guarded or self._visible(run) else None
                if attempt:
                    raise ReadUnavailable
                run = latest
        except OSError as exc:
            raise ReadUnavailable from exc

    def _project(
        self, run: StoredRun, ref: dict, claim_id: str | None, ontology_label: str | None = None,
    ) -> dict | None:
        """按实际登记投影引导、业务结论或单条依据。问题文字与进展由快照入口独立补充。"""
        try:
            if run.guide is not None:
                if claim_id is not None:
                    return None
                if not (
                    self.service.guides and run.original
                    and run.delivered_to(self.principal, ref["sessionId"], ref["runId"], run.original.context)
                ):
                    raise ReadUnavailable
                return self.service.guides.read(run, ref, self.service, lambda: self._visible(run), ontology_label)
            if self.service.property_review is not None and run.status == "ended":
                # 只按实际登记选择核验入口。不能在一种来源失效后改用另一份底稿。
                if run.measure is not None:
                    from .batch_review import BatchReport
                    from .gap_review import GapReport
                    from .interactive_review import InteractiveReport
                    from .path_review import PathReport
                    from .row_review import RowReport
                    from .scoped_value_review import ScopedValueReport
                    from .successor_review import SuccessorReport

                    if (
                        run.properties is not None or run.event_record is not None or run.verdict is not None
                        or self.service.measure_visit is None or run.end_reason != "delivered"
                    ):
                        raise ReadUnavailable
                    if isinstance(run.measure, InteractiveReport):
                        with _review_time(self.service.reviewed, run, claim_id is not None):
                            return run.measure.read(
                                run.access, ref, claim_id, self.service, self.principal, lambda: self._visible(run),
                            )
                    # 复核时分别询问原路径与独立原值的权限。只失去快照时仍可交付获准的单笔差额。
                    policies = {}
                    if isinstance(run.measure, (PathReport, BatchReport, SuccessorReport, ScopedValueReport, RowReport)):
                        policies["policy"] = self.service.path_policy
                    if isinstance(run.measure, GapReport):
                        policies["values"] = self.service.value_policy
                    visit = self.service.measure_visit
                    if isinstance(run.measure, RowReport) and run.measure.confirmed:
                        # 筛选名单依赖已授权的函数访问，回看也必须能重新签发这条规则。
                        visit = self.service.verdict_visit
                        if visit is None:
                            raise ReadUnavailable
                    return run.measure.read(
                        run.access, ref, claim_id, visit, self.service.historical,
                        lambda: self._visible(run) and run.measure.permits(self.service.value_policy),
                        **policies,
                    )
                if run.verdict is not None:
                    if (
                        run.properties is not None or run.event_record is not None or run.end_reason != "delivered"
                        or self.service.verdict_visit is None
                    ):
                        raise ReadUnavailable
                    return run.verdict.read(
                        run.access, ref, claim_id, self.service.verdict_visit, self.service.historical,
                        lambda: self._visible(run), background=self.service.background,
                    )
                if run.event_record is not None:
                    if run.properties is not None or self.service.historical is None:
                        raise ReadUnavailable
                    projection = self._event(run, claim_id)
                    if projection and claim_id is None and not projection["claims"] and run.end_reason == "delivered":
                        projection["endReason"] = "insufficient_evidence"
                    return projection
                if run.properties is None:
                    raise ReadUnavailable
                return run.properties.read(
                    run.access, ref, run.end_reason, claim_id, self.service.property_review, lambda: self._visible(run),
                )
            if run.event_record is not None or run.end_reason in ("delivered", "insufficient_evidence", "budget_exhausted"):
                return self._event(run, claim_id)
            if claim_id is not None:
                return None
            snapshot = {**ref, "readOnly": True, "goals": [], "claims": []}
            if self.service.answers is not None and run.last_event_id >= 3:
                if run.status == "running" and run.goal_id and run.end_reason is None:
                    goal = {"goalId": run.goal_id, "kind": "fact", "coverage": "unknown"}
                    return {**snapshot, "goals": [goal]}
                if run.status == "ended" and run.last_event_id >= 4 and run.end_reason in ("failed", "rejected"):
                    return {**snapshot, "endReason": run.end_reason}
                return None
            if run.version != 1:
                return None
            if run.status == "running" and run.last_event_id == 1 and run.end_reason is None:
                return snapshot
            if run.status == "ended" and run.last_event_id == 2 and run.end_reason in ("failed", "rejected"):
                return {**snapshot, "endReason": run.end_reason}
            return None
        except OSError as exc:
            raise ReadUnavailable from exc
