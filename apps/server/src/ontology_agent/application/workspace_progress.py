"""把独占执行中的真实调用投影成业务阶段。按输入修订单独保存有限的技术记录，查看时另核排查权。"""

from asyncio import CancelledError
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from time import monotonic_ns

from ontology_agent.adapters.models import available, inline
from ontology_agent.adapters.models.protocol import (
    BOUNDED_VERSIONS, FEEDBACK, INLINE_VERSIONS, MEASURE_VERSIONS, MODEL, _model, discovery_round_limit,
)
from ontology_agent.adapters.models.read_responses import READ_OUTCOMES, read_observer
from ontology_agent.adapters.platform import ReadAccess, SdkTrace
from ontology_agent.adapters.platform.discovery import _DATA_TOOLS, _DIRECTORY_TOOLS

from .event_delivery import DeliveryAccess, DeliveryOwner
from .interactive_observations import MAX_SDK, Timeline, ToolActivity, metrics
from .read_diagnostics import DiagnosticAccess


type Diagnose = Callable[[str, DeliveryOwner, str], DiagnosticAccess | None]
_MODEL_RESULTS = {
    *READ_OUTCOMES, "not_started", "reservation_unknown", "settlement_unknown",
    "replay_error", "replay_missing", "replay_mismatch", "replayed", "invalid_proposal", *inline.FAILURES,
}
_BINDING_FAILURES = {
    "inline_quote", "inline_conflict", "inline_direction", "inline_target", "inline_limit",
    "inline_batch", "inline_number", "inline_binding", *available.ROUTE_ISSUES,
}
_STOPPED = {"rejected", "failed", "expired", "budget_exhausted", "cancelled"}
_ACTIVITIES = {"measure", "evaluate", "compare"}
_STEP_LIMIT = 32


def _elapsed_ms(start: int | None, end: int | None) -> int | None:
    """单步和全程分别从单调时钟边界下取整。缺读、倒退或超出安全整数范围时省略。"""
    if start is None or end is None:
        return None
    elapsed = (end - start) // 100_000_000 * 100
    return elapsed if 0 <= elapsed < 2**53 else None


@dataclass
class Progress:
    """由登记锁保护。只保留最近 32 步，不保存命中情况或任何曾经可见的业务文字。"""

    detailed: bool = False
    sequence: int = 0
    steps: list[dict] = field(default_factory=list)
    _started_ns: int | None = None
    _first_ns: int | None = None
    _total_ms: int | None = None

    def _now(self) -> int | None:
        """计时异常省略相邻区间和全程用时，不影响阶段和业务结果。"""
        if self.detailed:
            try:
                now = monotonic_ns()
                if type(now) is int and now >= 0:
                    return now
            except (Exception, CancelledError):
                pass
        return None

    def _close(self, status: str, now: int | None) -> None:
        """只关闭当前活动。已登记的待答步骤没有运行中的时钟，续查不会计入人工等待。"""
        if not self.steps or self.steps[-1]["status"] != "active":
            return
        step = self.steps[-1]
        step["status"] = status
        if (elapsed := _elapsed_ms(self._started_ns, now)) is not None:
            step["elapsedMs"] = elapsed
        self._started_ns = None

    def start(self, name: str) -> None:
        """相邻同一活动只计一次。不同核算或比较切换时，共用同一计时边界。"""
        activity = name if name in _ACTIVITIES else None
        stage = "query" if activity else name
        if self.steps and (self.steps[-1]["stage"], self.steps[-1].get("activity")) == (stage, activity):
            return
        now = self._now()
        if not self.steps:
            self._first_ns = now
        elif self.steps[-1]["status"] != "active":
            # 续查与上次执行之间没有连续计时，不能把等待也算进去。
            self._first_ns = self._total_ms = None
        self._close("done", now)
        step = {"stage": stage, "status": "active"}
        if activity:
            step["activity"] = activity
        self.steps.append(step)
        self._started_ns = now
        del self.steps[:-_STEP_LIMIT]
        self.sequence += 1

    def finish(self, result: str) -> None:
        """发出问题只说明已提出确认或补充。查询结束也不等于已找到记录。"""
        if result == "waiting_input":
            self.start("clarify")
        if self.steps and self.steps[-1]["status"] == "active":
            # 提出确认是登记瞬间，无需为它补一个用时。
            now = None if result == "waiting_input" else self._now()
            self._close("stopped" if result in _STOPPED else "done", now)
            if len(self.steps) < _STEP_LIMIT and all(
                s["status"] == "done" and s["stage"] != "clarify" and "elapsedMs" in s for s in self.steps
            ):
                self._total_ms = _elapsed_ms(self._first_ns, now)
            self.sequence += 1

    def snapshot(self) -> dict | None:
        if not self.steps:
            return None
        snapshot = {"sequence": self.sequence, "steps": [step.copy() for step in self.steps]}
        if self._total_ms is not None:
            snapshot["totalElapsedMs"] = self._total_ms
        return snapshot


