"""受控首问的 HTTP 接入。先确认操作许可，再解析严格 JSON，最后在工作线程内受理或读取。"""

import json
import re
from typing import Annotated, Literal, NotRequired, TypedDict

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from jsonschema import FormatChecker
from pydantic import Field, StringConstraints, TypeAdapter, ValidationError, WrapValidator, with_config

from ontology_agent.application.run_answers import AnswerRequest, InvalidChoice
from ontology_agent.application.run_creation import FirstQuestion, RunConflict, RunCreation, RunRequest
from ontology_agent.application.workspace_scope import InvalidScope
from ontology_agent.application.workspace_sessions import WorkspaceCommand, WorkspaceDenied, WorkspaceSessions

from .read_models import (
    AnsweringRun, EndedRun, EventRunSnapshot, Evidence, Identifier, Position, QuestionRunRef, RunningRun, RunRef, StoppedRun,
    Runs, Sessions, WaitingEvent, WaitingRestatement, question_snapshots, workspace_snapshots,
)
from .reads import PROBLEM_RESPONSES, bearer_token, check_get, visible_result


_FORBIDDEN = ("actor", "userId", "application", "clientId", "role", "token", "tools", "approval", "readOnly", "thread_id")
_CONTEXT_SCHEMA = {
    "description": "只接收当前应用声明且获准的条件，时点按 date-time 校验。",
    "propertyNames": {"not": {"enum": _FORBIDDEN}},
    "properties": {"asOf": {"type": "string", "format": "date-time"}, "scope": {"type": "string", "minLength": 1}},
}
_DATE_TIME = FormatChecker(formats=["date-time"])
_TEXT = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
_KEY = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[^,\x00-\x1f\x7f]+$")]


@with_config(strict=True, extra="forbid")
class CreateRun(TypedDict):
    """只开放新会话首问，不能传入已存在的会话、父任务或身份。"""

    question: _TEXT
    readOnly: NotRequired[Annotated[Literal[True], Field(default=True)]]
    context: NotRequired[Annotated[dict[str, _TEXT], Field(json_schema_extra=_CONTEXT_SCHEMA)]]


_BODY = TypeAdapter(CreateRun)


class CreateWorkspaceRun(CreateRun):
    """仅在核准会话的内存工作台上接受成对的会话和父任务引用。"""

    sessionId: NotRequired[Identifier]
    parentRunId: NotRequired[Identifier]


_WORKSPACE = TypeAdapter(CreateWorkspaceRun)


class CreateProfileRun(CreateWorkspaceRun):
    """只有明确装配可选组合的工作台接收单个公开标识。"""

    profileId: NotRequired[Identifier]


_PROFILED = TypeAdapter(CreateProfileRun)


@with_config(strict=True, extra="forbid")
class Answer(TypedDict):
    """正文必须且只能选择一种答复方式，查重保留原始表示。"""

    expectedVersion: Position
    choiceId: NotRequired[Identifier]
    text: NotRequired[_TEXT]


_ANSWER = TypeAdapter(Answer)


def _with_progress(snapshot, validate):
    """附带进展若已损坏，退回严格核验过的业务快照。其余字段照常拒绝，不能放宽。"""
    try:
        return validate(snapshot)
    except ValidationError:
        if type(snapshot) is not dict or "progress" not in snapshot:
            raise
        return validate({key: value for key, value in snapshot.items() if key != "progress"})


def _check_post(request: Request, response: Response, key: str) -> None:
    """独立头和代理合并的多值头都要拒绝。只解析单一的 UTF-8 JSON 正文。"""
    content = request.headers.getlist("content-type")
    if (
        request.scope["query_string"] or len(request.headers.getlist("idempotency-key")) != 1 or not key.strip()
        or len(content) != 1 or not re.fullmatch(
            r'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:"utf-8"|utf-8))?',
            content[0].strip(), re.IGNORECASE | re.ASCII,
        )
    ):
        raise HTTPException(422)
    response.headers["Cache-Control"] = "no-store"


