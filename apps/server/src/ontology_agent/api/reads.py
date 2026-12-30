"""装配预绑定任务的两条读取，受控入口共用单一凭据检查、GET 限制和错误响应。"""

import re
from secrets import token_urlsafe
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import TypeAdapter
from starlette.exceptions import HTTPException as StarletteHTTPException

from ontology_agent.application.run_answers import QuestionConflict
from ontology_agent.application.run_reads import ReadRequest, ReadUnavailable, RunReads

from .read_models import Evidence, Identifier, Problem, Run


_ERRORS = {
    401: ("unauthorized", "需要有效凭据"),
    403: ("forbidden", "无此操作权限"),
    404: ("not_found", "未找到资源"),
    405: ("method_not_allowed", "请求方法不允许"),
    409: ("idempotency_conflict", "该命令键已用于其他请求"),
    422: ("invalid_request", "请求参数无效"),
    500: ("internal_error", "服务内部错误"),
    503: ("service_unavailable", "服务暂不可用"),
}
PROBLEM_RESPONSES = {"default": {
    "description": "请求失败",
    "content": {"application/problem+json": {"schema": TypeAdapter(Problem).json_schema()}},
}}


def _problem(status: int, *, allow: str | None = None, stale_question: bool = False) -> JSONResponse:
    """仅使用服务端固定的错误信息。兜底 500 也要独立设置禁止缓存。"""
    code, title = ("question_conflict", "问题或任务状态已变化，请刷新任务") if stale_question else _ERRORS[status]
    body: Problem = {
        "title": title, "status": status, "code": code, "requestId": token_urlsafe(16), "retryable": status == 503,
    }
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if status == 405 and allow:
        headers["Allow"] = allow
    return JSONResponse(body, status_code=status, media_type="application/problem+json", headers=headers)


def visible_result(result: dict | None) -> dict:
    if result is None:
        raise HTTPException(404)
    return result


def install_errors(service: FastAPI) -> None:
    """错误响应只发布固定文案，防止框架回显输入或内部异常。"""

    @service.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, error: StarletteHTTPException):
        # 路由器按匹配路径生成允许的方法。只保留该头，避免透传其他内部信息。
        allow = (error.headers or {}).get("Allow")
        return _problem(error.status_code if error.status_code in _ERRORS else 500, allow=allow)

    @service.exception_handler(RequestValidationError)
    async def invalid(_: Request, error: RequestValidationError):
        return _problem(422)

    @service.exception_handler(QuestionConflict)
    async def stale_question(_: Request, error: QuestionConflict):
        return _problem(409, stale_question=True)

    @service.exception_handler(ReadUnavailable)
    async def unavailable(_: Request, error: ReadUnavailable):
        return _problem(503)

    @service.exception_handler(Exception)
    async def unexpected(_: Request, error: Exception):
        return _problem(500)


_BEARER = HTTPBearer(scheme_name="agentBearer", auto_error=False)


async def bearer_token(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)],
) -> str:
    """框架只取第一项，代理还可能拼接重复头。两种情况都拒绝。"""
    if (
        len(request.headers.getlist("authorization")) != 1 or credentials is None
        or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", credentials.credentials)
    ):
        raise HTTPException(401)
    return credentials.credentials


async def check_get(request: Request, response: Response) -> None:
    """认证后拒绝额外查询和正文。读到首个非空片段就可停止。"""
    if request.scope["query_string"]:
        raise HTTPException(422)
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(422)
    response.headers["Cache-Control"] = "no-store"


def mount_reads(service: FastAPI, reads: RunReads) -> None:
    """只在预绑定任务的受控实例中注册，凭据与授权结果均限定在当前请求内。"""
    def authenticate(token: Annotated[str, Depends(bearer_token)]) -> ReadRequest:
        reader = reads.bind(token)
        if reader is None:
            raise HTTPException(401)
        return reader

    async def checked(
        request: Request, response: Response, reader: Annotated[ReadRequest, Depends(authenticate)],
    ) -> ReadRequest:
        await check_get(request, response)
        return reader

    @service.get("/api/v1/runs/{runId}", operation_id="getRun", responses=PROBLEM_RESPONSES)
    def snapshot(runId: Identifier, reader: Annotated[ReadRequest, Depends(checked)]) -> Run:
        """读取当前获准的任务快照。"""
        return visible_result(reader.read(runId))

    @service.get("/api/v1/runs/{runId}/claims/{claimId}/evidence", operation_id="getEvidence", responses=PROBLEM_RESPONSES)
    def evidence(runId: Identifier, claimId: Identifier, reader: Annotated[ReadRequest, Depends(checked)]) -> Evidence:
        """按本任务的结论编号重新核验依据。"""
        return visible_result(reader.read(runId, claimId))
