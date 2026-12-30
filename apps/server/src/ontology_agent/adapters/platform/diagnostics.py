"""为一次独占访问保留受限的 SDK 调用记录。计时和存储均不参与业务判定。"""

from asyncio import CancelledError
from collections.abc import Callable
from time import monotonic_ns
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from .discovery import ReadAccess


_OPERATIONS = {
    "list_tools", "list_definitions", "get_definitions", "search_definitions", "get_rule", "get_measure",
    "get_measure_v2", "get_measure_v3", "lookup_objects", "query_objects", "call_function",
}
_OUTCOMES = {
    "verified", "cancelled", "protocol", "invalidated", "contract", "rejected", "invalid_cursor",
    "unauthenticated", "forbidden", "snapshot_expired", "data_not_ready", "state_conflict", "data_unavailable",
}


class SdkCall(NamedTuple):
    """单次核验通过只说明本次调用有效。工具发现没有平台请求号，标志为 None。"""

    number: int
    operation: str
    elapsed_ns: int
    responded: bool
    has_request_id: bool | None
    outcome: str

    def _valid(self, number: int) -> bool:
        """只允许固定分类与原生标量，防止损坏的记录夹带原文。"""
        if not (
            type(self.number) is int and self.number == number
            and type(self.operation) is str and self.operation in _OPERATIONS
            and type(self.outcome) is str and self.outcome in _OUTCOMES
            and type(self.elapsed_ns) is int and self.elapsed_ns >= 0
            and type(self.responded) is bool
            and (self.has_request_id is None if self.operation == "list_tools" else type(self.has_request_id) is bool)
        ):
            return False
        if not self.responded:
            return not self.has_request_id and self.outcome in ("cancelled", "protocol", "invalidated")
        if self.operation == "list_tools":
            return self.outcome in ("verified", "protocol", "contract", "invalid_cursor", "invalidated")
        if not self.has_request_id:
            return self.outcome in ("protocol", "contract", "invalidated")
        return self.outcome != "cancelled"


class SdkTrace:
    """由受信调用方在发现前创建，只绑定一次。无需持有会话、授权或业务原件。"""

    def __init__(
        self, *, started: Callable[[int, str], None] | None = None, collect: bool = True,
        timed: Callable[[int, int], None] | None = None,
    ):
        self._started = started
        self._timed = timed
        self._collect = collect
        self._expected: int | None = None
        self._failed = False
        self._calls: dict[int, SdkCall] = {}

    def _bind(self, access: ReadAccess) -> None:
        """重用容器可能混入上一任务的记录。只停用采集，访问仍按原额度执行。"""
        if self._expected is None:
            self._expected = 0
            access._trace = self
        else:
            self._failed = True

    def detach(self) -> None:
        """访问退出后不再持有运行端回调。已完成的独立记录仍可按原授权核对。"""
        self._started = None
        self._timed = None

    def snapshot(self, access: ReadAccess | None = None) -> tuple[SdkCall, ...] | None:
        """任务排查时传入原访问。仅发现中途取消、未返回访问时可从外层直接核对。"""
        try:
            if (
                self._collect is not True or self._failed is not False
                or type(self._expected) is not int or len(self._calls) != self._expected
            ):
                return None
            if access is not None and (access._trace is not self or access.requests != self._expected):
                return None
            calls = tuple(self._calls[i] for i in range(1, self._expected + 1))
            if all(type(call) is SdkCall and call._valid(i) for i, call in enumerate(calls, 1)):
                return calls
        except (Exception, CancelledError):
            # 缺项或记录损坏时不能返回看似完整的子序列。
            return None
        return None


class SdkTimer:
    """扣额后与单次 SDK 等待配对。计时结束后仍须等本层核验完成才写入结果。"""

    def __init__(self, access: ReadAccess, operation: str):
        trace = getattr(access, "_trace", None)
        self._trace = trace if type(trace) is SdkTrace else None
        self._number = access.requests
        self._operation = operation
        self.has_request_id = None if operation == "list_tools" else False
        self.outcome = "protocol"

    def __enter__(self):
        if self._trace is not None:
            try:
                # 此时调用已扣额，参数与调用资格都已核过。阶段通知本身不计入 SDK 等待。
                if self._trace._started is not None:
                    self._trace._started(self._number, self._operation)
                # 只需业务进展或计时已经失效时，仍可报告真实阶段，不再保留技术明细。
                if self._trace._collect is not True or self._trace._failed is not False:
                    self._trace = None
                    return
                self._trace._expected = self._number
                self._start = monotonic_ns()
                # 交互取证在发起的协程绑定工具归属。复用同一次读钟，不按响应先后猜测父项。
                if self._trace._timed is not None:
                    self._trace._timed(self._number, self._start)
            except (Exception, CancelledError):
                self._trace._failed = True
                self._trace = None

    def __exit__(self, exc_type, exc, tb):
        if self._trace is not None:
            try:
                end = monotonic_ns()
                if type(end) is not int or type(self._start) is not int:
                    self._trace._failed = True
                    return
                self._elapsed = end - self._start
                self._responded = exc_type is None
                if isinstance(exc, CancelledError):
                    self.outcome = "cancelled"
            except (Exception, CancelledError):
                self._trace._failed = True

    def store(self) -> None:
        """异常和取消也结束已扣额的这一项。任何采集失败均放弃整份记录，不影响原异常。"""
        if self._trace is not None:
            try:
                if self._trace._failed is not False:
                    return
                call = SdkCall(
                    self._number, self._operation, self._elapsed, self._responded, self.has_request_id, self.outcome,
                )
                if not call._valid(self._number):
                    self._trace._failed = True
                    return
                self._trace._calls[self._number] = call
            except (Exception, CancelledError):
                self._trace._failed = True
