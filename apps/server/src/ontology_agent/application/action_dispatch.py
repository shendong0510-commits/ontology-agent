"""受控行动的图外派发与启动接管。网络请求不持数据库锁，资格一经消费绝不重发。"""

import logging

from ontology_agent.adapters.platform.action_results import submit_action
from ontology_agent.adapters.platform.actions import ActionFailure

from .action_decisions import permits
from .action_drafts import recheck_action
from .action_reconcile import receive, reconcile
from .action_session import ActionSession, require
from .action_state import active, advance, given


def _retire(tx, state):
    """只有仍处于派发前的同一份同意才可直接失效，可能已发的项必须查证。"""
    item = active(state)
    item.update(state="expired", message="授权、核查依据或确认资格已经变化，未发出本项。请重新准备。")
    advance(state, end_reason="expired")
    tx.save(state)


async def _authorize(session, state):
    """重新取证与确认事务分离。仅保存新的对照依据，绝不把新值写进用户原先同意的请求。"""
    ref = state["ref"]
    checked = active(state)["checked"]
    try:
        grant = session.grant(state, write=True)
        require(permits(grant, active(state)))
        async with session.opened(state, grant) as sets:
            fresh = await recheck_action(sets, checked)
    except Exception:
        # 平台不可访问或复核不能完成都禁止派发。不要把平台错误原文带入账本。
        grant = fresh = None

    def authorize(tx):
        current = given(tx, ref["runId"])
        if current["ref"] != ref:
            return
        allowed = tx.enabled and tx.generation == current["generation"] and tx.has_secret(ref["runId"])
        if grant and allowed:
            try:
                allowed = session.grant(current, write=True) == grant
            except Exception:
                allowed = False
        if not grant or not allowed:
            _retire(tx, current)
            return
        # 被取消、另一进程已派发、租约失效或提交不明都不能把确认值交给外部调用。
        confirmation = tx.dispatch(current, fresh, session.runtime.lease_seconds)
        return active(current), confirmation

    return await session.settle(authorize)


async def _dispatch(session, state):
    """仅本次拿到且成功提交派发资格的协程有发送权。任何超时均交给同意图查证。"""
    claim = await _authorize(session, state)
    if not claim:
        return
    item, confirmation = claim
    run_id = state["ref"]["runId"]
    result, rejected = None, False
    try:
        session.grant(state, write=True)
        result = await submit_action(
            session.runtime.connection, session.identity, checked=item["checked"], preview=item["preview"],
            attempt=item["attempt"], confirmation=confirmation,
        )
    except ActionFailure as failure:
        rejected = failure.code == "confirmation_invalid"
    except Exception:
        # 不能通过客户端异常猜测平台没写入。中断进程时由提交租约接管。
        pass
    finally:
        del confirmation, claim
    queued = await session.settle(lambda tx: receive(tx, run_id, item, result, rejected=rejected))
    if queued:
        await reconcile(session, run_id)


async def drive(session: ActionSession, run_id: str) -> None:
    """只处理数据库已登记的意图，不信任唤醒者传入的状态或参数。"""
    state = await session.settle(lambda tx: given(tx, run_id))
    if state["ref"]["status"] == "confirmed":
        await _dispatch(session, state)
    elif state["ref"]["status"] == "reconciling":
        await reconcile(session, run_id)


async def wake(session: ActionSession, run_id: str) -> None:
    """HTTP 受理及定期接管共用。失败不在此处重复派发，原账本决定下一次可做什么。"""
    try:
        await drive(session, run_id)
    except Exception:
        logging.warning("行动进度暂时无法核实，待按原登记恢复")


async def recover(session: ActionSession) -> None:
    """仅接管本人持久化的未派发同意、超时提交或已登记查证。无提交、预检或查证的无限重试。"""
    for run_id in await session.settle(lambda tx: tx.pending()):
        await wake(session, run_id)
