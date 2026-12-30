"""校验任务、待答问题与依据实际公开的字段。未知字段和类型错误拒绝整份投影。"""

from functools import reduce
from operator import or_
from types import new_class
from typing import Annotated, Literal, NotRequired, TypeAliasType, TypedDict, Union, get_args, get_origin

from pydantic import AfterValidator, Field, StringConstraints, with_config

from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.application.object_links import OBJECT_URL
from ontology_agent.application.run_creation import question_stage
from ontology_agent.application.workspace_profiles import EFFORT_PATTERN
from ontology_agent.application.workspace_sessions import TITLE_LIMIT, WINDOW
from ontology_agent.domain.event_window import event_instant


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
Text = Annotated[str, StringConstraints(min_length=1)]
_NonBlank = Annotated[str, StringConstraints(min_length=1, pattern=r"^[^\x00]*[^\s\x00][^\x00]*$")]
Position = Annotated[int, Field(ge=0, le=9007199254740991)]


def _instant(value: str) -> str:
    """只校验时点格式，保留事件核准时的原始偏移和精度。"""
    if event_instant(value) is None:
        raise ValueError("观察时刻无效")
    return value


def _distinct(refs: list[str]) -> list[str]:
    if len(refs) != len(set(refs)):
        raise ValueError("引用重复")
    return refs


_Refs = Annotated[
    list[Identifier], AfterValidator(_distinct), Field(min_length=1, json_schema_extra={"uniqueItems": True}),
]


@with_config(strict=True, extra="forbid")
class _Public(TypedDict):
    """嵌套对象同样限制字段，防止内部标识或未审核的资料随字典透传。"""


class _GoalFields(_Public):
    goalId: Identifier
    kind: Literal["fact"]
    gap: NotRequired[Text]


class _PlainGoal(_GoalFields):
    coverage: Literal["complete", "partial", "unknown"]


class _VisibleGoal(_GoalFields):
    """来源数由交付端按可见业务记录去重，不能从结论或引用个数推算。"""

    coverage: Literal["complete", "partial"]
    sourceCount: NotRequired[Position]


class _SummarizedGoal(_VisibleGoal):
    summary: _NonBlank
    summaryRefs: NotRequired[_Refs]


type Goal = _PlainGoal | _VisibleGoal | _SummarizedGoal


class _RowField(_Public):
    name: _NonBlank
    value: _NonBlank


def _row_fields(items: list[_RowField]) -> list[_RowField]:
    """同一行不能有两个同名列，避免展示时后值覆盖前值。"""
    if len({item["name"].strip() for item in items}) != len(items):
        raise ValueError("事实行字段名重复")
    return items


class ClaimRow(_Public):
    """只带交付端核准的展示值。整行复用所属事实的引用，组号仅供排版。"""

    group: Identifier
    subject: _NonBlank
    fields: Annotated[list[_RowField], Field(min_length=1), AfterValidator(_row_fields)]


class _ClaimFields(_Public):
    goalId: Identifier
    claimId: Identifier
    text: Text
    asOf: Annotated[str, AfterValidator(_instant), Field(json_schema_extra={"format": "date-time"})]
    evidenceRefs: _Refs


class _PlainClaim(_ClaimFields):
    kind: Literal["fact"]


class _DisplayedClaim(_ClaimFields):
    role: NotRequired[Literal["primary", "unresolved", "supporting"]]


class _FactClaim(_DisplayedClaim):
    kind: Literal["fact"]
    row: NotRequired[ClaimRow]


class _AdviceClaim(_DisplayedClaim):
    kind: Literal["advice"]


type Claim = _FactClaim | _AdviceClaim


class Choice(_Public):
    choiceId: Identifier
    label: Text


def _choices(items: list[Choice]) -> list[Choice]:
    """临时编号和用户可输入的标签都须能唯一选中一项，沿用补答的文字规范化。"""
    labels = {normalized(item["label"]) for item in items}
    if "" in labels or len(labels) != len(items) or len({item["choiceId"] for item in items}) != len(items):
        raise ValueError("待答选项不可区分")
    return items


class TextQuestion(_Public):
    """文字题只允许题号和题干。显式空选项和损坏选项都不属于这种题型。"""

    questionId: Identifier
    prompt: Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


class Question(TextQuestion):
    choices: Annotated[list[Choice], Field(min_length=1), AfterValidator(_choices)]


