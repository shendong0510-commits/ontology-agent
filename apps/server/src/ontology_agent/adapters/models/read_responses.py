"""只在显式授权的本机演练派发一次 Responses 只读工具请求，沿用原传输和用量结算。"""

from asyncio import CancelledError
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from functools import partial
from math import isfinite
from time import monotonic_ns, time

import httpx

from ontology_agent.ports.mentions import ModelBudgetExceeded

from .protocol import CONTEXT_WINDOW, EFFORT, MODEL, Reply, Usage, _object
from .read_tools import READ_VERSION, ReadCall, ReadPacket, parse_read_response, read_request
from .responses import ModelAttempt, ResponsesMentions, _ENDPOINT


@dataclass(frozen=True, slots=True, repr=False)
class ReadDispatch:
    """一次提议的领取资格和传输参数。放在当前协程内，不能写入共享适配器或工具上下文。"""

    claim: Callable[[], bool]
    requested_model: str = MODEL
    effort: str = EFFORT
    current: Callable[[], bool] | None = None


read_dispatch: ContextVar[ReadDispatch | None] = ContextVar("read_dispatch", default=None)

# 只有传输适配器知道是否真正派发。授权前的拒绝与收到拒答不能合并。
UNSENT = frozenset({"invalid_config", "invalid_request", "model_budget", "not_authorized"})
READ_OUTCOMES = UNSENT | frozenset({
    "cancelled", "timeout", "transport_error", "http_error", "response_too_large", "unsupported_encoding",
    "invalid_response", "model_mismatch", "effort_mismatch", "invalid_usage", "unexpected_output", "refusal",
    "invalid_output", "failed", "incomplete", "completed", "authorization_changed",
})


@dataclass(frozen=True, slots=True)
class ReadSignal:
    """一次提议只向当前观测窗口交付计时和实际用量。原审计记录、预留量和请求号不进入信号。"""

    sent: bool
    outcome: str
    start_ns: int | None
    end_ns: int | None
    repair: bool
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None


read_observer: ContextVar[Callable[[ReadSignal | None], None] | None] = ContextVar("read_observer", default=None)


def _tick() -> int | None:
    with suppress(Exception, CancelledError):
        return monotonic_ns()
    return None


def _signal(attempt: ModelAttempt, start: int | None, end: int | None, repair: bool) -> ReadSignal | None:
    """取已经结算的标量。计时或结果分类不完整时整项失效，不能把异常文本当类别。"""
    reason, sent, usage = attempt.reason, attempt.sent, attempt.usage
    if type(reason) is not str or reason not in READ_OUTCOMES or type(sent) is not bool:
        return None
    if not sent:
        return ReadSignal(False, reason, None, None, False) if reason in UNSENT and usage is None else None
    if reason in UNSENT or type(start) is not int or type(end) is not int or not 0 <= start <= end:
        return None
    if usage is None:
        return ReadSignal(True, reason, start, end, repair) if reason != "completed" else None
    if type(usage) is not Usage:
        return None
    counts = usage.input_tokens, usage.output_tokens, usage.cached_tokens, usage.reasoning_tokens
    if any(n is not None and type(n) is not int for n in counts):
        return None
    return ReadSignal(True, reason, start, end, repair, *counts)


class TemporaryReadFailure(RuntimeError):
    """只标记已派发的只读模型传输故障。由运行服务决定是否另开尝试，异常不携带供应商原文。"""

    def __init__(self, reason: str, retry_after: float | None):
        super().__init__(reason)
        self.retry_after = retry_after


class ReadOutputLimit(RuntimeError):
    """单次输出额度已耗尽且已结算。沿用已核事实收尾，不重试。"""


def _retry_after(headers: httpx.Headers) -> float | None:
    """只把有效的最短等待秒数交给运行端。无效头不参与决定。"""
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time()
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return seconds if isfinite(seconds) and seconds >= 0 else None


