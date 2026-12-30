"""按本次用途和地址约束独占 MCP 连接。普通只读入口不接受其他工具。"""

import logging
import math
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

import httpx2
from mcp import Client, RequestTimeoutError
from mcp.client.streamable_http import streamable_http_client

from .contracts import Artifact
from .diagnostics import SdkTrace
from .discovery import _SUPPORTED, ReadAccess, _discover

_PROTOCOL = "2026-07-28"
type HttpStop = Literal[
    "configuration", "budget", "unauthenticated", "forbidden", "redirect", "http_error",
    "timeout", "disconnected", "protocol", "cleanup",
]


@dataclass(slots=True)
class ReadConnection:
    """只保留访问和安全的传输摘要。逻辑请求数和核验结果仍以访问及其追踪为准。"""

    _access: ReadAccess | None = None
    _http_requests: int = 0
    _http_stop: HttpStop | None = None

    @property
    def access(self) -> ReadAccess | None:
        return self._access

    @property
    def http_requests(self) -> int:
        return self._http_requests

    @property
    def http_stop(self) -> HttpStop | None:
        return self._http_stop

    def _stop(self, reason: HttpStop) -> None:
        self._http_stop = self._http_stop or reason
        if self._access is not None:
            self._access.invalidate()


def _endpoint(url: str, path: str, token: str, timeout: float) -> httpx2.URL | None:
    """两种委托各用固定路径。先检查原串，避免 URL 规范化抹掉空查询、用户信息或多余路径。"""
    if (
        not isinstance(url, str) or not re.fullmatch(r"https?://[^/?#@\\\s%]+" + re.escape(path), url)
        or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
        or type(timeout) not in (int, float) or not 0 < timeout < math.inf
    ):
        return None
    try:
        target = httpx2.URL(url)
        host = target.host
    except (httpx2.InvalidURL, ValueError):
        return None
    if not host or (target.port is not None and not 0 < target.port <= 65535):
        return None
    if target.scheme == "http" and host not in ("127.0.0.1", "::1"):
        return None
    return target


@contextmanager
def _private_logs():
    """SDK 调试日志含参数，解析异常可含响应原文。只过滤本次连接及其子任务。"""
    active = ContextVar("platform_read", default=False)
    token = active.set(True)
    loggers = [logging.getLogger(name) for name in (
        "mcp.client.streamable_http", "mcp.shared.jsonrpc_dispatcher", "client",
        "httpx2", "httpcore2.connection", "httpcore2.http11",
    )]

    def outside_connection(record):
        return not active.get()

    for logger in loggers:
        logger.addFilter(outside_connection)
    try:
        yield
    finally:
        active.reset(token)
        for logger in loggers:
            logger.removeFilter(outside_connection)


@dataclass(repr=False)
class _ResponseStream(httpx2.AsyncByteStream):
    """把非正常结束转为单次失败。SDK 收到 SSE 终态会提前关流，不会读到 EOF。"""

    stream: httpx2.AsyncByteStream
    connection: ReadConnection
    sse: bool

    async def __aiter__(self):
        try:
            async for chunk in self.stream:
                yield chunk
            if not self.sse:
                return
            # 有事件 ID 的 SSE 若正常读尽，SDK 会等待后用 GET 续传。
            self.connection._stop("disconnected")
        except (TimeoutError, httpx2.TimeoutException):
            self.connection._stop("timeout")
        except Exception:
            self.connection._stop("disconnected")
        error = httpx2.SSEError if self.sse else httpx2.ReadError
        raise error("平台响应中断")

    async def aclose(self):
        # 只由外层 HTTP 响应关闭底层流。清理异常若逃到 SDK 任务组，会误取消调用方。
        try:
            await self.stream.aclose()
        except Exception:
            self.connection._stop("cleanup")