class _RunFields(_Public):
    """服务端分配的引用以及同一次读取的任务版本和公开事件位置。"""

    sessionId: Identifier
    runId: Identifier
    version: Position
    lastEventId: Position


_Elapsed = Annotated[Position, Field(multiple_of=100)]


class _Step(_Public):
    """只展示实际活动，不接受结果数字、原文、诊断或任意说明。"""

    stage: Literal["definitions", "understand", "expand", "query", "verify", "clarify"]
    status: Literal["active", "done", "stopped"]
    activity: NotRequired[Literal["measure", "evaluate", "compare"]]
    elapsedMs: NotRequired[_Elapsed]


class _Progress(_Public):
    sequence: Annotated[int, Field(ge=1, le=9007199254740991)]
    steps: Annotated[list[_Step], Field(min_length=1, max_length=32)]
    totalElapsedMs: NotRequired[_Elapsed]


def _progress(last: str):
    """只有末步可进行中或停止。提出一题本身已经完成，是否待答由任务状态决定。"""
    def check(progress: _Progress) -> _Progress:
        steps = progress["steps"]
        previous = None
        for i, step in enumerate(steps):
            current = step["stage"], step.get("activity")
            if current == previous:
                raise ValueError("相邻进展重复")
            previous = current
            if "activity" in step and step["stage"] != "query":
                raise ValueError("只有查询阶段可以细分活动")
            if "elapsedMs" in step and step["status"] == "active":
                raise ValueError("进行中的步骤不能有最终耗时")
            if step["status"] != "done" and (
                i + 1 != len(steps) or step["status"] != last or step["stage"] == "clarify"
            ):
                raise ValueError("阶段与任务状态不一致")
        if "totalElapsedMs" in progress:
            if last != "stopped" or len(steps) >= 32 or any(
                s["status"] != "done" or s["stage"] == "clarify" or "elapsedMs" not in s for s in steps
            ):
                raise ValueError("只有连续完整的核对过程可以提供总用时")
            # 每步最多舍去不足 100 毫秒。总用时只能由计时端独立取整。
            extra = progress["totalElapsedMs"] - sum(s["elapsedMs"] for s in steps)
            if not 0 <= extra < len(steps) * 100:
                raise ValueError("总用时与核对步骤不一致")
        return progress
    return check


type _RunningProgress = Annotated[_Progress, AfterValidator(_progress("active"))]
type _EndedProgress = Annotated[_Progress, AfterValidator(_progress("stopped"))]
type _WaitingProgress = Annotated[_Progress, AfterValidator(_progress("done"))]


class RunRef(_RunFields):
    """受理和重发都只返回只读任务的当前引用。"""

    status: Literal["running", "ended"]


class QuestionRunRef(_RunFields):
    """只有显式装配等待的首问应用才返回待答引用。"""

    status: Literal["running", "waiting_input", "ended"]


_Title = Annotated[_NonBlank, StringConstraints(max_length=TITLE_LIMIT)]


class Session(_Public):
    """时间、标题和最近任务始终来自同一笔当前可见登记。"""

    sessionId: Identifier
    latestRunId: Identifier
    updatedAt: Annotated[str, AfterValidator(_instant), Field(json_schema_extra={"format": "date-time"})]
    title: NotRequired[_Title]


class _PublicProfile(_Public):
    """只认受理时选定的公开三项，禁止把服务端模型标识、连接和计量传给浏览器。"""

    profileId: Identifier
    model: _Title
    effort: Annotated[str, StringConstraints(pattern=EFFORT_PATTERN)]


class _PublicWorkspace(_Public):
    ontologyLabel: NotRequired[_Title]
    profiles: NotRequired[Annotated[list[_PublicProfile], Field(min_length=1)]]
    defaultProfileId: NotRequired[Identifier]


class Sessions(_Public):
    items: Annotated[list[Session], Field(max_length=WINDOW)]
    workspace: NotRequired[_PublicWorkspace]


class _WorkspaceFields(_Public):
    parentRunId: NotRequired[Identifier]
    profile: NotRequired[_PublicProfile]


class SessionRun(QuestionRunRef, _WorkspaceFields):
    """只读任务摘要与五字段受理回执使用不同的封闭模型。"""

    readOnly: Literal[True]
    title: NotRequired[_Title]


class Runs(_Public):
    items: Annotated[list[SessionRun], Field(min_length=1, max_length=WINDOW)]


