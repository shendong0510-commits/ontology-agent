"""图外单次提交及原意图查询。只接受已登记、与预检一致的参数，不能在失败或查证中重发。"""

from copy import deepcopy

from ._action_wire import ActionConnection, ActionFailure, ActionIdentity, identifier, require, text
from ._read import same_value
from .action_validation import conditions, equal, instant, primary, receipts, validation_args, verify_preview


def freeze_attempt(
    checked: dict, preview: dict, *, run: str, intent_id: str, attempt_id: str, idempotency_key: str,
) -> dict:
    """同意时固定请求。只返回可先入账的部分，确认凭据等唯一派发者取得资格再解封。"""
    try:
        require(all(text(v) and len(v) <= 256 for v in (run, intent_id, attempt_id, idempotency_key))
                and preview["status"] == "met" and preview["submittable"] is True
                and not {"confirmation", "confirmationExpiresAt", "request"}.intersection(preview))
        validation_args(checked)
        verify_preview(checked, preview)
        doc = checked["definition"]
        return {
            "action": doc["id"], "version": str(preview["version"]), "object": primary(doc, preview),
            "parameters": deepcopy(preview["parameters"]), "evidence": receipts(checked),
            "intentId": intent_id, "attemptId": attempt_id, "run": run, "idempotencyKey": idempotency_key,
        }
    except (KeyError, ValueError, TypeError, AttributeError, StopIteration, RecursionError):
        raise ActionFailure("contract") from None


def _matched(checked: dict, preview: dict, attempt: dict) -> dict:
    expected = freeze_attempt(
        checked, preview, run=attempt["run"], intent_id=attempt["intentId"],
        attempt_id=attempt["attemptId"], idempotency_key=attempt["idempotencyKey"],
    )
    require(same_value(attempt, expected))
    return expected


def _compare_changes(defined: dict, proposed: dict, result: dict) -> None:
    """对照获准的实际写入。平台可能按当前列权扣下部分结果，不能用预检中的值填回。"""
    require(len(result["changes"]) == 1)
    changed = result["changes"][0]
    owner = defined["objectType"]
    require(changed["objectType"] == owner and changed["created"] is proposed["created"]
            and same_value(changed["key"], proposed["key"]))
    fields = {p["property"]: p.get("baseType") for p in defined["parameters"].values() if "property" in p}
    hidden = set()
    material = set(proposed["set"]) | set(proposed["submitTime"])
    for row in result["withheld"]:
        field = owner + "." + row["property"]
        require(row["objectType"] == owner and field in material and field not in hidden)
        hidden.add(field)
    actual = changed["set"]
    require(actual.keys() == material - hidden)
    require(changed["submitTime"] == [p for p in proposed["submitTime"] if p not in hidden])
    for field, value in actual.items():
        if field in proposed["submitTime"]:
            require(instant(value) == instant(result["appliedAt"]))
        else:
            require(equal(fields[field], value, proposed["set"][field]))
    require(("before" in changed) == ("before" in proposed))
    before = changed.get("before", {})
    require(before.keys() == proposed.get("before", {}).keys() - hidden)
    for name, value in before.items():
        require(equal(fields.get(name, "timestamp"), value, proposed["before"][name]))


def _outcome(defined: dict, preview: dict, attempt: dict, body: dict, *, checking: bool) -> dict:
    """查证只认本账的唯一尝试。未知、拒绝、扣留、已生效分别核对，不使用对象当前值推断。"""
    if body["status"] == "unknown":
        require(checking)
        instant(body["checkedAt"])
        return body
    require(body["release"] == preview["release"] and identifier(body["operationId"])
            and identifier(body["receipt"]) and body["receipt"] not in (preview["receipt"], *attempt["evidence"]))
    if checking or "attempts" in body:
        require(body.get("attempts") == [attempt["attemptId"]])
    conditions(defined, body, attempt["parameters"])
    common = {"status", "release", "application", "operationId", "receipt", "conditions", "validation"}
    if body["status"] == "invalid":
        require(body["validation"] == {"result": "INVALID"} and not {"changes", "effect", "appliedAt"} & body.keys())
        common.add("parameterErrors")
    else:
        require(body["status"] == "applied" and body["validation"] == {"result": "VALID"})
        effect = body["effect"]
        require(all(same_value(effect[k], attempt[k]) for k in (
            "action", "version", "object", "parameters", "intentId", "attemptId",
        )))
        require(effect["operationId"] == body["operationId"]
                and effect["ref"] == "action-operations/" + body["operationId"])
        instant(body["appliedAt"])
        _compare_changes(defined, preview["changes"][0], body)
        common.update(("changes", "appliedAt", "withheld"))
    # effect 带有内部意图与参数，核实后不再向上转交，查证与即时结果采用相同投影。
    return {key: value for key, value in body.items() if key in common}


async def submit_action(
    connection: ActionConnection, identity: ActionIdentity, *, checked: dict, preview: dict,
    attempt: dict, confirmation: str,
) -> dict:
    """只允许派发事务已提交的唯一持有者调用一次。除可信凭据拒绝外，异常均须保留原意图。"""
    try:
        require(text(confirmation), "invalid_input")
        source, proposed = deepcopy(checked), deepcopy(preview)
        request = _matched(source, proposed, attempt)
        result = await connection._single(identity, "submit_action", request | {"confirmation": confirmation})
        return _outcome(source["definition"], proposed, request, result, checking=False)
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise ActionFailure("contract") from None


async def check_action(
    connection: ActionConnection, identity: ActionIdentity, *, checked: dict, preview: dict, attempt: dict,
) -> dict:
    """只按原意图及原尝试查证。此处不判定凭据失效，期限由账本按平台 checkedAt 比较。"""
    try:
        source, proposed = deepcopy(checked), deepcopy(preview)
        request = _matched(source, proposed, attempt)
        result = await connection._single(identity, "check_action", {
            "intentId": request["intentId"], "attemptId": request["attemptId"],
        })
        return _outcome(source["definition"], proposed, request, result, checking=True)
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise ActionFailure("contract") from None