class _BoundTransport(httpx2.AsyncBaseTransport):
    """授权只在即将投递到已核准端点时附加，不交给 SDK 或响应指定的地址。"""

    def __init__(
        self, target: httpx2.URL, token: str, limit: int, connection: ReadConnection,
        allowed: frozenset[str], once: str | None,
    ):
        self._target = target
        self._token = token
        self._limit = limit
        self._connection = connection
        self._allowed = allowed
        self._once = once
        self._sent = False
        self._http = httpx2.AsyncHTTPTransport(trust_env=False, retries=0)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        state = self._connection
        method = request.headers.get("Mcp-Method")
        name = request.headers.get("Mcp-Name")
        if (
            request.url != self._target or request.method != "POST"
            or request.headers.get("Mcp-Protocol-Version") != _PROTOCOL
            or method not in ("tools/list", "tools/call")
            or (method == "tools/call" and name not in self._allowed)
            or (self._once is not None and method == "tools/call" and (name != self._once or self._sent))
        ):
            state._stop("protocol")
        if state.http_requests >= self._limit:
            state._stop("budget")
        if state.http_stop:
            raise httpx2.RequestError("未获准投递")

        # 即便 SDK 试图在断线或会话失效时重发，图外单项调用在实际投递边界也只有一次。
        if method == "tools/call":
            self._sent = True
        request.headers.pop("cookie", None)
        request.headers["authorization"] = f"Bearer {self._token}"
        state._http_requests += 1
        try:
            response = await self._http.handle_async_request(request)
            status = response.status_code
            if status == 200:
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                if mime in ("application/json", "text/event-stream") and isinstance(
                    response.stream, httpx2.AsyncByteStream
                ):
                    # 只传解码所需的头。禁止保存 Cookie 或按响应头改变下次请求。
                    headers = {"content-type": mime}
                    if encoding := response.headers.get("content-encoding"):
                        headers["content-encoding"] = encoding
                    return httpx2.Response(
                        200, headers=headers,
                        stream=_ResponseStream(response.stream, state, mime == "text/event-stream"),
                    )
                state._stop("protocol")
            elif 300 <= status < 400:
                state._stop("redirect")
            else:
                state._stop({401: "unauthenticated", 403: "forbidden"}.get(status, "http_error"))
            await response.aclose()
        except (TimeoutError, httpx2.TimeoutException):
            state._stop("timeout")
        except Exception:
            state._stop("disconnected")
        finally:
            del request.headers["authorization"]
        raise httpx2.RequestError("平台请求未完成")

    async def aclose(self):
        self._token = ""
        await self._http.aclose()


@asynccontextmanager
async def open_read_access(
    *, url: str, token: str, protocol: str, ontology: str, application: str, version: str,
    artifacts: Mapping[str, Artifact], max_requests: int, timeout: float, trace: SdkTrace | None = None,
) -> AsyncIterator[ReadConnection]:
    """委托方须核准地址、身份、范围和协议。上下文内串行读取，离开后须重新授权和发现。"""
    async with _open_access(
        url=url, token=token, protocol=protocol, ontology=ontology, application=application, version=version,
        artifacts=artifacts, max_requests=max_requests, timeout=timeout, trace=trace, allowed=frozenset(_SUPPORTED),
    ) as state:
        yield state


@asynccontextmanager
async def _open_access(
    *, url: str, token: str, protocol: str, ontology: str, application: str, version: str,
    artifacts: Mapping[str, Artifact], max_requests: int, timeout: float, allowed: frozenset[str],
    trace: SdkTrace | None = None, forbidden: frozenset[str] = frozenset(), once: str | None = None,
) -> AsyncIterator[ReadConnection]:
    """受信装配共用传输和发现逻辑。单项连接可以查目录，只可投递指定操作一次。"""
    state = ReadConnection()
    target = _endpoint(url, "/mcp", token, timeout)
    if type(max_requests) is not int or max_requests <= 0:
        state._stop("budget")
    elif (
        target is None or protocol != _PROTOCOL
        or not all(isinstance(v, str) and v.strip() for v in (ontology, application, version))
        or not isinstance(artifacts, Mapping) or not artifacts
    ):
        state._stop("configuration")
    if state.http_stop:
        yield state
        return

    async def record_timeout(message, call_next):
        # SDK 的请求时钟覆盖整段响应。只用 HTTP 读超时挡不住持续分段的慢流。
        try:
            return await call_next(message)
        except RequestTimeoutError:
            state._stop("timeout")
            raise

    stack = AsyncExitStack()
    with _private_logs():
        try:
            try:
                http = await stack.enter_async_context(httpx2.AsyncClient(
                    transport=_BoundTransport(target, token, max_requests, state, allowed, once), timeout=timeout,
                    trust_env=False, follow_redirects=False, max_redirects=0,
                ))
                transport = streamable_http_client(
                    url, http_client=http, terminate_on_close=False, keep_open_on_network_error=True,
                )
                client = await stack.enter_async_context(Client(
                    transport, mode=_PROTOCOL, cache=None, validate_tool_results=False,
                    read_timeout_seconds=timeout, middleware=[record_timeout],
                ))
                state._access = await _discover(
                    client.session, ontology=ontology, application=application, version=version,
                    artifacts=artifacts, max_requests=max_requests, trace=trace, allowed=allowed, forbidden=forbidden,
                )
                # 首次发现返回之前，响应可能已核实，但连接因关流失败不可继续使用。
                if state.http_stop:
                    state._access.invalidate()
            except Exception:
                state._stop("protocol")
            yield state
        finally:
            if state.access is not None:
                state.access.invalidate()
                state.access._session = None
            # 不把调用方异常交给 SDK 任务组包装，清理失败也不能替换原停因或吞掉取消。
            try:
                await stack.aclose()
            except Exception:
                state._stop("cleanup")