def workspace_snapshots(model):
    """仅为宿主已经允许的各快照添加会话字段。保留原题型、状态和每层校验，不影响普通入口。"""
    if isinstance(model, TypeAliasType):
        return workspace_snapshots(model.__value__)
    if get_origin(model) is Union:
        return reduce(or_, map(workspace_snapshots, get_args(model)))
    if get_origin(model) is Annotated:
        inner, *checks = get_args(model)
        return Annotated[workspace_snapshots(inner), *checks]
    return new_class(f"Workspace{model.__name__}", (model, _WorkspaceFields))


class _FirstSnapshot(_RunFields):
    """未接入结果底稿前，只公开空目标、空结论。"""

    readOnly: Literal[True]
    goals: Annotated[list, Field(max_length=0)]
    claims: Annotated[list, Field(max_length=0)]


class RunningRun(_FirstSnapshot):
    status: Literal["running"]
    progress: NotRequired[_RunningProgress]


class _OpenGoal(_Public):
    goalId: Identifier
    kind: Literal["fact"]
    coverage: Literal["unknown"]


class AnsweringRun(_RunFields):
    """收到答复即收起问题。在途时只公开原目标，不披露选择、缺口或证据。"""

    status: Literal["running"]
    progress: NotRequired[_RunningProgress]
    readOnly: Literal[True]
    goals: Annotated[list[_OpenGoal], Field(min_length=1, max_length=1)]
    claims: Annotated[list, Field(max_length=0)]


class StoppedRun(_FirstSnapshot):
    status: Literal["ended"]
    endReason: Literal["failed", "rejected"]


class _Snapshot(_RunFields):
    """只公开任务进度和当前核准的目标与结论，不接收原问题或上下文。"""

    readOnly: Literal[True]
    goals: list[_PlainGoal]
    claims: list[_PlainClaim]


class _Stopped(_Snapshot):
    status: Literal["ended"]
    progress: NotRequired[_EndedProgress]
    endReason: Literal["insufficient_evidence", "budget_exhausted", "cancelled", "failed", "rejected"]


class _Guide(_Public):
    """服务端按当前目录给出的短答，不是可回填的事实或模型自由文本。"""

    kind: Literal["greeting", "capabilities", "out_of_scope"]
    text: Annotated[_NonBlank, Field(max_length=400)]


class _DeliveredRun(_RunFields):
    guide: NotRequired[_Guide]
    status: Literal["ended"]
    progress: NotRequired[_EndedProgress]
    endReason: Literal["delivered"]
    readOnly: Literal[True]
    goals: list[Goal]
    claims: list[Claim]


def _check_summary(run):
    """按目标核对本次可见的事实。建议和其他目标的事实都不能支撑摘要或来源数。"""
    goals, claims = run["goals"], run["claims"]
    if "guide" in run and (
        goals or claims or (run["version"], run["lastEventId"]) != (1, 2)
        or "progress" in run or "revisedQuestion" in run
    ):
        raise ValueError("引导只能独立结束一次首问")
    ids = {goal["goalId"] for goal in goals}
    if len(ids) != len(goals) or len({c["claimId"] for c in claims}) != len(claims):
        raise ValueError("目标或结论编号重复")
    facts: dict[str, set[str]] = {}
    for claim in claims:
        if claim["goalId"] not in ids:
            raise ValueError("结论缺少对应的目标")
        if claim["kind"] == "fact":
            facts.setdefault(claim["goalId"], set()).add(claim["claimId"])
    if any(claim["kind"] == "advice" and claim["goalId"] not in facts for claim in claims):
        raise ValueError("核查建议缺少同一目标的事实")
    for goal in goals:
        if "summary" in goal or "sourceCount" in goal:
            visible = facts.get(goal["goalId"])
            if not visible or not visible.issuperset(goal.get("summaryRefs", ())):
                raise ValueError("摘要或来源数缺少对应的可见事实")
    return run


type EndedRun = Annotated[_DeliveredRun, AfterValidator(_check_summary)] | _Stopped


class _FirstEvent(_RunFields):
    """首问或补答后，事件结果仅公布同一目标的交付或证据缺口。"""

    status: Literal["ended"]
    readOnly: Literal[True]


class DeliveredEvent(_FirstEvent):
    endReason: Literal["delivered"]
    goals: Annotated[list[Goal], Field(min_length=1, max_length=1)]
    claims: Annotated[list[Claim], Field(max_length=1)]


