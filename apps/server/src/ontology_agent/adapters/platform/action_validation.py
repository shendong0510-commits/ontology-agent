"""单项预检与原件交叉核对。提交对象、变更和各项默认值只能由这次核准输入导出。"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from ._action_wire import ActionConnection, ActionFailure, ActionIdentity, identifier, require, text
from ._read import same_value
from .actions import _descriptor


@dataclass(frozen=True, repr=False)
class ActionPreview:
    """body 供账本受保护区域保存。凭据单独交给密封存储，公开结果由上层逐字段投影。"""

    body: dict
    confirmation: str | None = None
    expires_at: str | None = None


def instant(value: str) -> datetime:
    """只比较带偏移时间，既不假定服务器本地时区，也不拿业务观察时点判断凭据有效期。"""
    try:
        result = datetime.fromisoformat(value)
        require(result.utcoffset() is not None)
        return result
    except (ValueError, TypeError, OverflowError):
        raise ActionFailure("contract") from None


def equal(kind: str | None, left: object, right: object) -> bool:
    """平台存储后小数可能补零，时间也可换偏移。普通文本与对象键不能按数字近似。"""
    if same_value(left, right):
        return True
    if kind == "timestamp" and text(left) and text(right):
        return instant(left) == instant(right)
    if kind == "decimal" and text(left) and text(right):
        try:
            return Decimal(left) == Decimal(right)
        except InvalidOperation:
            return False
    if kind == "integer" and type(left) in (int, str) and type(right) in (int, str):
        return str(left) == str(right)
    return False


def receipts(checked: dict) -> list[str]:
    """稳定去重，按完整集合判上限。不能截掉最后一项证明，预检回执也不能凑数。"""
    values = checked.get("receipts")
    require(type(values) is list and values and all(map(identifier, values)), "missing_evidence")
    unique = list(dict.fromkeys(values))
    require(len(unique) <= 20, "evidence_limit")
    return unique


def validation_args(checked: dict) -> dict:
    """输入仅含本次已核定项。缺省保留省略，禁止用 null 清除字段或由调用方伪造补齐值。"""
    receipts(checked)
    doc, values = checked["definition"], checked["parameters"]
    _descriptor(doc)
    fields = doc["parameters"]
    release, snapshot = checked["release"], checked["dataSnapshot"]
    require(type(release) is int and release >= int(doc["version"]) and identifier(snapshot))
    require(type(values) is dict and values.keys() <= fields.keys(), "invalid_input")
    candidates = False
    for name, param in fields.items():
        if name not in values:
            require(not param["required"] or "default" in param, "invalid_input")
            continue
        value = values[name]
        require(text(value) or type(value) in (bool, int), "invalid_input")
        if "object" in param:
            obj = checked["objects"].get(name)
            require(type(obj) is dict and type(value) in (str, int)
                    and obj.get("objectType") == param["object"]["objectType"]
                    and same_value(obj.get("key"), value), "invalid_input")
        if "candidates" in param:
            candidates = True
    require(candidates == ("optionKey" in checked), "invalid_input")
    args = dict(action=doc["id"], release=release, dataSnapshot=snapshot, parameters=deepcopy(values))
    if candidates:
        require(text(checked["optionKey"]), "invalid_input")
        args["optionKey"] = checked["optionKey"]
    return args


def _property(checked: dict, name: str, field: str):
    """键都来自发布声明。缺少原列与原值为空有不同含义。"""
    obj = checked["objects"][name]
    owner, _, key = field.partition(".")
    require(owner == obj["objectType"] and key in obj["properties"], "missing_evidence")
    return obj["properties"][key]


def _values(checked: dict) -> dict:
    values = dict(checked["parameters"])
    for name, p in checked["definition"]["parameters"].items():
        if name not in values and "default" in p:
            default = p["default"]
            if default.keys() == {"value"}:
                values[name] = default["value"]
            else:
                ref = default["fromObject"]
                values[name] = _property(checked, ref["parameter"], ref["property"])
        if name in values:
            require(values[name] is not None)
            if p.get("baseType") == "integer" or "object" in p and type(values[name]) is int:
                # 平台以文本回传超出安全整数范围的键值。
                value = int(values[name])
                values[name] = value if -(2**53) < value < 2**53 else str(value)
    return values


def conditions(doc: dict, outcome: dict, values: dict) -> None:
    """逐个核验条件版本与身份。不适用只能来自省略左侧可选参数，不能借此跳过必填条件。"""
    good = outcome["status"] in {"met", "applied"}
    require(len(outcome["conditions"]) == len(doc["conditions"]))
    for rule, reply in zip(doc["conditions"], outcome["conditions"], strict=True):
        require(all(same_value(rule[k], reply[k]) for k in ("id", "version", "message")))
        name = rule["left"]["parameter"]
        skipped = (name not in values and not doc["parameters"][name]["required"]
                   and rule["op"] not in ("isNull", "notNull"))
        if good or reply["status"] == "not_applicable":
            require(reply["status"] == ("not_applicable" if skipped else "met"))
    errors = outcome.get("parameterErrors", [])
    require(all(e["parameter"] in doc["parameters"] for e in errors))
    if good:
        require(not errors)
    elif outcome["status"] in {"invalid", "failed"}:
        require(errors or any(c["status"] == "failed" for c in outcome["conditions"]))


def _coverage(checked: dict, result: dict) -> None:
    """按实际对象和原点查的行权核对预检来源，水位覆盖业务截止即可，不比较不同查询的版本号。"""
    obj = result["objects"]
    used = {o["objectType"] for o in obj.values()}
    rows = {v["objectType"]: v for v in result["rowScope"]}
    fresh = {v["objectType"]: v for v in result["freshness"]}
    expected = {r["objectType"]: r for r in checked["rowScope"]}
    require(used == rows.keys() == fresh.keys() and len(rows) == len(result["rowScope"]) == len(result["freshness"])
            and len(expected) == len(checked["rowScope"]) and not result["issues"] and not result["withheld"])
    for key, row in rows.items():
        require(key in expected and same_value(expected[key], row) and row["rows"] != "none")
        mark = fresh[key]
        require(not mark["behind"] and "unknownReason" not in mark and "coveredThrough" in mark
                and instant(mark["coveredThrough"]) >= instant(checked["asOf"]), "incomplete_evidence")


def primary(defined: dict, body: dict) -> str | int:
    """修改用目标，新建有候选用候选键，其余新建使用本次签发的预览键。"""
    creating = defined["template"] == "createObject"
    for name, param in defined["parameters"].items():
        if param.get("target") or creating and "candidates" in param:
            return body["parameters"][name]
    return body["changes"][0]["key"]


def _change(checked: dict, change: dict, values: dict) -> None:
    """从冻结输入复现可见的预计写入集。修改时与原值相同的字段不会出现在变更中。"""
    doc = checked["definition"]
    create = doc["template"] == "createObject"
    fields, writes, previous = doc["parameters"], {}, {}
    require(change["created"] == create and change["objectType"] == doc["objectType"]
            and change["submitTime"] == doc["submitTime"])
    if create:
        require(identifier(change["key"]) and "before" not in change)
    else:
        target = next(k for k, p in fields.items() if p.get("target"))
        require(same_value(change["key"], values[target]))
        previous.update((key, _property(checked, target, key)) for key in doc["submitTime"])
    for name, value in values.items():
        param = fields[name]
        if "property" not in param:
            continue
        prop = param["property"]
        if not create:
            original = _property(checked, target, prop)
            if equal(param.get("baseType"), original, value):
                continue
            previous[prop] = original
        require(prop not in writes and prop not in doc["submitTime"])
        writes[prop] = value
    require((writes or doc["submitTime"]) and same_value(change["set"], writes)
            and same_value(change.get("before", {}), previous))


def verify_preview(checked: dict, body: dict) -> None:
    """仅服务端按当前已核事实复验。非就绪结果永远不能转成确认卡。"""
    doc = checked["definition"]
    require(body["release"] == checked["release"] and body["version"] == int(doc["version"])
            and body["conditionVersion"] == doc["conditionVersion"]
            and body["dataSnapshot"] == checked["dataSnapshot"] and text(body["dataVersion"])
            and body["page"] == 1 and identifier(body["receipt"]) and body["receipt"] not in receipts(checked))
    conditions(doc, body, body["parameters"])
    if body["status"] != "met":
        require(not body["changes"])
        return
    values = _values(checked)
    require(same_value(values, body["parameters"]) and len(body["changes"]) == 1)
    objects = {k: p["object"]["objectType"] for k, p in doc["parameters"].items() if "object" in p and k in values}
    require(objects.keys() == body["objects"].keys())
    for name, owner in objects.items():
        row = body["objects"][name]
        require(row["objectType"] == owner and same_value(row["key"], values[name]))
    _coverage(checked, body)
    _change(checked, body["changes"][0], values)


async def validate_action(connection: ActionConnection, identity: ActionIdentity, checked: dict) -> ActionPreview:
    """单项核查完成后才可调用一次。只有所有字段逐项一致的可提交版本才交付独立凭据。"""
    try:
        source = deepcopy(checked)
        args = validation_args(source)
        body = await connection._single(identity, "validate_action", args)
        token = body.pop("confirmation", None)
        expires = body.pop("confirmationExpiresAt", None)
        verify_preview(source, body)
        if body["status"] == "met" and body["submittable"]:
            require(text(token) and text(expires))
            instant(expires)
            return ActionPreview(body, token, expires)
        require(token is None and expires is None)
        return ActionPreview(body)
    except (KeyError, ValueError, TypeError, AttributeError, StopIteration, RecursionError):
        raise ActionFailure("contract") from None