@dataclass(repr=False)
class Execution:
    """仅在消费租约后绑定。调用方只传受信分类和计时，不传问题、SDK 回包或模型原文。"""

    access: DeliveryAccess
    revision: str
    sequence: int
    claim_attempt: int
    publish: Callable[[str], None]
    technical: bool
    trace: SdkTrace | None = None
    release: int | None = None
    calls: int = 0
    models: list[dict] = field(default_factory=list)
    pending: int | None = None
    pending_feedback: str | None = None
    failed: bool = False
    binding: dict | None = None
    interactive: bool = False
    detailed_progress: bool = False
    timeline: Timeline | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        """在发现工具前定锚。关闭采集或计时失败仍需沿用原业务进度。"""
        if self.technical and self.interactive:
            try:
                self.timeline = Timeline(self.models)
            except (Exception, CancelledError):
                self.failed = True

    def reading(self) -> SdkTrace | None:
        """每份访问在发现工具前创建记录。旧工厂没有传下记录时不能据此给出完整摘要。"""
        try:
            self.trace = SdkTrace(started=self._sdk, collect=self.technical,
                                  timed=self.timeline.sdk_start if self.timeline else None)
            return self.trace
        except (Exception, CancelledError):
            self.failed = True
            return None

    def _sdk(self, number: int, operation: str) -> None:
        """SDK 开始等待前更新。会话现有额度限制调用次数，技术记录另设上限。"""
        # 同一活动内读取定义或记录都属于该活动，技术记录仍按每次真实请求计数。
        if _operation.get() is not self:
            if operation == "list_tools" or operation in _DIRECTORY_TOOLS:
                self.publish("definitions")
            elif operation in _DATA_TOOLS:
                self.publish("query")
        if self.technical and (number != self.calls + 1 or number > MAX_SDK):
            raise ValueError("调用记录不完整")
        self.calls = number

    def checked(self, sdk: ReadAccess) -> None:
        """作废访问前只留下本次已核准的数字发布号，不保留连接。"""
        try:
            if self.trace is None or sdk._trace is not self.trace or sdk.requests != self.calls:
                self.failed = True
            if type(sdk.release) is int and sdk.release > 0:
                self.release = sdk.release
        except (Exception, CancelledError):
            self.failed = True

    def propose(self, number: int, feedback: str | None = None) -> None:
        """只在实际调用时发布阶段。纠正中的缺口仅随该轮技术记录保留，不提前宣告任务失败。"""
        if feedback is not None and (type(feedback) is not str or feedback not in FEEDBACK):
            raise ValueError("未知的提议缺口")
        self.pending = number
        self.pending_feedback = feedback
        self.publish("expand" if number > 1 and feedback is None else "understand")

    def observed(
        self, revision: str, version: str, number: int, mode: str, sent: bool, outcome: str,
        elapsed_ms: int | None, actual_model: str | None,
    ) -> None:
        """沿用单次模型计时，按 SDK 序号定位包的顺序。补看、未派发和回放都不算重试。"""
        if not self.technical:
            return
        maximum = discovery_round_limit(version)
        if (
            revision != self.revision or type(number) is not int or not 1 <= number <= maximum
            or type(version) is not str or version not in MEASURE_VERSIONS
            or type(outcome) is not str or outcome not in _MODEL_RESULTS
            or type(elapsed_ms) is not int or elapsed_ms < 0 or len(self.models) >= maximum
            or version in BOUNDED_VERSIONS and number != len(self.models) + 1
            or type(sent) is not bool or mode not in ("send", "replay")
            or sent and (mode != "send" or self.pending != number)
            or self.pending is not None and self.pending != number
            or actual_model is not None and (type(actual_model) is not str or _model(actual_model) is None)
        ):
            self.failed = True
            return
        self.pending = None
        self.models.append({
            "after_sdk": self.calls, "round_number": number, "prompt_version": version, "mode": mode,
            "sent": sent, "outcome": outcome, "elapsed_ms": elapsed_ms,
            "requested_model": MODEL if sent else None, "actual_model": actual_model,
            **({"feedback": self.pending_feedback} if self.pending_feedback else {}),
        })
        self.pending_feedback = None

    def rejected(self, sdk: ReadAccess, revision: str, number: int, outcome: str) -> None:
        """只在同一次访问的原回执之后附记本地失败，不改写回执或增加模型次数。"""
        if (
            not self.technical or not self.models or self.trace is None or sdk._trace is not self.trace
            or revision != self.revision or type(outcome) is not str or outcome not in _BINDING_FAILURES
        ):
            return
        last = self.models[-1]
        if (
            last["prompt_version"] in INLINE_VERSIONS and last["round_number"] == number
            and last["outcome"] in ("completed", "replayed")
        ):
            self.binding = {"round_number": number, "outcome": outcome}

    def seal(self, result: str) -> dict | None:
        """只交回已收齐的可核对记录。前一执行者后来收到的结果不能再改这份副本。"""
        if self.trace is None or self.failed or self.pending is not None or result not in _STOPPED | {
            "waiting_input", "insufficient_evidence", "delivered",
        }:
            return None
        sdk = self.trace.snapshot()
        if sdk is None or len(sdk) != self.calls:
            return None
        report = {
            "sequence": self.sequence, "claim_attempt": self.claim_attempt, "result": result,
            "release": self.release, "calls": [call._asdict() for call in sdk], "models": self.models.copy(),
            **({"binding": self.binding.copy()} if self.binding else {}),
        }
        if self.timeline:
            self.timeline.seal(report)
        return report


