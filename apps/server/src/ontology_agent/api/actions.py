"""仅显式装配的行动运行路由。复用任务身份和同源限制，严格拒绝重复 JSON 字段与额外授权输入。"""

import json
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter

from ontology_agent.application import action_decisions, action_dispatch, action_runs, action_snapshot
from ontology_agent.application.action_session import ActionError, ActionSession, ControlledActions, public_ref
from ontology_agent.application.run_creation import RunCreation

from .action_models import ActionEvidence, ActionRun, ActionRunRef, Cancel, Decision, Preparation, Revision
from .read_models import Identifier
from .reads import PROBLEM_RESPONSES, bearer_token, check_get
from .run_creation import _KEY, _check_post, _parse, _unique

_FAILURES = {
    "writes_paused": (503, "已暂停新写入，仍可查看并查证原操作。"),
    "conflict": (409, "任务版本、输入或确认资格已变化，请刷新后核对。"),
    "not_found": (404, "未找到资源。"),
    "forbidden": (403, "当前身份无此操作权限。"),
    "invalid_request": (422, "请核对操作、输入类型和本次提供的选项。"),
    "unavailable": (503, "暂时无法核实行动，请查看任务当前状态。"),
}


def _schema(adapter):
    """请求体在绑定身份后手工解析，内联无环输入声明，避免 FastAPI 提前读取或留下失效引用。"""
    schema = adapter.json_schema()
    definitions = schema.pop("$defs", {})

    def resolve(value):
        if type(value) is list:
            return [resolve(v) for v in value]
        if type(value) is dict:
            if "$ref" in value:
                return resolve(definitions[value["$ref"].split("/")[-1]])
            return {k: resolve(v) for k, v in value.items()}
        return value

    return {"requestBody": {"required": True, "content": {"application/json": {"schema": resolve(schema)}}}}


def _command(model, auth):
    """每条命令共用同一入口校验，凭据和原始解析错误不能进入错误响应。"""
    adapter = TypeAdapter(model)

    async def read(request: Request, response: Response, session: Annotated[ActionSession, Depends(auth)], key: _KEY):
        _check_post(request, response, key)
        try:
            data = json.loads((await request.body()).decode("utf-8"), object_pairs_hook=_unique)
            body = adapter.validate_python(data, strict=True)
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if "context" in body:
                _parse(json.dumps({"question": body["question"], "context": body["context"]}).encode(), session.request)
        except (ValueError, RecursionError, UnicodeError):
            raise HTTPException(422) from None
        return session, key, body

    return {"status_code": 202, "response_model": ActionRunRef, "responses": PROBLEM_RESPONSES,
            "openapi_extra": _schema(adapter)}, Depends(read)


def mount_actions(service: FastAPI, creation: RunCreation, runtime: ControlledActions) -> None:
    """只有同一受信首问服务才能交接父报告。未装配的工作台完全没有这些路由。"""
    if type(runtime) is not ControlledActions or not creation.scope or not creation.historical:
        raise ValueError("行动入口需要受信应用条件与原件复核能力")

    @service.exception_handler(ActionError)
    async def problem(_: Request, exc: ActionError):
        code = exc.code if exc.code in _FAILURES else "unavailable"
        status, title = _FAILURES[code]
        return JSONResponse(
            dict(code=code, title=title, status=status, requestId=public_ref(), retryable=code == "unavailable"),
            status_code=status, media_type="application/problem+json", headers={"Cache-Control": "no-store"},
        )

    def auth(request: Request, token: Annotated[str, Depends(bearer_token)]) -> ActionSession:
        origins = request.headers.getlist("origin")
        if origins and origins != [f"{request.url.scheme}://{request.url.netloc}"]:
            raise HTTPException(403)
        bound = creation.bind(token)
        if not bound:
            raise HTTPException(401)
        return runtime.bind(bound)

    async def view(request: Request, response: Response, session: Annotated[ActionSession, Depends(auth)]):
        await check_get(request, response)
        return session

    prepare, initial = _command(Preparation, auth)
    revise, draft = _command(Revision, auth)
    decide, decision = _command(Decision, auth)
    versioned, current = _command(Cancel, auth)

    @service.post("/api/v1/action-runs", operation_id="prepareActionRun", **prepare)
    async def start(command: Annotated[tuple, initial]):
        return await action_runs.prepare(*command)

    @service.post("/api/v1/runs/{runId}/drafts", operation_id="reviseActionDraft", **revise)
    async def change(runId: Identifier, command: Annotated[tuple, draft]):
        session, key, body = command
        return await action_runs.revise(session, runId, key, body)

    async def accept(tasks, run_id, command, **target):
        """命令先落盘，首个受理者才安排图外唤醒。客户端断开或服务重启仍可依账本接管。"""
        session, key, body = command
        receipt = await action_decisions.register(session, run_id, key, body, **target)
        if receipt.wake:
            tasks.add_task(action_dispatch.wake, session, run_id)
        return receipt.ref

    @service.post("/api/v1/runs/{runId}/proposals/{proposalId}/decisions", operation_id="decideProposal", **decide)
    async def choose(
        runId: Identifier, proposalId: Identifier, command: Annotated[tuple, decision], tasks: BackgroundTasks,
    ):
        return await accept(tasks, runId, command, proposal=proposalId)

    @service.post("/api/v1/runs/{runId}/cancellations", operation_id="cancelRun", **versioned)
    async def stop(runId: Identifier, command: Annotated[tuple, current], tasks: BackgroundTasks):
        return await accept(tasks, runId, command)

    @service.post("/api/v1/runs/{runId}/actions/{intentRef}/checks", operation_id="checkAction", **versioned)
    async def check(
        runId: Identifier, intentRef: Identifier, command: Annotated[tuple, current], tasks: BackgroundTasks,
    ):
        return await accept(tasks, runId, command, intent=intentRef)

    @service.get("/api/v1/action-runs/{runId}", operation_id="getActionRun", responses=PROBLEM_RESPONSES)
    async def get(runId: Identifier, session: Annotated[ActionSession, Depends(view)]) -> ActionRun:
        return await action_snapshot.snapshot(session, runId)

    @service.get("/api/v1/action-runs/{runId}/evidence/{evidenceRef}",
                 operation_id="getActionEvidence", responses=PROBLEM_RESPONSES)
    async def sources(
        runId: Identifier, evidenceRef: Identifier, session: Annotated[ActionSession, Depends(view)],
    ) -> ActionEvidence:
        return await action_snapshot.evidence(session, runId, evidenceRef)
