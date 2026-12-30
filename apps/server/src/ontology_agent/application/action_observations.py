"""只从获准查看的行动账本提取阶段和登记事实。不取平台委托、不驱动行动，也不推测远端调用时间。"""

import asyncio
from collections import Counter
import json

from ontology_agent.domain.selection import DefinitionRef

from .action_decisions import permits
from .action_session import ActionGrant, ActionSession, require
from .action_state import TERMINAL
from .event_delivery import DeliveryOwner
from .workspace_progress import diagnostic_revision


_PHASES = {"waiting_input", "running", "waiting_confirmation", "confirmed", "reconciling", "ended"}
_STEPS = TERMINAL | {"drafted", "validated", "confirmed", "submitting", "unknown"}
_RESULTS = {"applied", "invalid"}


def _category(value: object, allowed: set | frozenset) -> str:
    require(type(value) is str and value in allowed)
    return value


def _entry(number: int, item: dict, grant: ActionGrant) -> dict:
    """只允许由原件证明的状态。派发登记可能早于真正发送，查证次数只统计已落账的观察。"""
    stage = _category(item["state"], _STEPS)
    if "checked" in item:
        require(permits(grant, item))
    else:
        require(stage in {"drafted", "cancelled"})
    intent = "attempt" in item
    dispatch = "dispatchedAt" in item
    require(intent == ("agreement" in item) == ("intentRef" in item))
    require(dispatch == ("rechecked" in item) and (not dispatch or intent))
    require(stage != "confirmed" or intent and not dispatch)
    require(stage not in {"submitting", "unknown"} or dispatch)
    require(("result" in item) == (stage in _RESULTS))
    if stage in _RESULTS:
        require(dispatch and item["result"]["status"] == stage and item["result"]["operationId"])
    row = dict(number=number, state=stage, intent_recorded=intent, dispatch_recorded=dispatch)
    if "preview" in item:
        row["validation"] = _category(item["preview"]["status"], {"met", "failed", "unknown"})
    if "checkState" in item:
        require(dispatch)
        row["check_state"] = _category(item["checkState"], {"checking", "unknown", "verified", "unavailable"})
    if "checks" in item:
        require(dispatch and type(item["checks"]) is list)
        row["checks"] = dict(Counter(
            _category(check["status"], _RESULTS | {"unknown", "unavailable"}) for check in item["checks"]
        ))
    return row


def _project(state: dict, grant: ActionGrant) -> bytes:
    """一次版本一行。授权、原文和平台标识只留在原账本，内存投影不调用外部出口。"""
    if draft := state.get("draft"):
        identity = draft["identity"]
        require(identity["release"] == grant.release and identity["zone"] == grant.zone)
        # 历史绑定可能缺内容版本。不能按同名推定有权，也不为技术排查向平台补查。
        for item in draft["editor"]["items"]:
            if item.get("actionRef"):
                binding = draft["binding"][item["actionRef"]]
                require(DefinitionRef("actionType", binding["id"], binding["version"]) in grant.actions)
    data = dict(
        kind="action_snapshot", status=_category(state["ref"]["status"], _PHASES),
        items=[_entry(i, item, grant) for i, item in enumerate(state["items"], 1)],
    )
    return (json.dumps(data, separators=(",", ":")) + "\n").encode()


async def action_jsonl(
    session: ActionSession, subject: str, session_id: str, run_id: str, version: int,
) -> bytes | None:
    """受信宿主按当前成员和指定版本排查。拒绝、损坏和版本变更统一不返回，调用方取消仍传播。"""
    try:
        diagnose = session.runtime.diagnose
        if diagnose is None or type(version) is not int or not 1 <= version < 2**53:
            return None
        # 禁止把另一个成员的账本身份拼给当前请求。
        require(session.runtime.bind(session.request).identity == session.identity)
        owner = DeliveryOwner(*session.request.principal.subject, session_id, run_id)
        revision = f"action:v{version}"
        permission = diagnostic_revision(diagnose, subject, owner, revision)
        if not permission:
            return None

        async def read():
            require(session.request.current() is True)
            state = await asyncio.to_thread(session.runtime.ledger.inspect, session.identity, run_id)
            require(state and state["ref"]["version"] == version and session.access(state).owner == owner)
            return state, session.grant(state)

        state, grant = await read()
        result = _project(state, grant)
        # 不持数据库锁做授权或交付。第二个只读快照可见期间已提交的变更。
        latest, current = await read()
        require(latest["ref"] == state["ref"] and current == grant)
        require(diagnostic_revision(diagnose, subject, owner, revision) == permission)
        return result if session.request.current() is True else None
    except Exception:
        return None
