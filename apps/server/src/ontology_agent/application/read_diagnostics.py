"""在一次受控访问内关联实际派发、SDK 序号与图判定。仅凭独立排查授权读取固定字段。"""

from asyncio import CancelledError
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, NamedTuple, get_args

from ontology_agent.adapters.platform import ObjectResult, SdkTrace
from ontology_agent.domain.event_window import EventGap

from .grounding import InitialTask
from .range_lookup import RangeInput

if TYPE_CHECKING:
    from .event_delivery import DeliveryOwner
    from .first_lookup import FirstLookup
    from .linked_event import LinkedEventRun


_READ = {
    "budget", "protocol", "invalid_cursor", "invalidated", "unavailable", "contract", "rejected",
    "unauthenticated", "forbidden", "snapshot_expired", "data_not_ready", "state_conflict",
    "data_unavailable", "busy", "limit", "cancelled", "failed",
}
_STOPS = _READ | {
    "stale", "inactive", "missing", "missing_key", "unresolved_type", "invalid_mention",
    "invalid_prerequisite", "invalid_field", "invalid_range", "invalid_clock_day", "invalid_day",
    "invalid_zone", "invalid_clock", "invalid_link", "invalid_type", "invalid_refs", "invalid_ref",
    "ambiguous", "conflict", "no_match", "unverified", "incomplete", "no_index", "similar",
    "no_eligible", "exhausted", "candidates",
}
_EVIDENCE = {
    *get_args(EventGap), "verified", "invalid", "no_record", "multiple_records", "missing_column",
    "invalid_window", "invalid_time", "unknown_null", "unconfirmed_as_of",
}
_TERMINAL = {"answered", "limited", "stale", "clarify", "cancelled", "failed"}


@dataclass(frozen=True, repr=False)
class DiagnosticAccess:
    """授权方按排查主体、完整任务归属和原输入签发。每次授权变化都须更换 revision。"""

    subject: str
    owner: DeliveryOwner
    input_revision: str
    revision: str


class _Attempt(NamedTuple):
    """独占访问中，(before, after] 恰好覆盖已登记尝试内的请求，可以为空。"""

    before: int
    after: int
    result: str
    stopped_page: int | None

    def matches(self, original: ObjectResult | None, *, stale_lookup: bool) -> bool:
        """用本次业务原件复核停点。首读在整组取全后失权，运行端不会保存其业务页。"""
        if original is None:
            return self.stopped_page is None and (
                self.result in ("cancelled", "failed") or stale_lookup and self.result == "complete"
            )
        return (
            self.after == original.requests and self.result == (original.stop or "complete")
            and self.stopped_page == original.stopped_page
        )


def _present(*values: str) -> bool:
    return all(type(value) is str and value.strip() for value in values)


