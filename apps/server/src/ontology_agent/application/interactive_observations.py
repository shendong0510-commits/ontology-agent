"""单次交互取证的受限区间。执行时只接收局部编号和已知分类，核权后才校验、计算等待与用量。"""

from asyncio import CancelledError, current_task
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic_ns, time_ns

from ontology_agent.adapters.models.protocol import CONTEXT_WINDOW, MAX_OUTPUT_TOKENS
from ontology_agent.adapters.models.read_responses import READ_OUTCOMES, UNSENT, ReadSignal, read_observer
from ontology_agent.adapters.models.read_tools import READ_VERSION, _GAPS, _VALIDATORS
from ontology_agent.adapters.platform import SdkCall


# 这些上限只约束观测占用。每包仍按受信预算和原工具协议执行。
_MAX_CALLBACKS, _MAX_BATCH, _MAX_TOOLS, MAX_SDK = 128, 128, 512, 512
_MAX_INT = 2**63 - 1
_ENDS = {"completed", "failed", "cancelled"}
_RESULTS = {"rejected", "failed", "expired", "budget_exhausted", "cancelled",
            "waiting_input", "insufficient_evidence", "delivered"}
_TERMINAL = {"deliver": "delivered", "clarify": "waiting_input"}
_STATUS = {"ok": "completed", "empty": "empty", "partial": "partial", "invalid": "gap", "selected": "selected"}
_SCOPE_CAUSES = ("binding", "condition", "dependent")
_SERIES = {"calls": MAX_SDK, "models": _MAX_CALLBACKS, "tools": _MAX_TOOLS, "backoffs": _MAX_CALLBACKS}
_WIRE = ("sent", "outcome", "start_ns", "end_ns", "repair", "input_tokens", "output_tokens",
         "cached_tokens", "reasoning_tokens")


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("交互观测不完整")


def _int(value, upper=_MAX_INT, lower=0) -> bool:
    return type(value) is int and lower <= value <= upper


def _in(value, choices) -> bool:
    return type(value) is str and value in choices


def _transport(item: dict) -> None:
    """回调可失败于发送前或成功回包后。仅单次传输本身决定派发、结果和已知用量。"""
    _require(type(item) is dict and item.keys() == set(_WIRE) and all(type(k) is str for k in item))
    sent, reason = item["sent"], item["outcome"]
    _require(type(sent) is type(item["repair"]) is bool and _in(reason, READ_OUTCOMES) and sent == (reason not in UNSENT))
    if sent:
        _require(_int(item["start_ns"]) and _int(item["end_ns"], lower=item["start_ns"]))
    else:
        _require(item["start_ns"] is item["end_ns"] is None and not item["repair"])
    inp, out = item["input_tokens"], item["output_tokens"]
    cached, reasoning = item["cached_tokens"], item["reasoning_tokens"]
    if inp is None:
        _require(out is cached is reasoning is None and reason != "completed")
    else:
        _require(sent and _int(out, MAX_OUTPUT_TOKENS) and _int(inp, CONTEXT_WINDOW - out)
                 and (cached is None or _int(cached, inp)) and (reasoning is None or _int(reasoning, out)))


@dataclass(slots=True)
class ToolActivity:
    """只从实际执行分支接收状态。复用的结果也可能有缺口，两个事实都要保留。"""

    status: str | None = None
    gap: str | None = None
    reused: bool = False
    scope: str | None = None


# 同图的子任务可以共享已进入的工具。另一次领取即使序号相同也不能接收这里的 SDK。
_scope = ContextVar("interactive_tool", default=None)


def reused() -> None:
    """整项命中或仅复用相同条件下的已批列时调用。不能用没有 SDK 请求倒推复用。"""
    if scope := _scope.get():
        scope[2].reused = True


def rejected_range(cause: str) -> None:
    """只记录实际集合读取的拒绝类别，忽略复核或生成纠错候选时的试绑定。"""
    if (scope := _scope.get()) and scope[1]["name"] == "read_set":
        scope[2].scope = cause


