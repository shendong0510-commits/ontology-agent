"""从明确准备到单笔预检。所有网络操作都在数据库事务以外，模型只参与读取和匿名提议。"""

import asyncio
from copy import deepcopy

from ontology_agent.adapters.platform.action_validation import validate_action
from ontology_agent.adapters.platform.actions import ActionFailure

from .action_drafts import (
    DraftFailure, capture_action_parent, prepare_action_draft, revise_action_draft,
)
from .action_session import ActionError, ActionSession, public_ref, require
from .action_state import accept_draft, current_item, given, preview_done, write_gate
from .action_views import display_fields


def _manual_session(session: ActionSession, session_id: str) -> bool:
    """手选起草可以留在本人已打开的问答会话，不继承该会话中的任何事实。"""
    request = session.request
    locate = getattr(request.service.store, "session_access", None)
    access = locate(request.principal, session_id) if locate else None
    return bool(access and request.service.visible(request.principal, access) is True)


def _context(session: ActionSession, supplied):
    """缺省时只接受当前受信应用的整组条件，显式提交的条件不得改写原授权范围。"""
    request = session.request
    scope = request.service.scope
    require(scope and request.service.historical, "forbidden")
    if supplied is None:
        grant = scope.resolve(request.principal)
        require(grant, "forbidden")
        supplied = dict(grant.context)
    require(scope.expected(request.principal, supplied), "invalid_request")
    return dict(supplied)


async def prepare(session: ActionSession, key: str, command: dict) -> dict:
    """返回受理前原子登记本人会话、父交接点与已核草稿。同键重取不依赖内存里的父报告。"""
    request = session.request
    run_id = public_ref()
    session_id = command.get("sessionId") or public_ref()
    ref = dict(runId=run_id, sessionId=session_id, readOnly=False, status="waiting_input", version=1, lastEventId=1)
    state = dict(ref=ref, items=[])
    scope = "prepare"

    def begin(tx):
        prior = tx.prior(scope, key, command)
        if prior:
            return prior, given(tx, prior["runId"]), None
        write_gate(tx)
        return None, tx.check_session(session_id), tx.generation

    prior, existing, generation = await session.transaction(begin)
    if prior:
        session.grant(existing)
        return prior
    grant = session.grant(state, write=True)
    parent = None
    if parent_id := command.get("parentRunId"):
        try:
            parent = await capture_action_parent(
                request.service, request.principal, session_id, parent_id, command.get("parentClaimId"),
                current=request.current,
            )
        except DraftFailure:
            raise ActionError("not_found") from None
        state.update(parentRunId=parent_id, parent=parent, question=parent["question"], context=parent["context"])
    else:
        if "sessionId" in command and not existing:
            require(await asyncio.to_thread(_manual_session, session, session_id), "not_found")
        state.update(question=command["question"], context=_context(session, command.get("context")))
    state["generation"] = generation
    async with session.opened(state, grant) as sets:
        factory = session.runtime.model
        model = factory(session.access(state), state["question"]) if factory else None
        state["draft"] = await prepare_action_draft(sets, parent=parent, model=model)

    def persist(tx):
        if original := tx.prior(scope, key, command):
            return original
        write_gate(tx, generation)
        tx.save(state)
        tx.record(scope, key, command, ref)
        return ref

    require(session.grant(state, write=True) == grant, "forbidden")
    result = await session.transaction(persist)
    require(session.grant(state, write=True) == grant, "forbidden")
    return result


def _check_input(state: dict, body: dict):
    """省略参数与清空不同。重新预检必须回到编辑状态并提交本版的完整显式输入。"""
    current_item(state, body)
    if body["mode"] != "edit":
        for item in body["items"]:
            refs = [entry["parameterRef"] for entry in item["fields"]]
            require(len(refs) == len(set(refs)), "invalid_request")


async def revise(session: ActionSession, run_id: str, key: str, command: dict) -> dict:
    """可并发重核只读输入。赢得短事务的版本才允许取得一次可提交预检，落库失败不能自动再取。"""
    scope = f"draft/{run_id}"

    def begin(tx):
        state = given(tx, run_id)
        return state, tx.prior(scope, key, command), tx.enabled, tx.generation

    state, prior, enabled, generation = await session.transaction(begin)
    grant = session.grant(state, write=not prior)
    if prior:
        return prior
    require(enabled, "writes_paused")
    _check_input(state, command)
    async with session.opened(state, grant) as sets:
        draft = await revise_action_draft(sets, state["draft"], command)
        checked = draft["checked"]
        display = display_fields(sets, checked) if checked else None

    def reserve(tx):
        current = given(tx, run_id)
        if same := tx.prior(scope, key, command):
            return same, False
        write_gate(tx, generation)
        require(current["ref"] == state["ref"])
        _check_input(current, command)
        if checked:
            tx.assert_free(checked)
        accept_draft(tx, current, draft, display, command["mode"], session.runtime.lease_seconds)
        tx.record(scope, key, command, current["ref"])
        return deepcopy(current["ref"]), checked is not None

    require(session.grant(state, write=True) == grant, "forbidden")
    ref, granted = await session.transaction(reserve)
    if granted:
        # 从此处开始发生中断只能恢复到可编辑状态，不允许重放可提交的预检。
        preview, message = None, None
        try:
            require(session.grant(state, write=True) == grant, "forbidden")
            preview = await validate_action(session.runtime.connection, session.identity, checked)
            if not preview.body["submittable"]:
                message = "当前目标或行动版本不可提交，请核对授权与输入。"
            elif preview.body["status"] == "unknown":
                message = "部分条件缺少判断依据，无法确认。"
            require(session.grant(state, write=True) == grant, "forbidden")
        except (ActionFailure, ActionError):
            preview, message = None, "未取得有效预检，请核对当前权限和输入。"
        await session.transaction(lambda tx: preview_done(tx, run_id, ref, preview, message))
    require(session.grant(state) == grant, "not_found")
    return ref