class ReadDiagnostics:
    """每个受信任务单独建立。发现前传入 trace，发现后立即绑定本次首读会话。"""

    def __init__(self, owner: DeliveryOwner, input_revision: str, *, current: Callable[[], DiagnosticAccess | None]):
        self._owner, self._revision, self._current = owner, input_revision, current
        self.trace = SdkTrace()
        self._session: FirstLookup | None = None
        self._run: LinkedEventRun | None = None
        self._failed = False
        self._attempts: dict[str, _Attempt] = {}
        self._stops: dict[str, str] = {}
        self._stop_count = 0
        self._verdict: str | None = None
        self._decision: tuple[str, str | None, bool] | None = None
        self._latest: str | None = None

    def bind(self, session: FirstLookup) -> None:
        """只绑定本次访问及原输入。不可在其他读取后补认领，失败只关闭排查。"""
        try:
            from .event_delivery import DeliveryOwner

            owner, task, access = self._owner, session.view, session.access
            calls = self.trace.snapshot(access)
            if (
                self._session is not None or session._diagnostics is not None or session.query is not None
                or type(owner) is not DeliveryOwner or type(task) is not InitialTask or task.access is not access
                or not _present(owner.user, owner.application, owner.ontology, owner.session_id, owner.run_id)
                or not _present(self._revision)
                or (owner.application, owner.ontology) != (access._application, access._ontology)
                or (owner.run_id, self._revision) != (task.task_id, task.revision)
                or calls is None or any(call.operation != "list_tools" for call in calls)
            ):
                self._failed = True
                return
            self._session, self._task, self._discovery = session, task, len(calls)
            session._diagnostics = self
            if access.stop:
                self._stop("discovery", access.stop)
        except (Exception, CancelledError):
            self._failed = True

    def _stop(self, stage: str, reason: str) -> None:
        """每阶段只记首次停止。另存槽位数，发现缺项时不能当作没有停止过。"""
        if stage not in self._stops:
            self._stops[stage] = reason
            self._stop_count += 1

    def _stage(self, stage: str, result) -> None:
        """准备成功后保留原运行端，重复交接不能覆盖第一次准备的结果。"""
        if stage == "prepare" and self._run is None:
            if type(result) is not str:
                self._run = result
                return
        elif stage == "lookup":
            if result in ("exact", "range") or (self._session._matches and result == "stale"):
                return
            if "lookup" in self._attempts and self._attempts["lookup"].result != "complete":
                return
        else:
            return
        self._stop(stage, result)

    def _finish(self, stage: str, before: int, result: ObjectResult | None, failure: str) -> None:
        """只有已登记的真实读取才占用尝试槽位。没收到整组结果时不补猜停止页。"""
        if stage in self._attempts:
            self._failed = True
            return
        self._attempts[stage] = _Attempt(
            before, self._session.access.requests,
            (result.stop or "complete") if result else failure, result.stopped_page if result else None,
        )

    def _event(self, event: dict) -> None:
        """只采纳原图给出的最终核验分类。派发前的 missing 仅说明需要读取。"""
        if self._decision is not None:
            return
        stage, result = event["stage"], event["result"]
        if stage == "evidence" and result != "missing":
            if self._verdict is not None or type(result) is not str or result not in _EVIDENCE:
                self._failed = True
                return
            self._verdict = result

    def _decided(self, run: LinkedEventRun, status: str) -> None:
        """保留原判定与登记结果。撤权或取消后的重入只更新最新状态。"""
        if run is not self._run:
            self._failed = True
            return
        if self._decision is None:
            self._decision = status, self._verdict, run._claim is not None
            if "linked" not in self._attempts:
                self._stop("dispatch", status)
        self._latest = status

    def _grant(self, subject: str, run_id: str, input_revision: str) -> str | None:
        """业务读权不能充当排查权。取出不可变的授权版本供返回前复核。"""
        grant = self._current()
        if (
            type(grant) is DiagnosticAccess and type(grant.owner) is type(self._owner)
            and _present(subject, run_id, input_revision, grant.subject, grant.input_revision, grant.revision)
            and grant.subject == subject
            and grant.owner == self._owner and self._owner.run_id == run_id
            and grant.input_revision == self._revision == input_revision
        ):
            return grant.revision
        return None

    def summary(self, subject: str, run_id: str, input_revision: str) -> dict | None:
        """授权源异常、读中撤权、串任务与记录缺损均不披露。复查历史不要求原业务权仍有效。"""
        try:
            version = self._grant(subject, run_id, input_revision)
            if version is None or self._failed is not False or self._session is None:
                return None
            result = self._project()
            return result if self._grant(subject, run_id, input_revision) == version else None
        except (Exception, CancelledError):
            return None

    def _requests(self) -> dict | None:
        """逐项核对原派发与序号。未归属的数据调用不能混作定义。"""
        session, run = self._session, self._run
        if (
            session._diagnostics is not self or session.view is not self._task
            or session.access is not self._task.access
            or session.query is not None and session.query.task is not self._task
            or run is not None and run._session is not session
        ):
            return None
        if type(self.trace) is not SdkTrace or self._attempts.keys() - {"lookup", "linked"}:
            return None
        calls = self.trace.snapshot(session.access)
        if calls is None or type(self._discovery) is not int or not 0 <= self._discovery <= len(calls):
            return None
        stages = ["discovery"] * self._discovery + ["definitions"] * (len(calls) - self._discovery)
        attempts = []
        cursor = self._discovery
        # 先用派发边界决定归属，再核对该区间的操作。范围和关联都可能是 query_objects。
        for stage, dispatched, original in (
            ("lookup", session.query, session._result),
            ("linked", run and run._view.event_request, run and run._result),
        ):
            attempt = self._attempts.get(stage)
            if dispatched is None:
                if attempt is not None or original is not None:
                    return None
                continue
            if type(attempt) is not _Attempt:
                return None
            before, after, result, page = attempt
            if (
                type(before) is not int or type(after) is not int or not cursor <= before <= after <= len(calls)
                or type(result) is not str or result not in _READ | {"complete"}
                or page is not None and (type(page) is not int or page < 1)
                or not attempt.matches(original, stale_lookup=stage == "lookup" and self._stops.get(stage) == "stale")
            ):
                return None
            # 完整页组必须至少有一次调用，且每次均通过单次核验。反过来不能由此认定读全。
            if result == "complete" and (
                before == after or any(call.outcome != "verified" for call in calls[before:after])
            ):
                return None
            cursor = after
            stages[before:after] = [stage] * (after - before)
            item = {"stage": stage, "requests": list(range(before + 1, after + 1)), "result": result}
            if page is not None:
                item["stopped_page"] = page
            attempts.append(item)
        operations = {
            "discovery": {"list_tools"},
            "definitions": {"list_definitions", "search_definitions", "get_definitions", "get_rule"},
            "lookup": {"query_objects" if isinstance(session.query, RangeInput) else "lookup_objects"},
            "linked": {"query_objects"},
        }
        requests = []
        for stage, call in zip(stages, calls, strict=True):
            if call.operation not in operations[stage]:
                return None
            requests.append({"stage": stage, **call._asdict()})
        return {"calls": requests, "attempts": attempts}

    def _project(self) -> dict | None:
        """核对已保存的停因、证据分类和断言登记，输出与业务原件无共享可变字段的摘要。"""
        summary = self._requests()
        if summary is None or self._stop_count != len(self._stops):
            return None
        stops = {}
        for stage, reason in self._stops.items():
            if (
                type(stage) is not str or stage not in ("discovery", "lookup", "prepare", "dispatch")
                or type(reason) is not str or reason not in _STOPS | _TERMINAL
            ):
                return None
            stops[stage] = reason
        summary["stops"] = stops
        if self._decision is not None:
            run = self._run
            status, evidence, registered = self._decision
            if (
                type(status) is not str or status not in _TERMINAL
                or type(self._latest) is not str or self._latest not in _TERMINAL
                or evidence is not None and (type(evidence) is not str or evidence not in _EVIDENCE)
                or type(registered) is not bool or registered != (status == "answered")
                or registered != (run._claim is not None) or (registered and evidence != "verified")
                or evidence != self._verdict
                or (status == "limited" and run._view.observation is not None and evidence is None)
            ):
                return None
            summary["decision"] = {"status": status, "evidence": evidence, "registered": registered}
            if status != self._latest:
                summary["latest_status"] = self._latest
        elif self._latest is not None or "linked" in self._attempts:
            return None
        return summary


