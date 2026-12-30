"""经固定的 Responses 地址派发一次授权提议。分开记录未结算占用与已核实的实际消耗。"""

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import perf_counter

import httpx
from pydantic import SecretStr

from ontology_agent.ports.mentions import MentionInput, ModelBudgetExceeded

from .protocol import (
    CONTEXT_WINDOW, EFFORT, MAX_OUTPUT_TOKENS, MIN_OUTPUT_TOKENS, MODEL, V1, Reply, Usage,
    request_body, response_parser, supported_version,
)

_ENDPOINT = "https://api.openai.com/v1/responses"
_MAX_BYTES = 1 << 20


@dataclass(frozen=True)
class ModelAttempt:
    """只含安全的排查字段。未取得可信用量时保留预留数，不能当成实际消耗。"""

    reason: str = "not_started"
    sent: bool = False
    requested_model: str = MODEL
    effort: str = EFFORT
    prompt_version: str | None = None
    actual_model: str | None = None
    request_id: str | None = None
    status_code: int | None = None
    elapsed_ms: int | None = None
    reserved_input: int = 0
    reserved_output: int = 0
    usage: Usage | None = None


class ResponsesMentions:
    """服务端独占的一次调用。默认只收原词，事件、条件、名称及各版目标须显式选用对应协议。"""

    def __init__(
        self, *, api_key: str, input_budget: int, output_budget: int, max_output_tokens: int,
        timeout: float, prompt_version: str = V1, _transport: httpx.MockTransport | None = None,
    ):
        self._key = SecretStr(api_key if type(api_key) is str else "")
        self._input = input_budget
        self._output = output_budget
        self._limit = max_output_tokens
        self._timeout = timeout
        self._transport = _transport
        self._disconnected = False
        # 从装配到结算只沿用这份版本记录。未知配置不能原样进入诊断或退回默认版。
        version = prompt_version if supported_version(prompt_version) else None
        self._attempt = ModelAttempt(prompt_version=version)

    @property
    def attempt(self) -> ModelAttempt:
        """返回当前快照。供应商正文、原词、凭据和底层异常均不属于排查字段。"""
        return self._attempt

    @property
    def remaining(self) -> tuple[int, int] | None:
        """返回本份输入、输出余额，供运行端核账。未结算时扣除占用，结算后只扣实际用量。"""
        if any(type(n) is not int or n < 0 for n in (self._input, self._output)):
            return None
        attempt = self._attempt
        if usage := attempt.usage:
            return self._input - usage.input_tokens, self._output - usage.output_tokens
        return self._input - attempt.reserved_input, self._output - attempt.reserved_output

    def _configured(self) -> bool:
        """拒绝空凭据、非法 HTTP 头、无界超时和模型不支持的输出限额。"""
        return (
            re.fullmatch(r"[!-~]+", self._key.get_secret_value()) is not None
            and type(self._timeout) in (int, float) and 0 < self._timeout < math.inf
            and type(self._limit) is int and MIN_OUTPUT_TOKENS <= self._limit <= MAX_OUTPUT_TOKENS
            and (self._transport is None or type(self._transport) is httpx.MockTransport)
        )

    def __call__(self, packet: MentionInput) -> Awaitable[list | dict]:
        """先在同步段验证并预留。调用方收到协程后扣次并立即等待，不在中间插入异步工作。"""
        if self._attempt.reason != "not_started":
            raise ModelBudgetExceeded
        version = self._attempt.prompt_version
        if version is None or not self._configured():
            self._attempt = replace(self._attempt, reason="invalid_config")
            raise ValueError("invalid_config")
        if (
            type(self._input) is not int or self._input < CONTEXT_WINDOW
            or type(self._output) is not int or self._output < self._limit
        ):
            self._attempt = replace(self._attempt, reason="model_budget")
            raise ModelBudgetExceeded

        try:
            body = request_body(packet, self._limit, prompt_version=version)
            parse = response_parser(body, prompt_version=version)
            client = httpx.AsyncClient(
                transport=self._transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                timeout=self._timeout, trust_env=False, follow_redirects=False,
            )
            request = client.build_request(
                "POST", _ENDPOINT, json=body,
                headers={"Authorization": f"Bearer {self._key.get_secret_value()}", "Accept-Encoding": "identity"},
            )
        except Exception:
            self._attempt = replace(self._attempt, reason="invalid_request")
        else:
            # 本实例只能派发一次。占用两项上界直至收到同次请求的可信用量。
            self._attempt = replace(
                self._attempt, reason="reserved", reserved_input=CONTEXT_WINDOW, reserved_output=self._limit,
            )
            return self._send(client, request, parse)
        # 离开 except 后再抛出固定类别，避免 __context__ 暴露原始异常。
        raise ValueError("invalid_request")

    async def _send(
        self, client: httpx.AsyncClient, request: httpx.Request, parse: Callable[[bytes], Reply],
    ) -> list | dict:
        """进入传输后即算一次。即使内容不可用，也要先结算可信用量，推理数不另扣。"""
        started = perf_counter()
        self._disconnected = False
        self._attempt = replace(self._attempt, sent=True, reason="sent")
        try:
            # httpx 的读取超时只限制单次等待，整次收发另有共同截止时间。
            async with asyncio.timeout(self._timeout), client:
                response = await client.send(request, stream=True)
                try:
                    reply = await self._read(response, parse)
                finally:
                    await response.aclose()
        except asyncio.CancelledError:
            reply = Reply("cancelled")
        except (TimeoutError, httpx.TimeoutException):
            reply = Reply("timeout")
        except Exception as exc:
            # 只保留本次建连后的断连标志。建连失败同样记作传输错误，但不能据此重试。
            self._disconnected = isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError))
            reply = Reply("transport_error")
        self._attempt = replace(
            self._attempt, reason=reply.reason, actual_model=reply.actual_model,
            usage=reply.usage, elapsed_ms=round((perf_counter() - started) * 1000),
            reserved_input=0 if reply.usage else CONTEXT_WINDOW,
            reserved_output=0 if reply.usage else self._limit,
        )
        if reply.reason == "cancelled":
            raise asyncio.CancelledError
        if reply.items is None:
            raise RuntimeError(reply.reason)
        return reply.items

    async def _read(self, response: httpx.Response, parse: Callable[[bytes], Reply]) -> Reply:
        """仅接收限长的未压缩回包。状态异常时保留可核的用量，绝不消费片段。"""
        ref = response.headers.get("x-request-id", "")
        self._attempt = replace(
            self._attempt, status_code=response.status_code,
            request_id=ref if re.fullmatch(r"req_[a-f0-9]{32}", ref) else None,
        )
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            return Reply("unsupported_encoding")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > _MAX_BYTES:
                return Reply("response_too_large")
            data.extend(chunk)
        reply = parse(bytes(data))
        if response.status_code != 200:
            return Reply("http_error", reply.actual_model, reply.usage)
        return reply
