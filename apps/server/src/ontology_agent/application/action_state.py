"""行动任务的逐项状态与事务交接。公开引用只描述已提交事实，版本和事件在同一个事务推进。"""

from copy import deepcopy
from datetime import timedelta

from ontology_agent.adapters.platform.action_validation import instant

from .action_drafts import _seal
from .action_session import ActionSession, public_ref, require

TERMINAL = frozenset({"cancelled", "expired", "applied", "invalid"})


def active(state: dict) -> dict | None:
    """首项未决时，后面的草稿不得先行预检、确认或派发。"""
    return next((item for item in state["items"] if item["state"] not in TERMINAL), None)


def bump(state: dict, status: str):
    ref = state["ref"]
    ref.update(version=ref["version"] + 1, lastEventId=ref["lastEventId"] + 1, status=status)


def given(tx, run_id):
    result = tx.read(run_id)
    require(result is not None, "not_found")
    return result


def write_gate(tx, generation=None):
    require(tx.enabled, "writes_paused")
    require(generation is None or generation == tx.generation)


def current_item(state: dict, command: dict) -> None:
    """先核任务状态，再核是否只变更当前项。第一次请求预检时还没有分配项号。"""
    editing = command["mode"] == "edit"
    ref = state["ref"]
    require(ref["version"] == command["expectedVersion"])
    require(ref["status"] == ("waiting_confirmation" if editing else "waiting_input"))
    if item := active(state):
        require(item["state"] == ("validated" if editing else "drafted"))
        fields = command.get("items", [])
        target = command.get("itemRef") or (fields[0].get("itemRef") if len(fields) == 1 else None)
        require(target == item["itemRef"])
        require(editing or len(fields) == 1 and fields[0].get("itemRef", target) == target)
    else:
        require(not editing and not state["items"])


def _remaining(draft, pending):
    """上一项已终结，归档依据留在该项。仅把后续原输入及所属选项送回编辑区。"""
    remaining = deepcopy(draft)
    remaining.pop("integrity")
    remaining.pop("parent", None)
    editor = remaining["editor"]
    editor.pop("prefills", None)
    editor["items"] = [i for i in editor["items"] if i.get("itemRef") in pending]
    require([i["itemRef"] for i in editor["items"]] == pending)
    selected = {v["optionRef"] for i in editor["items"] for v in i["fields"] if "optionRef" in v}
    for spec in remaining["binding"].values():
        for param in spec["params"].values():
            if param["kind"] == "object" and "options" in param:
                param["options"] = [x for x in param["options"] if x["optionRef"] in selected]
            selected.update(x["optionRef"] for x in param.get("options", ()))
    for action in editor["actions"]:
        by_ref = {p["parameterRef"]: p for p in remaining["binding"][action["actionRef"]]["params"].values()}
        action["parameters"] = [by_ref[p["parameterRef"]] for p in action["parameters"]]
    remaining["options"] = {k: v for k, v in remaining["options"].items() if k in selected}
    remaining["checks"] = [c for c in remaining["checks"] if c.get("itemRef") in pending]
    remaining["checked"] = None
    return _seal(remaining)


def advance(state: dict, *, end_reason="completed"):
    """单项结束后再准备下一项，不能把前一项的确认、票据或失败应用于其他项。"""
    for key in ("proposal", "leaseUntil", "message"):
        state.pop(key, None)
    pending = [i["itemRef"] for i in state["items"] if i["state"] not in TERMINAL]
    if pending:
        require(active(state)["state"] == "drafted")
        state["draft"] = _remaining(state["draft"], pending)
        bump(state, "waiting_input")
    else:
        state["endReason"] = end_reason
        state.pop("draft", None)
        bump(state, "ended")


def accept_draft(tx, state, draft, display, mode, lease_seconds):
    """只在已核通过的预检上领取一次运行资格。外部网络调用发生在本事务提交之后。"""
    state.pop("message", None)
    if previous := state.pop("proposal", None):
        state.setdefault("superseded", []).append({"proposal": previous, "item": active(state)})
    state["draft"] = draft
    state["generation"] = tx.generation
    entries = [i for i in draft["editor"]["items"] if "itemRef" in i]
    refs = [i["itemRef"] for i in entries]
    pending = [i for i in state["items"] if i["state"] not in TERMINAL]
    require(len(set(refs)) == len(refs) and (not pending or refs == [i["itemRef"] for i in pending]))
    state["items"] = [i for i in state["items"] if i["state"] in TERMINAL]
    state["items"].extend({"state": "drafted", "itemRef": ref} for ref in refs)
    checked = draft["checked"]
    if checked is not None:
        item = active(state)
        require(mode == "preview" and item and item["itemRef"] == checked["itemRef"])
        item.update(checked=checked, display=display, evidenceRef=public_ref())
        state["leaseUntil"] = (tx.now() + timedelta(seconds=lease_seconds)).isoformat()
        bump(state, "running")
    else:
        if mode == "preview":
            item = active(state)
            blocked = next((row for row in draft["checks"] if row.get("status") == "blocked"), None)
            require(item and blocked and blocked["itemRef"] == item["itemRef"])
            item["message"] = blocked["message"]
        bump(state, "waiting_input")
    tx.save(state)


def preview_done(tx, run_id, claim, preview, message):
    """预检回包不可跨过取消、停写、到期或版本变化。非通过回包只保留可纠正的草稿。"""
    state = given(tx, run_id)
    if state["ref"] != claim or state["ref"]["status"] != "running":
        return
    item = active(state)
    timely = tx.now() < instant(state.pop("leaseUntil"))
    if not timely or not tx.enabled or state["generation"] != tx.generation:
        preview, message = None, "预检已失效，请重新核定。"
    if preview is not None:
        item["preview"] = preview.body
    if preview and preview.confirmation and tx.now() < instant(preview.expires_at):
        bump(state, "waiting_confirmation")
        meta = dict(proposalId=public_ref(), itemRef=item["itemRef"], proposalVersion=state["ref"]["version"],
                    expiresAt=preview.expires_at)
        state["proposal"] = meta
        item.update(state="validated", proposalId=meta["proposalId"], confirmationExpiresAt=meta["expiresAt"])
        tx.save(state, confirmation=preview.confirmation)
    else:
        bump(state, "waiting_input")
        item["message"] = message or "预检未通过，请核对输入后重新预检。"
        tx.save(state)


async def expire_previews(session: ActionSession) -> int:
    """启动与定时清理共用同一入口。只处理未同意的项，不把读取快照变成状态命令。"""
    def expire(tx):
        processed = 0
        for run_id in tx.due():
            state = given(tx, run_id)
            status = state["ref"]["status"]
            if status == "waiting_confirmation":
                active(state).update(state="expired", message="已过确认期限，本项未提交。")
                advance(state, end_reason="expired")
            elif status == "running" and state.get("leaseUntil"):
                state.pop("leaseUntil")
                active(state)["message"] = "预检未完成，请重新核定。"
                bump(state, "waiting_input")
            else:
                continue
            tx.save(state)
            processed += 1
        return processed

    return await session.settle(expire)
