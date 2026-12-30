"""处理一次人工决定、取消或原意图查证。受理只改变持久账本，不在请求事务内调用平台。"""

from dataclasses import dataclass

from ontology_agent.domain.selection import DefinitionRef

from .action_session import ActionGrant, ActionSession, require
from .action_state import TERMINAL, active, advance, bump, given, write_gate


@dataclass(frozen=True, slots=True)
class Accepted:
    """只在首次登记后唤醒图外执行端。重放只返回初始受理位置。"""

    ref: dict
    wake: bool = False


def permits(grant: ActionGrant, item: dict) -> bool:
    """同名新版本不能继承旧同意。查证另按原意图授权，允许停写时继续。"""
    checked = item["checked"]
    doc = checked["definition"]
    return checked["release"] == grant.release and DefinitionRef("actionType", doc["id"], doc["version"]) in grant.actions


def _decision(session, tx, state, proposal, body):
    """拒绝只取消当前项。确认既不接受新输入，也不把原同意转给其他项。"""
    item = active(state)
    meta = state.get("proposal")
    require(item and meta and state["ref"]["status"] == "waiting_confirmation" and item["state"] == "validated")
    require(item["itemRef"] == meta["itemRef"] and proposal == meta["proposalId"]
            and body["proposalVersion"] == meta["proposalVersion"])
    if body["decision"] == "confirm":
        grant = session.grant(state, write=True)
        write_gate(tx, state["generation"])
        require(permits(grant, item) and tx.has_secret(state["ref"]["runId"]))
        tx.confirm(state)
        return True
    item.update(state="cancelled", message="已拒绝本项，未提交。", rejectedAt=tx.now().isoformat())
    advance(state, end_reason="cancelled")
    tx.save(state)
    return False


def _cancel(tx, state):
    """取消和一次性派发持有同一事务锁。可能发出的项既不撤销，也不释放占用。"""
    require(state["ref"]["status"] != "ended" and "cancelRequestedAt" not in state)
    state["cancelRequestedAt"] = tx.now().isoformat()
    for item in state["items"]:
        if item["state"] not in TERMINAL | {"submitting", "unknown"}:
            item.update(state="cancelled", message="已取消，未提交。")
    if active(state):
        state["message"] = "已停止后续操作。已发出的请求仍须查证。"
        bump(state, "reconciling")
    else:
        advance(state, end_reason="cancelled")
    tx.save(state)


def queue_check(tx, state):
    """先持久化查证请求，之后由唯一领取者访问平台。旧的提交资格不会随查证恢复。"""
    item = active(state)
    item.update(state="unknown", checkState="checking", message="提交结果尚未确定，正在查证原意图。")
    state["leaseUntil"] = tx.now().isoformat()
    bump(state, "reconciling")
    tx.save(state)


async def register(
    session: ActionSession, run_id: str, key: str, body: dict, *, proposal: str | None = None, intent: str | None = None,
) -> Accepted:
    """路由只接受一个目标引用。幂等重放需要当前查看权，新同意与查证还须独立授权。"""
    require(not (proposal and intent), "invalid_request")
    scope = f"decision/{run_id}/{proposal}" if proposal else f"check/{run_id}/{intent}" if intent else f"cancel/{run_id}"

    def accept(tx):
        state = given(tx, run_id)
        session.grant(state)
        if intent is not None:
            require(any(row.get("intentRef") == intent for row in state["items"]), "not_found")
        if prior := tx.prior(scope, key, body):
            return Accepted(prior)
        require(body["expectedVersion"] == state["ref"]["version"])
        wake = False
        if proposal is not None:
            wake = _decision(session, tx, state, proposal, body)
        elif intent is not None:
            session.grant(state, check=True)
            item = active(state)
            require(item and item.get("intentRef") == intent and state["ref"]["status"] == "reconciling"
                    and item["state"] == "unknown" and item.get("checkState") != "checking")
            queue_check(tx, state)
            wake = True
        else:
            _cancel(tx, state)
        tx.record(scope, key, body, state["ref"])
        return Accepted(state["ref"], wake)

    return await session.transaction(accept)