def _unique(pairs: list[tuple[str, object]]) -> dict:
    """在转换成字典时逐层拒绝重复成员，避免外层和条件各自出现两种解释。"""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _parse(data: bytes, bound: RunRequest, *, body_model: TypeAdapter = _BODY) -> FirstQuestion | WorkspaceCommand:
    """只验证格式与当前条件声明，保留空格、字形和时点原值供后续核对。"""
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        # Python 中 1 和 True 等值，不能让数字借字面量校验成为只读许可。
        if not isinstance(raw, dict) or raw.get("readOnly", True) is not True:
            raise ValueError
        body = body_model.validate_python(raw)
        conditions = body.get("context", {})
        # 原属性入口仅接受可选观察时点。显式声明的整组条件还要在受理前独立核准。
        if bound.service.scope is not None:
            if conditions.keys() != bound.service.scope.fields.keys():
                raise ValueError
        elif bound.service.property_review is not None and conditions.keys() - {"asOf"}:
            raise ValueError
        # PostgreSQL 的 text 和 jsonb 无法表示 NUL，不能截断原话后受理。
        if "\x00" in body["question"]:
            raise ValueError
        for name, value in conditions.items():
            kind = bound.principal.context_fields.get(name)
            if name in _FORBIDDEN or kind not in ("text", "date-time") or "\x00" in name or "\x00" in value:
                raise ValueError
            # 格式库的行尾匹配允许末尾换行。时点必须整串有效，不能修剪后替用户改值。
            if (name == "asOf" or kind == "date-time") and (
                value != value.strip() or not _DATE_TIME.conforms(value, "date-time")
            ):
                raise ValueError
        question = FirstQuestion(body["question"], conditions)
        if body_model is not _BODY:
            if ("sessionId" in body) != ("parentRunId" in body):
                raise ValueError
            return WorkspaceCommand(question, body.get("sessionId"), body.get("parentRunId"), body.get("profileId"))
        return question
    except (ValueError, RecursionError):
        raise HTTPException(422) from None


