"""同意图的提交回包与原意图查证。在事务中只做归并，绝不由未知结果推导出第二次派发。"""

from datetime import timedelta
import logging

from ontology_agent.adapters.platform.action_results import check_action
from ontology_agent.adapters.platform.action_validation import instant

from .action_decisions import queue_check
from .action_session import ActionSession, public_ref
from .action_state import TERMINAL, active, advance, bump, given


def _finished(tx, state, item, status, message=None):
    """释放本项后才能进入下项。已取消的后续项不因本项生效而重开。"""
    item.update(state=status)
    item.pop("checkLease", None)
    item.pop("message", None)
    if message:
        item["message"] = message
    reason = "expired" if status == "expired" else "completed"
    if "cancelRequestedAt" in state and any(i["state"] == "cancelled" for i in state["items"]):
        reason = "cancelled"
    advance(state, end_reason=reason)
    tx.save(state)


def _inconclusive(tx, state, item, *, status="unavailable"):
    """一次查证的结束不代表行动失败。保留占用，等待用户下次显式查证。"""
    item.update(checkState=status, lastCheckedAt=tx.now().isoformat())
    item["message"] = ("平台尚未查到这笔操作，结果仍不确定。" if status == "unknown"
                       else "暂时无法查证原意图，提交结果仍不确定。")
    item.pop("checkLease", None)
    state.pop("leaseUntil", None)
    bump(state, "reconciling")
    tx.save(state)


def take_check(tx, run_id, lease_seconds):
    """提交租约失效只触发查证。已发出的查证中断后不循环领取，由用户选择再次查询。"""
    state = given(tx, run_id)
    if state["ref"]["status"] != "reconciling" or "leaseUntil" not in state:
        return
    now = tx.now()
    if now < instant(state["leaseUntil"]):
        return
    item = active(state)
    if item["state"] == "submitting":
        queue_check(tx, state)
    elif item.get("checkLease"):
        _inconclusive(tx, state, item)
        return
    if item["state"] != "unknown" or item.get("checkState") != "checking":
        return
    item["checkLease"] = public_ref()
    state["leaseUntil"] = (now + timedelta(seconds=lease_seconds)).isoformat()
    bump(state, "reconciling")
    tx.save(state)
    return state, item


def receive(tx, run_id, original, result=None, *, checking=False, rejected=False):
    """只按原意图记账。迟到的可核终态可先行结清，但不能覆盖已核结论或其他项。"""
    state = given(tx, run_id)
    item = next((i for i in state["items"] if i.get("intentRef") == original["intentRef"]), None)
    if not item or item.get("attempt") != original["attempt"]:
        logging.error("行动回包与原登记不符，已隔离")
        return
    status = result["status"] if result else None
    terminal = status in {"applied", "invalid"}
    if item["state"] in TERMINAL:
        if terminal and (status != item["state"] or result["operationId"] != item.get("result", {}).get("operationId")):
            logging.error("同一行动意图返回矛盾终态，保留先前核定结果")
        return
    if item is not active(state) or item["state"] not in ("submitting", "unknown"):
        return
    if checking and not terminal and item.get("checkLease") != original.get("checkLease"):
        return
    if checking:
        observation = dict(at=tx.now().isoformat(), status=status or "unavailable")
        if status == "unknown":
            observation["checkedAt"] = result["checkedAt"]
        item.setdefault("checks", []).append(observation)
    if terminal:
        if checking:
            item.update(checkState="verified", lastCheckedAt=observation["at"])
        elif item.get("checkState") == "checking":
            item.pop("checkState")
        item["result"] = result
        _finished(tx, state, item, status)
    elif rejected and not checking:
        # 仅限唯一持有者收到、经 MCP 正式契约及实际请求匹配的凭据拒绝。
        _finished(tx, state, item, "expired", "平台未受理本次确认，请重新准备并预检。")
    elif checking:
        if status == "unknown":
            # 只准使用平台主库等待意图锁后的查证时刻。客户端、应用和账本时钟都不能替代。
            elapsed = instant(result["checkedAt"]) - instant(item["confirmationExpiresAt"])
            if elapsed >= timedelta(minutes=1):
                item.update(checkState="unknown", lastCheckedAt=observation["at"])
                _finished(tx, state, item, "expired", "平台已查明旧确认失效且未生效。如需执行，请重新准备。")
                return
        _inconclusive(tx, state, item, status=status or "unavailable")
    elif item["state"] == "submitting":
        queue_check(tx, state)
        return True


async def reconcile(session: ActionSession, run_id: str) -> None:
    """按原登记领取一次只读查证。连接失效只记未决，不切换为另一成员或另一用途。"""
    work = await session.settle(lambda tx: take_check(tx, run_id, session.runtime.lease_seconds))
    if work is None:
        return
    state, item = work
    try:
        session.grant(state, check=True)
        result = await check_action(
            session.runtime.connection, session.identity, checked=item["checked"],
            preview=item["preview"], attempt=item["attempt"],
        )
    except Exception:
        result = None
    await session.settle(lambda tx: receive(tx, run_id, item, result, checking=True))