class Timeline:
    """一次领取共用一个墙钟锚点，所有等待只读单调时钟。没有授权采集时不创建。"""

    def __init__(self, models: list[dict]):
        self.started_ns, self.origin = time_ns(), monotonic_ns()
        _require(_int(self.started_ns, lower=1) and _int(self.origin))
        self.models = models
        self.tools: list[dict] = []
        self.backoffs: list[dict] = []
        self.sdk: list[tuple[int, int | None]] = []
        self.turn = self.batch = 0
        self.failed = self.closed = False

    def offset(self, tick: int) -> int:
        _require(_int(tick, lower=self.origin))
        return tick - self.origin

    def sdk_start(self, number: int, tick: int) -> None:
        """只补原 SDK 记录缺的起点和所属工具，时长与核验状态仍取原回执。"""
        scope = _scope.get()
        _require(not self.closed and number == len(self.sdk) + 1 and number <= MAX_SDK)
        _require(scope is None or scope[0] is self and "end_ns" not in scope[1])
        self.sdk.append((self.offset(tick), scope[1]["number"] if scope else None))

    @contextmanager
    def _window(self, rows: list[dict], limit: int, **labels):
        """进入时占位，取消或异常也配对收尾。只隔离采集自身的故障，业务异常原样传播。"""
        try:
            _require(not self.failed and not self.closed and len(rows) < limit)
            item = dict(labels, start_ns=self.offset(monotonic_ns()))
            rows.append(item)
        except (Exception, CancelledError):
            self.failed = True
            yield None
            return
        outcome = "failed"
        try:
            yield item
            outcome = "completed"
        except CancelledError:
            outcome = "cancelled"
            raise
        finally:
            try:
                item["end_ns"] = self.offset(monotonic_ns())
                item["outcome"] = item.get("outcome", outcome) if outcome == "completed" else outcome
            except (Exception, CancelledError):
                self.failed = True

    @contextmanager
    def callback(self, number: int, after_sdk: int, retry_index: int):
        """只订阅当次回调窗口。回放没有传输通知，沿用回调事实，不能补造实发。"""
        if retry_index == 0:
            self.turn += 1
            self.batch = 0
        with self._window(
            self.models, _MAX_CALLBACKS, after_sdk=after_sdk, round_number=number, prompt_version=READ_VERSION,
            mode="callback", turn=self.turn, retry_index=retry_index, transport=None,
        ) as row:
            if row is None:
                with read_observer.set(None):
                    yield
                return
            # 回调被异步代码持有时，不能经由它继续保留任务和原始输入。
            task = id(current_task())

            def receive(signal: ReadSignal | None) -> None:
                if self.closed or "end_ns" in row:
                    return
                try:
                    _require(id(current_task()) == task and read_observer.get() is receive and row["transport"] is None)
                    _require(type(signal) is ReadSignal)
                    wire = {key: getattr(signal, key) for key in _WIRE}
                    _transport(wire)
                    if signal.sent:
                        wire.update(start_ns=self.offset(signal.start_ns), end_ns=self.offset(signal.end_ns))
                    row["transport"] = wire
                except (Exception, CancelledError):
                    self.failed = True

            with read_observer.set(receive):
                yield

    def backoff(self, retry_index: int):
        """退避关联预期的下一次尝试。睡眠被取消或醒来后失权，不代表该尝试已经发生。"""
        return self._window(self.backoffs, _MAX_CALLBACKS, turn=self.turn, retry_index=retry_index)

    @contextmanager
    def tool(self, name: str):
        """进入一项就绑定局部编号。工具被拒或任务中止时，后续未执行的项不会产生记录。"""
        self.batch += 1
        if self.batch > _MAX_BATCH or not _in(name, _VALIDATORS):
            self.failed = True
        with self._window(
            self.tools, _MAX_TOOLS, number=len(self.tools) + 1, turn=self.turn, name=name, gap=None, reused=False,
        ) as row:
            if row is None:
                yield None
                return
            activity = ToolActivity()
            with _scope.set((self, row, activity)):
                yield activity
            try:
                if activity.status is None:
                    row["outcome"] = "failed"
                else:
                    _require(_in(activity.status, _STATUS) and (activity.gap is None or _in(activity.gap, _GAPS)))
                    outcome = _STATUS[activity.status]
                    if activity.reused and outcome == "completed":
                        outcome = "reused"
                    row.update(outcome=outcome, gap=activity.gap, reused=activity.reused)
                    if activity.scope is not None:
                        _require(_in(activity.scope, _SCOPE_CAUSES))
                        row["scope"] = activity.scope
            except (Exception, CancelledError):
                self.failed = True

    def seal(self, attempt: dict) -> None:
        """封存前补齐实际停点。中途失租不能把仍在执行的回调、查询或退避算作已结束。"""
        _require(not self.failed and not self.closed)
        self.closed = True
        attempt.update(started_ns=self.started_ns, elapsed_ns=self.offset(monotonic_ns()),
                       tools=self.tools, backoffs=self.backoffs)
        # 序号只能识别中间断项。另存四个长度用于检查尾项丢失，排查副本不带内部标记。
        attempt["_lengths"] = tuple(len(attempt[key]) for key in _SERIES)
        for row, (start, number) in zip(attempt["calls"], self.sdk, strict=True):
            row.update(start_ns=start, end_ns=start + row["elapsed_ns"], tool_number=number)
        for row in self.models:
            row["elapsed_ms"] = (row["end_ns"] - row["start_ns"]) // 1_000_000
        for row in self.tools:
            # 进入交付或澄清只说明完成选择，经最终登记才能宣告这一步完成。
            if row["outcome"] == "selected":
                row["outcome"] = "completed" if attempt["result"] == _TERMINAL[row["name"]] else "failed"
        _require(all("end_ns" in row for row in (*self.tools, *self.backoffs)))