class EmptyEvent(_FirstEvent):
    endReason: Literal["insufficient_evidence", "budget_exhausted"]
    goals: Annotated[list[_PlainGoal], Field(min_length=1, max_length=1)]
    claims: Annotated[list, Field(max_length=0)]


type EventRunSnapshot = Annotated[DeliveredEvent, AfterValidator(_check_summary)] | EmptyEvent


class WaitingInputRun(_Snapshot):
    status: Literal["waiting_input"]
    pending: Question


class _Waiting(_RunFields):
    """首问在实例读取前等待一题，只有原目标，不能附带业务断言。"""

    status: Literal["waiting_input"]
    progress: NotRequired[_WaitingProgress]
    readOnly: Literal[True]
    goals: Annotated[list[_PlainGoal], Field(min_length=1, max_length=1)]
    claims: Annotated[list, Field(max_length=0)]


class WaitingEvent(_Waiting):
    pending: Question


class WaitingRestatement(_Waiting):
    pending: TextQuestion


type Run = EndedRun | WaitingInputRun


class _Original(_Public):
    """原问只在显式启用的工作台快照出现。回执和预绑定读取仍使用原来的封闭模型。"""

    question: _NonBlank


class _Rewrite(_Public):
    revisedQuestion: _NonBlank


class _Asked(RunningRun, _Original): ...
class _Confirming(WaitingEvent, _Original): ...
class _Restating(WaitingRestatement, _Original): ...
class _Answered(AnsweringRun, _Original): ...
class _DeliveredQuestion(_DeliveredRun, _Original): ...
class _StoppedQuestion(_Stopped, _Original): ...
class _Rewriting(_Answered, _Rewrite): ...
class _DeliveredRewrite(_DeliveredQuestion, _Rewrite): ...
class _StoppedRewrite(_StoppedQuestion, _Rewrite): ...


def question_snapshots(*, confirm: bool, restate: bool):
    """只给已装配的题型增补展示字段。选择和完整改写都不能借用首问的位置。"""
    snapshots = _Asked | _DeliveredQuestion | _StoppedQuestion
    if confirm or restate:
        snapshots |= _Answered
    if confirm:
        snapshots |= _Confirming
    if restate:
        snapshots |= _Restating | _Rewriting | _DeliveredRewrite | _StoppedRewrite

    def check(run):
        stage = question_stage(run["status"], run["version"], run["lastEventId"])
        revised = run.get("revisedQuestion")
        if stage is None or revised is not None and (
            stage != "answer" or revised.strip() == run["question"].strip()
        ):
            raise ValueError("问题与任务位置不一致")
        return _check_summary(run)

    return Annotated[snapshots, AfterValidator(check)]


class EvidenceField(_Public):
    name: Text
    value: Text
    origin: NotRequired[Text]


class Source(_Public):
    ref: Identifier
    state: Literal["verified"]
    label: Text
    coverage: NotRequired[Text]
    values: list[EvidenceField]
    objectUrl: NotRequired[Annotated[str, StringConstraints(pattern=OBJECT_URL)]]


class _Hop(_Public):
    label: _NonBlank
    refs: _Refs
    focus: NotRequired[Literal[True]]


class VerifiedEvidence(_Public):
    claimId: Identifier
    items: list[Source]
    formula: Text
    limitations: list[Text]
    lineage: NotRequired[Annotated[list[_Hop], Field(min_length=3)]]


def _linked(detail: VerifiedEvidence) -> VerifiedEvidence:
    """每层只能使用当前详情中唯一可辨的原件，不能借用其他断言的引用。"""
    if path := detail.get("lineage"):
        refs = set(_distinct([item["ref"] for item in detail["items"]]))
        used = _distinct([ref for hop in path for ref in hop["refs"]])
        if not refs.issuperset(used) or sum("focus" in hop for hop in path) > 1:
            raise ValueError("路径与核验条目不一致")
    return detail


class ChangedSource(_Public):
    ref: Identifier
    state: Literal["changed", "unavailable", "unverifiable"]


class ChangedEvidence(_Public):
    """只要原件不能全部复核，连旧标签、公式和限制也不能附带。"""

    claimId: Identifier
    items: list[ChangedSource]


type Evidence = Annotated[VerifiedEvidence, AfterValidator(_linked)] | ChangedEvidence


class Problem(_Public):
    title: Text
    status: Annotated[int, Field(ge=400, le=599)]
    code: Text
    requestId: Identifier
    retryable: bool