# 仅执行协程设置此值。另开的查看访问和独立预览都不能成为本次执行的一部分。
execution: ContextVar[Execution | None] = ContextVar("workspace_execution", default=None)
_operation: ContextVar[Execution | None] = ContextVar("workspace_operation", default=None)


def observing(access: DeliveryAccess) -> Execution | None:
    """绑定本次领取时持有的原授权，避免嵌套执行或其他访问借用当前记录。"""
    active = execution.get()
    return active if active is not None and active.access is access else None


def observing_reads(access: DeliveryAccess, number: int, stage: str, retry_index: int = 0):
    """原业务阶段与可选技术区间共用实际进入回调的边界。关闭时隔离外层可能遗留的订阅。"""
    active = observing(access)
    if active is not None:
        try:
            active.publish(stage)
            if active.timeline and not active.failed:
                return active.timeline.callback(number, active.calls, retry_index)
        except (Exception, CancelledError):
            active.failed = True
    return read_observer.set(None)


def observing_backoff(access: DeliveryAccess, retry_index: int):
    """仅覆盖实际进入的退避，不把计划秒数写成真实等待。"""
    active = observing(access)
    return active.timeline.backoff(retry_index) if active and active.timeline else nullcontext()


@contextmanager
def observing_tool(access: DeliveryAccess, name: str) -> Iterator[ToolActivity | None]:
    """逐项绑定本次领取。业务活动可独立使用此边界，不依赖技术采集或 SDK 次数。"""
    active = observing(access)
    operation = active if active and active.detailed_progress and name in _ACTIVITIES else None
    if operation:
        operation.publish(name)
    with (
        _operation.set(operation),
        active.timeline.tool(name) if active and active.timeline else nullcontext() as activity,
    ):
        yield activity


def _valid_reviews(reviews: dict) -> bool:
    """每个修订最多两项累计。缺报不补零，拒绝带额外字段或布尔计数的损坏记录。"""
    return (
        type(reviews) is dict and bool(reviews) and reviews.keys() <= {"snapshot", "evidence"}
        and all(
            type(name) is str and type(row) is dict and row.keys() == {"count", "elapsed_ns"}
            and all(type(key) is str for key in row)
            and type(row["count"]) is int and 0 < row["count"] < 2**63
            and type(row["elapsed_ns"]) is int and 0 <= row["elapsed_ns"] < 2**63
            for name, row in reviews.items()
        )
    )


def diagnostic_revision(diagnose: Diagnose, subject: str, owner: DeliveryOwner, revision: str) -> str | None:
    """按完整归属和输入修订核实当前排查许可。外层交付前必须再次取得同版许可。"""
    def valid(person, target, version) -> bool:
        return type(target) is DeliveryOwner and all(type(s) is str and s.strip() for s in (
            person, version, target.user, target.application, target.ontology, target.session_id, target.run_id,
        ))

    try:
        if not valid(subject, owner, revision):
            return None
        grant = diagnose(subject, owner, revision)
        if (
            type(grant) is DiagnosticAccess and valid(grant.subject, grant.owner, grant.input_revision)
            and grant.subject == subject and grant.owner == owner and grant.input_revision == revision
            and type(grant.revision) is str and grant.revision.strip()
        ):
            return grant.revision
    except (Exception, CancelledError):
        return None
    return None


def authorized_summary(
    diagnose: Diagnose, subject: str, owner: DeliveryOwner, revision: str, records: tuple[dict | None, ...],
    *, reviews: dict | None = None, project: Callable[[dict], object] | None = None,
) -> object | None:
    """独立授权前后必须同版。缺损的一次也不能被过滤掉，拼出看似完整的记录。"""
    try:
        version = diagnostic_revision(diagnose, subject, owner, revision)
        if not version or not 1 <= len(records) <= 2 or any(type(r) is not dict for r in records):
            return None
        if reviews is not None and not _valid_reviews(reviews):
            return None
        summary = {"attempts": deepcopy(list(records))}
        if "started_ns" in records[0]:
            # 同一修订只可首问后确认一次。改问单独核权，可以只有第 2 次执行。
            previous = None
            for attempt in summary["attempts"]:
                attempt["metrics"] = metrics(attempt)
                del attempt["_lengths"]
                if previous and (
                    (previous["sequence"], attempt["sequence"]) != (1, 2)
                    or previous["result"] != "waiting_input"
                ):
                    return None
                if attempt["models"] and (previous or attempt["sequence"] == 1):
                    used = len(previous["models"]) if previous else 0
                    if attempt["models"][0]["round_number"] != used + 1:
                        return None
                previous = attempt
        if reviews is not None:
            summary["reviews"] = deepcopy(reviews)
        projected = project(summary) if project is not None else summary
        return projected if diagnostic_revision(diagnose, subject, owner, revision) == version else None
    except (Exception, CancelledError):
        return None