def _fields(row, keys: str) -> None:
    _require(type(row) is dict and row.keys() == set(keys.split()) and all(type(k) is str for k in row))


def _interval(row: dict, elapsed: int) -> None:
    _require(_int(row["start_ns"], elapsed) and _int(row["end_ns"], elapsed, row["start_ns"]))


def _union(rows) -> int:
    """各类等待分别求并集。并发或嵌套的重叠部分只计一次，保留同一时刻开始的不同操作。"""
    total = end = 0
    for start, stop in sorted((r["start_ns"], r["end_ns"]) for r in rows):
        total += max(0, stop - max(end, start))
        end = max(end, stop)
    return total


def _callbacks(models: list[dict], waits: list[dict], calls: list[dict], elapsed: int) -> dict[int, dict]:
    """回调序号按原任务递增，选路轮次在每次执行内重启。只有实际发生的重试才需要前置退避。"""
    turns, slots = {}, {}
    for i, row in enumerate(models):
        _fields(row, "after_sdk round_number prompt_version mode turn retry_index transport "
                     "start_ns end_ns outcome elapsed_ms")
        _interval(row, elapsed)
        turn, retry, after = row["turn"], row["retry_index"], row["after_sdk"]
        _require(_int(turn, _MAX_CALLBACKS, 1) and _int(retry, 2) and _int(after, len(calls))
                 and _in(row["prompt_version"], {READ_VERSION}) and _in(row["mode"], {"callback"})
                 and _in(row["outcome"], _ENDS) and _int(row["round_number"], 2 * _MAX_CALLBACKS, 1)
                 and _int(row["elapsed_ms"]) and row["elapsed_ms"] == (row["end_ns"] - row["start_ns"]) // 1_000_000)
        _require(turn == len(turns) + (retry == 0) and (not retry or retry == turns[turn]["retry_index"] + 1))
        if i:
            prev = models[i - 1]
            _require(row["round_number"] == prev["round_number"] + 1 and after >= prev["after_sdk"]
                     and row["start_ns"] >= prev["end_ns"])
        _require((not after or calls[after - 1]["start_ns"] <= row["start_ns"])
                 and (after == len(calls) or calls[after]["start_ns"] >= row["start_ns"]))
        wire = row["transport"]
        if wire is not None:
            _transport(wire)
            _require(not wire["sent"] or row["start_ns"] <= wire["start_ns"] <= wire["end_ns"] <= row["end_ns"])
        turns[turn] = slots[turn, retry] = row
    pending = {key for key in slots if key[1]}
    for i, wait in enumerate(waits):
        _fields(wait, "turn retry_index start_ns end_ns outcome")
        _interval(wait, elapsed)
        turn, retry = wait["turn"], wait["retry_index"]
        _require(_int(turn, len(turns), 1) and _int(retry, 2, 1) and _in(wait["outcome"], _ENDS))
        _require(not i or waits[i - 1]["end_ns"] <= wait["start_ns"])
        prior = slots[turn, retry - 1]
        _require(prior["outcome"] == "failed" and prior["end_ns"] <= wait["start_ns"])
        if (turn, retry) in pending:
            pending.remove((turn, retry))
            _require(wait["outcome"] == "completed" and wait["end_ns"] <= slots[turn, retry]["start_ns"])
        else:
            _require(prior is models[-1] and wait is waits[-1])
    _require(not pending)
    return turns


def _operations(attempt: dict, turns: dict[int, dict]) -> dict[str, int]:
    """核对 SDK 归属并汇总有直接依据的范围拒绝。旧记录没有分类，不按缺口顺序补猜。"""
    elapsed, tools = attempt["elapsed_ns"], attempt["tools"]
    previous = batch = scope_turn = 0
    counts = dict.fromkeys(_SCOPE_CAUSES, 0)
    for i, row in enumerate(tools, 1):
        classified = type(row) is dict and "scope" in row
        _fields(row, "number turn name gap reused start_ns end_ns outcome" + (" scope" if classified else ""))
        _interval(row, elapsed)
        turn, name, outcome, gap = row["turn"], row["name"], row["outcome"], row["gap"]
        _require(_int(row["number"]) and row["number"] == i and _int(turn, len(turns), max(1, previous))
                 and _in(name, _VALIDATORS) and _in(outcome, _ENDS | {"partial", "empty", "gap", "reused"})
                 and type(row["reused"]) is bool and (gap is None or _in(gap, _GAPS)))
        batch = batch + 1 if previous == turn else 1
        previous = turn
        _require(batch <= _MAX_BATCH and turns[turn]["outcome"] == "completed"
                 and turns[turn]["end_ns"] <= row["start_ns"]
                 and (i == 1 or tools[i - 2]["start_ns"] <= row["start_ns"])
                 and (turn == len(turns) or row["end_ns"] <= turns[turn + 1]["start_ns"]))
        _require((outcome not in {"partial", "gap"} or gap is not None)
                 and (gap is None or outcome in {"partial", "gap", "empty"})
                 and (gap != "needs_total" or name == "deliver")
                 and (gap != "mixed_clarify" or name == "clarify" and outcome == "gap")
                 and (outcome != "reused" or row["reused"])
                 and (not row["reused"] or outcome in {"reused", "partial", "empty"}))
        if classified:
            cause = row["scope"]
            _require(_in(cause, counts) and outcome == "gap")
            if cause == "dependent":
                _require(turn == scope_turn and gap == "missing_source"
                         and name in {"read_set", "measure", "evaluate", "compare", "deliver"})
            else:
                _require(name == "read_set" and gap == "scope_conflict")
                scope_turn = turn
            counts[cause] += 1
        if name in _TERMINAL:
            _require(outcome in _ENDS | {"gap"} and (outcome != "completed" or (
                i == len(tools) and turn == len(turns) and _TERMINAL[name] == attempt["result"]
            )))
        if name == "request_follow_up":
            _require(outcome in _ENDS)
    for i, row in enumerate(attempt["calls"], 1):
        _fields(row, "number operation elapsed_ns responded has_request_id outcome start_ns end_ns tool_number")
        _interval(row, elapsed)
        call = SdkCall(*(row[k] for k in SdkCall._fields))
        _require(call._valid(i) and call.elapsed_ns == row["end_ns"] - row["start_ns"]
                 and (i == 1 or attempt["calls"][i - 2]["start_ns"] <= row["start_ns"]))
        number = row["tool_number"]
        if number is not None:
            _require(_int(number, len(tools), 1) and call.operation != "list_tools")
            owner = tools[number - 1]
            _require(owner["name"] != "request_follow_up" and not owner["reused"]
                     and owner["start_ns"] <= row["start_ns"] <= row["end_ns"] <= owner["end_ns"])
    return counts if scope_turn else {}


def metrics(attempt: dict) -> dict:
    """核验整次封存记录后汇总。只对已报告缓存分项的包求比率，未知用量与已知零分开。"""
    _fields(attempt, "sequence claim_attempt result release calls models started_ns elapsed_ns tools backoffs _lengths")
    elapsed = attempt["elapsed_ns"]
    _require(_int(elapsed) and _int(attempt["started_ns"], _MAX_INT - elapsed, 1)
             and _int(attempt["sequence"], 2, 1) and _int(attempt["claim_attempt"], lower=1)
             and (attempt["release"] is None or _int(attempt["release"], lower=1))
             and _in(attempt["result"], _RESULTS))
    lengths = attempt["_lengths"]
    _require(type(lengths) is tuple and len(lengths) == len(_SERIES))
    for (key, limit), size in zip(_SERIES.items(), lengths, strict=True):
        _require(_int(size, limit) and type(attempt[key]) is list and len(attempt[key]) == size)
    calls, models, tools, waits = (attempt[k] for k in _SERIES)
    turns = _callbacks(models, waits, calls, elapsed)
    scope = _operations(attempt, turns)
    sent = [m["transport"] for m in models if m["transport"] and m["transport"]["sent"]]
    usage = [s for s in sent if s["input_tokens"] is not None]
    cache = [s for s in usage if s["cached_tokens"] is not None]
    reasoning = [s for s in usage if s["reasoning_tokens"] is not None]
    cached = sum(s["cached_tokens"] for s in cache) if cache else None
    basis = sum(s["input_tokens"] for s in cache) if cache else None
    return {
        "turns": len(turns), "callbacks": len(models), "sends": len(sent), "retries": len(models) - len(turns),
        **({"scope": scope} if scope else {}),
        "tools": len(tools), "reused": sum(t["reused"] for t in tools), "gaps": sum(t["gap"] is not None for t in tools),
        "repair_turns": len({m["turn"] for m in models if m["transport"] and m["transport"]["repair"]}),
        "execution_ns": elapsed, "callback_ns": _union(models), "model_ns": _union(sent),
        "sdk_ns": _union(calls), "backoff_ns": _union(waits), "usage_packets": len(usage),
        "input_tokens": sum(s["input_tokens"] for s in usage) if usage else None,
        "output_tokens": sum(s["output_tokens"] for s in usage) if usage else None,
        "reasoning_tokens": sum(s["reasoning_tokens"] for s in reasoning) if reasoning else None,
        "cache_packets": len(cache), "cached_tokens": cached, "cache_input_tokens": basis,
        "cache_ratio": cached / basis if basis else None,
    }
