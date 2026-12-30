"""按当前身份复核原始交接与证据。查看不预检、不查写入结果，也不把数据库状态推到下一步。"""

from ontology_agent.adapters.platform.action_validation import verify_preview
from ontology_agent.adapters.platform.actions import ActionFailure

from . import action_views
from .action_drafts import review_action_draft, review_action_evidence
from .action_session import ActionError, ActionSession, require
from .action_state import active, given


async def _visible(session, state, grant, item):
    """复核原件只能走 agent_read。历史查看不会拿今天的记录替换当时的依据。"""
    async with session.opened(state, grant) as sets:
        rows = await review_action_evidence(sets, item["checked"])
        if "preview" in item:
            verify_preview(item["checked"], item["preview"])
        return rows


async def _still_current(session, state, grant):
    """长查询期间可能换了账户或提议。拒绝把旧证据拼在另一版确认卡上。"""
    ref = state["ref"]

    def current(tx):
        loaded = given(tx, ref["runId"])
        require(loaded["ref"] == ref)
        if not tx.enabled or not grant.can_write or not grant.can_check or not session.request.principal.can_create:
            return False
        if ref["status"] == "waiting_confirmation":
            return tx.generation == state["generation"] and tx.has_secret(ref["runId"])
        return True

    enabled = await session.transaction(current)
    require(session.grant(state) == grant, "not_found")
    return enabled


async def snapshot(session: ActionSession, run_id: str) -> dict:
    """按项复核。等待确认时任何关键依据不可得都不返回旧提议，未决项仍可只查原意图。"""
    state = await session.transaction(lambda tx: given(tx, run_id))
    grant = session.grant(state)
    ref = state["ref"]
    status = ref["status"]
    public = dict(ref=ref, readOnly=False, question=state["question"], items=[])
    for key in ("message", "parentRunId", "endReason"):
        if key in state:
            public[key] = state[key]
    reviewed = None
    if status == "waiting_input":
        async with session.opened(state, grant) as sets:
            public["editor"] = await review_action_draft(sets, state["draft"])
        reviewed = state["draft"].get("checked")
    for item in state["items"]:
        try:
            if "checked" in item and item["checked"] != reviewed:
                await _visible(session, state, grant, item)
            public["items"].append(action_views.public_item(item))
            if item["state"] == "validated":
                require(status == "waiting_confirmation" and active(state) is item and "proposal" not in public)
                public["proposal"] = action_views.proposal(item, state["proposal"])
        except (ActionError, ActionFailure) as exc:
            if exc.code == "not_found":
                raise
            if item["state"] == "validated":
                raise ActionError("unavailable") from None
            public["message"] = "部分原件暂时无法复核，相关内容已收起。"
            if item["state"] in ("submitting", "unknown"):
                public["items"].append({k: item[k] for k in ("itemRef", "state", "intentRef")})
    require(("proposal" in public) == (status == "waiting_confirmation"), "unavailable")
    public["writesEnabled"] = await _still_current(session, state, grant)
    if not public["writesEnabled"] and status == "waiting_confirmation":
        public["message"] = "本次确认资格已停用。恢复写入后须重新编辑并预检。"
    return public


async def evidence(session: ActionSession, run_id: str, reference: str) -> dict:
    """只解析当前任务已分配的来源号。未决、失权、历史变化分别处理。"""
    state = await session.transaction(lambda tx: given(tx, run_id))
    grant = session.grant(state)
    item = next((i for i in state["items"] if i.get("evidenceRef") == reference), None)
    require(item is not None, "not_found")
    try:
        facts = await _visible(session, state, grant, item)
    except (ActionError, ActionFailure) as exc:
        if exc.code == "not_found":
            raise
        reason = "changed" if exc.code == "conflict" else "unavailable"
        result = {"evidenceRef": reference, "items": [{"ref": reference, "state": reason}]}
    else:
        result = action_views.evidence(item, facts)
    await _still_current(session, state, grant)
    return result