class ResponsesReads(ResponsesMentions):
    """每次派发单独装配。authorize 只核准即将发出的字节，审计和可选的提议留存均限本地。"""

    def __init__(
        self, *, api_key: str, input_budget: int, output_budget: int, max_output_tokens: int,
        timeout: float, authorize: Callable[[bytes], bool], audit: Callable[[ModelAttempt], None] | None = None,
        record: Callable[[tuple[ReadCall, ...]], None] | None = None,
        _transport: httpx.MockTransport | None = None,
    ):
        super().__init__(
            api_key=api_key, input_budget=input_budget, output_budget=output_budget,
            max_output_tokens=max_output_tokens, timeout=timeout, _transport=_transport,
        )
        self._attempt = ModelAttempt(prompt_version=READ_VERSION)
        self._authorize = authorize
        self._audit = audit
        self._record = record
        self._quota_exhausted = False
        self._retry_after = None
        self._repair = False

    def _new_hint(self) -> None:
        self._repair = True

    async def _read(self, response: httpx.Response, parse: Callable[[bytes], Reply]) -> Reply:
        """沿用长度、编码和用量核算。只在此次回包内区分限流与配额用尽，不留存错误细节。"""
        def checked(raw: bytes) -> Reply:
            if response.status_code == 429:
                error = (_object(raw) or {}).get("error")
                quota = ("insufficient_quota", "billing_hard_limit_reached", "quota_exceeded")
                self._quota_exhausted = isinstance(error, dict) and any(
                    error.get(field) in quota for field in ("code", "type")
                )
            return parse(raw)

        if response.status_code == 429 or 500 <= response.status_code < 600:
            self._retry_after = _retry_after(response.headers)
        return await super()._read(response, checked)

    def _temporary(self) -> bool:
        """断连只在已派发且尚无响应状态和用量时允许重试。超时和 HTTP 拒绝按各自规则判断。"""
        attempt = self.attempt
        if attempt.reason == "transport_error":
            return (
                self._disconnected and attempt.sent is True
                and attempt.status_code is None and attempt.usage is None
            )
        status = attempt.status_code or 0
        if attempt.reason == "timeout":
            return status in (0, 200) or 500 <= status < 600
        return attempt.reason == "http_error" and (500 <= status < 600 or status == 429 and not self._quota_exhausted)

    async def __call__(self, packet: ReadPacket) -> tuple[ReadCall, ...]:
        """拒绝前不计发送，进入传输后只结算一次。独立记录不得改写交给运行端的提议。"""
        if self._attempt.reason != "not_started":
            raise ModelBudgetExceeded
        dispatch = read_dispatch.get()
        if dispatch is not None:
            self._attempt = replace(self._attempt, requested_model=dispatch.requested_model, effort=dispatch.effort)
        retry = limited = False
        observe = read_observer.get()
        start = end = None
        try:
            if not self._configured() or not callable(self._authorize):
                self._attempt = replace(self._attempt, reason="invalid_config")
                raise ValueError("invalid_config")
            if (
                type(self._input) is not int or self._input < CONTEXT_WINDOW
                or type(self._output) is not int or self._output < self._limit
            ):
                self._attempt = replace(self._attempt, reason="model_budget")
                raise ModelBudgetExceeded
            client, request = self._prepare(packet)

            def output_limit() -> None:
                nonlocal limited
                limited = True

            parse = partial(
                parse_read_response, max_output_tokens=self._limit, final=packet.final, anchors=packet.anchors,
                requested_model=self._attempt.requested_model, effort=self._attempt.effort, on_output_limit=output_limit,
            )

            def current() -> bool:
                """带引用时即使未选模型档位也必须能核对父轮。回调故障不可放行。"""
                if dispatch is None or dispatch.current is None:
                    return not packet.anchors
                with suppress(Exception):
                    return dispatch.current() is True
                return False

            # 不在核准和发送之间重新编码或等待其他异步操作。失败时释放尚未使用的客户端。
            allowed = False
            try:
                with suppress(Exception):
                    # 组包前可能异步等待，核准字节期间也可能收回组合许可。领取只能消费一次。
                    allowed = (
                        (dispatch is None or dispatch.claim() is True) and self._authorize(request.content) is True
                        and current()
                    )
            finally:
                if not allowed:
                    self._attempt = replace(self._attempt, reason="not_authorized")
                    await client.aclose()
            if not allowed:
                raise PermissionError("not_authorized")
            self._attempt = replace(
                self._attempt, reason="reserved", reserved_input=CONTEXT_WINDOW, reserved_output=self._limit,
            )
            if observe is not None:
                start = _tick()
            try:
                calls = tuple(await self._send(client, request, parse))
            finally:
                if observe is not None:
                    end = _tick()
                # 已经派发的回包仍按实际用量结算。失效后不能留存提议或把失败回包当成可重试。
                if packet.anchors and self._attempt.reason != "cancelled" and not current():
                    self._attempt = replace(self._attempt, reason="authorization_changed")
                    raise PermissionError("not_authorized") from None
            if self._record is not None:
                with suppress(Exception):
                    self._record(deepcopy(calls))
            return calls
        except RuntimeError:
            retry = self._temporary()
            limited = (limited and self.attempt.status_code == 200 and self.attempt.reason == "incomplete"
                       and self._audit is not None)
            if not retry and not limited:
                raise
        finally:
            if observe is not None:
                # 观测故障不能改变审计或重试决定。只包围传输，不计本地留存和回调后处理。
                with suppress(Exception, CancelledError):
                    observe(_signal(self._attempt, start, end, self._repair))
            # 未结算时不能重试，也不能把回包当作已确认的额度耗尽。
            if self._audit is not None:
                try:
                    self._audit(self.attempt)
                except Exception:
                    retry = limited = False
        if limited and current():
            raise ReadOutputLimit(self.attempt.reason)
        if retry:
            raise TemporaryReadFailure(self.attempt.reason, self._retry_after)
        raise RuntimeError(self.attempt.reason)

    def _prepare(self, packet: ReadPacket) -> tuple[httpx.AsyncClient, httpx.Request]:
        """固定端点、禁用环境代理和自动重试。构造异常不能携带原始材料进入诊断。"""
        try:
            body = read_request(
                packet, self._limit, on_repair=self._new_hint if read_observer.get() is not None else None,
                requested_model=self._attempt.requested_model, effort=self._attempt.effort,
            )
            client = httpx.AsyncClient(
                transport=self._transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                timeout=self._timeout, trust_env=False, follow_redirects=False,
            )
            request = client.build_request(
                "POST", _ENDPOINT, json=body,
                headers={"Authorization": f"Bearer {self._key.get_secret_value()}", "Accept-Encoding": "identity"},
            )
            return client, request
        except Exception:
            self._attempt = replace(self._attempt, reason="invalid_request")
        raise ValueError("invalid_request")
