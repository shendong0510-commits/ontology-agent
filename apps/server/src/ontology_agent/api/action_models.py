"""受控行动的封闭输入与公开投影。内部账本、平台请求和鉴权原文均没有对应的 HTTP 字段。"""

from typing import Annotated, Literal, NotRequired

from pydantic import AfterValidator, Field

from .read_models import ChangedSource, Identifier, Position, Text, _NonBlank, _Public, _Refs, _RunFields, _instant

_Time = Annotated[str, AfterValidator(_instant), Field(json_schema_extra={"format": "date-time"})]


class ManualPreparation(_Public):
    """新建或在授权会话手选。context 仍由当前应用独立完整核对。"""

    purpose: Literal["prepare"]
    question: Annotated[_NonBlank, Field(max_length=4000)]
    context: NotRequired[dict[_NonBlank, _NonBlank]]
    sessionId: NotRequired[Identifier]


class FromAnswer(_Public):
    """接续时只能提交历史引用，不接收待执行的对象、数量、题面或范围。"""

    purpose: Literal["prepare"]
    parentRunId: Identifier
    sessionId: Identifier
    parentClaimId: NotRequired[Identifier]


type Preparation = ManualPreparation | FromAnswer


class _Selected(_Public):
    parameterRef: Identifier
    optionRef: Identifier


class _Scalar(_Public):
    parameterRef: Identifier
    value: _NonBlank | bool


class ActionInput(_Public):
    itemRef: NotRequired[Identifier]
    actionRef: Identifier
    fields: list[_Selected | _Scalar]


class _Search(_Public):
    actionRef: Identifier
    parameterRef: Identifier
    text: Annotated[_NonBlank, Field(max_length=200)]


class _Inputs(_Public):
    expectedVersion: Position
    itemRef: NotRequired[Identifier]
    items: Annotated[list[ActionInput], Field(min_length=1)]


class _Select(_Inputs):
    mode: Literal["select"]
    lookup: NotRequired[_Search]


class _Preview(_Inputs):
    mode: Literal["preview"]


class _Edit(_Public):
    expectedVersion: Position
    mode: Literal["edit"]
    itemRef: Identifier


type Revision = _Edit | _Select | _Preview


class Cancel(_Public):
    expectedVersion: Position


class Decision(Cancel):
    proposalVersion: Position
    decision: Literal["confirm", "reject"]


class _Option(_Public):
    label: Text
    optionRef: Identifier


class _Parameter(_Public):
    name: Text
    parameterRef: Identifier
    kind: Literal["object", "text", "decimal", "integer", "boolean", "timestamp", "date", "choice"]
    required: bool
    hint: NotRequired[Text]
    unit: NotRequired[Text]
    hasDefault: NotRequired[bool]
    preservesOnOmit: NotRequired[bool]
    lookupAllowed: NotRequired[bool]
    dependsOn: NotRequired[Identifier]
    options: NotRequired[list[_Option]]


class _Action(_Public):
    name: Text
    effect: Text
    actionRef: Identifier
    parameters: list[_Parameter]


def _references(action: _Action) -> _Action:
    """候选只能依赖本表单同行动中的其他对象。旧稿省略交互提示时仍然可读。"""
    params = action["parameters"]
    kinds = {p["parameterRef"]: p["kind"] for p in params}
    if len(kinds) != len(params):
        raise ValueError("行动参数引用不唯一")
    for param in params:
        if param["kind"] != "object" and ("lookupAllowed" in param or "dependsOn" in param):
            raise ValueError("只有对象参数可声明检索方式")
        if start := param.get("dependsOn"):
            if start == param["parameterRef"] or kinds.get(start) != "object" or param.get("lookupAllowed") is not False:
                raise ValueError("候选起点不属于当前行动")
    return action


class _Prefill(_Public):
    source: Text
    input: ActionInput


class ActionEditor(_Public):
    actions: list[Annotated[_Action, AfterValidator(_references)]]
    items: list[ActionInput]
    timeZone: NotRequired[_NonBlank]
    prefills: NotRequired[list[_Prefill]]


class _Value(_Public):
    name: Text
    value: Text
    unit: NotRequired[Text]
    origin: NotRequired[Text]


class _Source(_Public):
    ref: Identifier
    state: Literal["verified"]
    label: Text
    values: list[_Value]
    release: NotRequired[Text]
    observedAt: NotRequired[_Time]
    coverage: NotRequired[Text]


class _Available(_Public):
    evidenceRef: Identifier
    items: Annotated[list[_Source], Field(min_length=1)]
    formula: NotRequired[Text]
    limitations: NotRequired[list[Text]]


class _Unavailable(_Public):
    evidenceRef: Identifier
    items: Annotated[list[ChangedSource], Field(min_length=1)]


type ActionEvidence = _Available | _Unavailable


class _Change(_Public):
    name: Text
    before: NotRequired[str | None]
    unit: NotRequired[Text]


class _Generated(_Change):
    atSubmission: Literal[True]


class _ValueChange(_Change):
    after: str | None


class Proposal(_Public):
    """待确认时才展示预计变化，提交时生成的值不带 after。"""

    itemRef: Identifier
    proposalId: Identifier
    proposalVersion: Position
    expiresAt: _Time
    action: Text
    effect: Text
    target: Text
    parameters: list[_Value]
    changes: list[_Generated | _ValueChange]
    conditions: list[Text]
    evidenceRefs: _Refs


class _Item(_Public):
    itemRef: Identifier
    action: NotRequired[Text]
    effect: NotRequired[Text]
    target: NotRequired[Text]
    message: NotRequired[Text]
    proposalId: NotRequired[Identifier]
    intentRef: NotRequired[Identifier]
    confirmationExpiresAt: NotRequired[_Time]
    lastCheckedAt: NotRequired[_Time]
    checkState: NotRequired[Literal["checking", "unknown", "unavailable", "verified"]]
    parameters: NotRequired[list[_Value]]
    parameterErrors: NotRequired[list[_Value]]
    conditions: NotRequired[list[Text]]
    withheld: NotRequired[list[Text]]
    evidenceRefs: NotRequired[list[Identifier]]


class _LocalItem(_Item):
    state: Literal["drafted", "validated", "confirmed", "expired", "cancelled"]


class _UnsettledItem(_Item):
    state: Literal["submitting", "unknown"]
    intentRef: Identifier


class _RejectedItem(_Item):
    state: Literal["invalid"]
    operationId: Text


class _AppliedItem(_Item):
    state: Literal["applied"]
    operationId: Text
    appliedAt: _Time
    changes: list[_ValueChange]


class ActionRunRef(_RunFields):
    readOnly: Literal[False]
    status: Literal["running", "waiting_input", "waiting_confirmation", "confirmed", "reconciling", "ended"]


class ActionRun(_Public):
    ref: ActionRunRef
    readOnly: Literal[False]
    question: Text
    parentRunId: NotRequired[Identifier]
    writesEnabled: bool
    items: list[_LocalItem | _UnsettledItem | _RejectedItem | _AppliedItem]
    message: NotRequired[Text]
    editor: NotRequired[ActionEditor]
    proposal: NotRequired[Proposal]
    endReason: NotRequired[Literal["completed", "cancelled", "expired", "failed"]]