def mount_creation(service: FastAPI, creation: RunCreation, *, sessions: WorkspaceSessions | None = None) -> None:
    """首问独立绑定当前主体。提供来源复核时才开放相应结果和详情。框架不预读正文。"""

    def authorize(request: Request, token: Annotated[str, Depends(bearer_token)]) -> RunRequest:
        bound = creation.bind(token)
        if bound is None:
            raise HTTPException(401)
        principal = bound.principal
        if "questionId" in request.path_params:
            allowed = principal.can_answer
        else:
            allowed = principal.can_create if request.method == "POST" else principal.can_read
        if allowed is not True:
            raise HTTPException(403)
        return bound

    body_model = _BODY
    if sessions is not None:
        body_model = _PROFILED if sessions.store.profiles else _WORKSPACE

    async def checked_body(
        request: Request, response: Response, bound: Annotated[RunRequest, Depends(authorize)],
        key: _KEY,
    ) -> tuple[RunRequest, str, FirstQuestion | WorkspaceCommand]:
        _check_post(request, response, key)
        return bound, key, _parse(await request.body(), bound, body_model=body_model)

    schema = body_model.json_schema()
    if sessions is not None:
        schema["dependentRequired"] = {"sessionId": ["parentRunId"], "parentRunId": ["sessionId"]}
    if creation.scope is not None:
        fields = creation.scope.fields
        if fields.keys() & set(_FORBIDDEN):
            raise ValueError("条件声明含保留字段")
        # OpenAPI 只公开输入格式，不能把当前用户的许可值当作枚举或默认值。
        schema["required"].append("context")
        context = schema["properties"]["context"]
        context["properties"] = {
            name: {"type": "string", "format": "date-time"} if kind == "date-time"
            else {"type": "string", "minLength": 1, "pattern": r"\S"}
            for name, kind in fields.items()
        }
        context["required"] = list(fields)
        context["additionalProperties"] = False
    elif creation.property_review is not None:
        context = schema["properties"]["context"]
        context["properties"].pop("scope")
        context["additionalProperties"] = False
        if sessions is not None:
            schema["required"].append("context")
            context["required"] = ["asOf"]

    @service.post(
        "/api/v1/runs", operation_id="createRun", status_code=202, responses=PROBLEM_RESPONSES,
        response_model=QuestionRunRef if creation.accepts_questions else RunRef,
        openapi_extra={"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}},
    )
    def submit(command: Annotated[tuple[RunRequest, str, FirstQuestion | WorkspaceCommand], Depends(checked_body)]) -> dict:
        """只返回已经登记且当前可见的任务引用。"""
        bound, key, question = command
        try:
            if sessions is not None:
                return sessions.submit(bound, key, question)
            return visible_result(bound.submit(key, question))
        except InvalidScope:
            raise HTTPException(422) from None
        except RunConflict:
            raise HTTPException(409) from None

    async def checked_read(
        request: Request, response: Response, bound: Annotated[RunRequest, Depends(authorize)],
    ) -> RunRequest:
        path = request.scope["path"].encode()
        if sessions is not None and path.startswith(b"/api/v1/sessions") and request.scope.get("raw_path", path) != path:
            raise HTTPException(422)
        await check_get(request, response)
        return bound

    snapshots = RunningRun | EndedRun if creation.property_review is not None else RunningRun | StoppedRun
    if creation.answers is not None:
        snapshots |= AnsweringRun

        async def answer_bytes(request: Request) -> bytes:
            # 先收齐原始字节。任务和原键在等待正文之后再一起查，避免回查返回接收前的旧位置。
            return await request.body()

        schema = _ANSWER.json_schema() | {"oneOf": [{"required": ["text"]}, {"required": ["choiceId"]}]}

        @service.post(
            "/api/v1/runs/{runId}/questions/{questionId}/answers", operation_id="answerQuestion",
            status_code=202, responses=PROBLEM_RESPONSES, response_model=QuestionRunRef,
            openapi_extra={"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}},
        )
        def answer(
            request: Request, response: Response, runId: Identifier, questionId: Identifier, key: _KEY,
            bound: Annotated[RunRequest, Depends(authorize)], data: Annotated[bytes, Depends(answer_bytes)],
        ) -> dict:
            """收到补答只公布当前引用，选择是否成立由运行端另行核实。"""
            opened = AnswerRequest.open(bound, runId, questionId, key)
            if opened is None:
                raise HTTPException(404)
            _check_post(request, response, key)
            try:
                raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
                body = _ANSWER.validate_python(raw)
                if len(body) != 2 or "\x00" in body.get("text", ""):
                    raise ValueError
            except (ValueError, RecursionError):
                raise HTTPException(422) from None
            try:
                return visible_result(opened.submit(body))
            except InvalidChoice:
                raise HTTPException(422) from None
            except RunConflict:
                raise HTTPException(409) from None

    if creation.display is not None or creation.confirm is not None:
        snapshots |= WaitingEvent
    if creation.restate is not None:
        snapshots |= WaitingRestatement
    if creation.reads_events and creation.property_review is None:
        snapshots |= EventRunSnapshot
    if creation.questions is not None:
        snapshots |= question_snapshots(confirm=creation.confirm is not None, restate=creation.restate is not None)
    if sessions is not None:
        snapshots = workspace_snapshots(snapshots)

        def listing(bound: RunRequest, session_id: str | None = None) -> dict:
            try:
                return visible_result(sessions.listing(bound, session_id))
            except WorkspaceDenied:
                raise HTTPException(403) from None

        @service.get("/api/v1/sessions", operation_id="listSessions", responses=PROBLEM_RESPONSES)
        def list_sessions(bound: Annotated[RunRequest, Depends(checked_read)]) -> Sessions:
            """只读本人当前可见的最近会话，不触发执行或重读原件。"""
            return listing(bound)

        @service.get("/api/v1/sessions/{sessionId}/runs", operation_id="listRuns", responses=PROBLEM_RESPONSES)
        def list_runs(sessionId: Identifier, bound: Annotated[RunRequest, Depends(checked_read)]) -> Runs:
            """没有可见任务的会话与不存在的会话一样处理。"""
            return listing(bound, sessionId)

    if creation.progress is not None:
        snapshots = Annotated[snapshots, WrapValidator(_with_progress)]

    if creation.reads_events or creation.property_review is not None:
        @service.get("/api/v1/runs/{runId}/claims/{claimId}/evidence", operation_id="getEvidence", responses=PROBLEM_RESPONSES)
        def evidence(runId: Identifier, claimId: Identifier, bound: Annotated[RunRequest, Depends(checked_read)]) -> Evidence:
            """按本次身份重新核实原登记，可直接访问。"""
            return visible_result(bound.read(runId, claimId))

    @service.get("/api/v1/runs/{runId}", operation_id="getRun", responses=PROBLEM_RESPONSES, response_model=snapshots)
    def snapshot(runId: Identifier, bound: Annotated[RunRequest, Depends(checked_read)]) -> dict:
        """只读取当前获准的快照，不推进任务或分派待办。"""
        return visible_result(bound.read(runId, sessions=sessions))