def capture(session: FirstLookup, save: Callable[[ReadDiagnostics], None]) -> None:
    """仅隔离同步采集，实际读取的异常和取消仍由业务调用方接收。"""
    diagnostics = session._diagnostics
    if type(diagnostics) is ReadDiagnostics:
        try:
            save(diagnostics)
        except (Exception, CancelledError):
            diagnostics._failed = True


def observe_stage(stage: str):
    """在原函数返回处收集交接前的停止原因，保留各入口原有的校验顺序。"""
    def decorate(function):
        @wraps(function)
        async def observed(session, *args, **kwargs):
            result = "failed"
            try:
                result = await function(session, *args, **kwargs)
                return result
            except CancelledError:
                result = "cancelled"
                raise
            finally:
                capture(session, lambda d: d._stage(stage, result))
        return observed
    return decorate


async def read_group(session: FirstLookup, stage: str, request: Awaitable[ObjectResult]) -> ObjectResult:
    """紧跟在逻辑登记之后读取。定义补取已经结束，SDK 余额可能恰为零。"""
    before = session.access.requests
    result, failure = None, "failed"
    try:
        result = await request
        return result
    except CancelledError:
        failure = "cancelled"
        raise
    finally:
        capture(session, lambda d: d._finish(stage, before, result, failure))
