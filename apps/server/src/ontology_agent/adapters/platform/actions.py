"""行动只读入口。只接受当前独占目录的行动引用，核实发布声明和完整的候选页组。"""

from copy import deepcopy

from ._action_wire import (
    ActionConnection, ActionDelegation, ActionFailure, ActionIdentity, identifier, invoke,
    open_action_read_access, require, text,
)
from ._objects import _scope
from ._read import ReadFailure, same_value, valid_version
from .discovery import CatalogRef, ReadAccess

__all__ = (
    "ActionConnection", "ActionDelegation", "ActionFailure", "ActionIdentity",
    "describe_action", "list_action_candidates", "open_action_read_access",
)


def _directory(access: ReadAccess, ref: CatalogRef):
    """按原件身份核对，跨会话同值的引用也不能借用。"""
    directory = access._directory
    require(directory and not directory.reading and not access.stop and type(ref) is CatalogRef
            and ref.kind == "actionType" and directory.refs.get(ref.key) is ref and ref in directory.listed
            and valid_version(ref, directory.release), "unavailable")
    return directory


def _descriptor(doc: dict) -> None:
    """检查通用参数袋中的单项结构。关联、度量、单位和列属主由当前发布图再次核对。"""
    version = int(doc["version"])
    require(doc["status"] in {"active", "recommended"} and doc.get("kind") == "actionType"
            and doc.get("template") in {"createObject", "modifyObject"}
            and all(text(doc.get(k)) for k in ("id", "name", "objectType", "effect"))
            and type(doc.get("conditionVersion")) is int and 1 <= doc["conditionVersion"] <= version
            and type(doc.get("parameters")) is dict and type(doc.get("conditions")) is list
            and type(doc.get("submitTime")) is list and all(map(text, doc["submitTime"]))
            and len(set(doc["submitTime"])) == len(doc["submitTime"]))
    ids = set()
    for cond in doc["conditions"]:
        require(type(cond) is dict and text(cond.get("id")) and cond["id"] not in ids
                and type(cond.get("version")) is int and 1 <= cond["version"] <= doc["conditionVersion"]
                and text(cond.get("message")) and type(cond.get("left")) is dict
                and cond["left"].get("parameter") in doc["parameters"])
        ids.add(cond["id"])
    targets = candidates = starts = 0
    creating = doc["template"] == "createObject"
    for key, param in doc["parameters"].items():
        require(text(key) and type(param) is dict and text(param.get("name"))
                and type(param.get("required")) is bool and type(param.get("target", False)) is bool)
        if "object" in param:
            require(type(param["object"]) is dict and text(param["object"].get("objectType")))
        if param.get("target"):
            targets += 1
            require(param["required"] and param.get("object", {}).get("objectType") == doc["objectType"]
                    and "property" not in param)
        else:
            require(text(param.get("property")) and param["property"].startswith(doc["objectType"] + "."))
        if "candidates" in param:
            candidates += 1
            require(type(param["candidates"]) is dict and "object" in param
                    and (not creating or param["required"]))
        if "preflight" in param:
            starts += 1
            require(param["required"] and "object" in param and type(param["preflight"]) is list)
    require(targets == int(not creating) and candidates <= 1 and starts == 1, "unsupported")


async def describe_action(access: ReadAccess, ref: CatalogRef) -> dict:
    """仅核实名单中的同一版定义。只读委托的 submittable 必须为假，不用于判断写授权。"""
    directory = _directory(access, ref)
    if ref not in directory.actions:
        result = await invoke(access, "describe_action", {"action": ref.ref, "release": directory.release})
        doc = result["definition"]
        require(access._directory is directory and not result["submittable"]
                and same_value(doc, directory.listed[ref]))
        try:
            _descriptor(doc)
        except (KeyError, TypeError, ValueError):
            raise ActionFailure("contract") from None
        directory.actions[ref] = doc
    return deepcopy(directory.actions[ref])


async def list_action_candidates(
    access: ReadAccess, ref: CatalogRef, *, origin: str | int | None = None, max_pages: int = 8,
    max_rows: int = 500,
) -> tuple[dict, ...]:
    """起点只取服务端已确认的键。首个有效页占用本次快照，漏页或重复项不交付任何候选。"""
    directory = _directory(access, ref)
    doc = directory.actions.get(ref)
    require(doc and all(type(n) is int and n > 0 for n in (max_pages, max_rows)), "unavailable")
    choices = [(k, p) for k, p in doc["parameters"].items() if "candidates" in p]
    require(len(choices) == 1, "unsupported")
    name, param = choices[0]
    target = param["object"]["objectType"]
    linked = "from" in param["candidates"]
    require(linked == (origin is not None) and (not linked or type(origin) is int or text(origin)), "invalid_input")
    args = {"action": ref.ref, "release": directory.release, "pageSize": min(200, max_rows)}
    if linked:
        args["from"] = origin
    if directory.data_snapshot is not None:
        args["dataSnapshot"] = directory.data_snapshot
    pages, keys, options, cursors = [], set(), set(), set()
    first = None
    directory.reading = True
    try:
        for number in range(1, max_pages + 1):
            page = await invoke(access, "list_action_candidates", args)
            rows = page["items"]
            receipt, snapshot = page["receipt"], page["dataSnapshot"]
            require(access._directory is directory and page["page"] == number and page["parameter"] == name
                    and page["version"] == int(ref.version) and identifier(receipt) and identifier(snapshot)
                    and text(page["dataVersion"]) and directory.data_snapshot in (None, snapshot)
                    and len(rows) <= args["pageSize"] and not page["issues"] and not page["withheld"])
            sources = {item["objectType"] for item in page["rowScope"]}
            require(target in sources and len(sources) <= (3 if linked else 1)
                    and all(item["rows"] != "none" for item in page["rowScope"]))
            scope = _scope(access, page, sources, False)
            stamp = (receipt, page["dataVersion"], scope)
            if first is None:
                total = page.get("total")
                require(type(total) is int and receipt not in directory.receipts)
                directory.data_snapshot = snapshot
                directory.receipts.add(receipt)
                require(total <= max_rows, "limit")
                first = stamp
            else:
                require(stamp == first and page.get("total", total) == total)
            for row in rows:
                key, option = row["key"], row["optionKey"]
                require(row["objectType"] == target and text(option) and option not in options
                        and (type(key) is int or text(key)) and str(key) not in keys)
                keys.add(str(key))
                options.add(option)
            pages.append(page)
            cursor = page.get("next")
            if cursor is None:
                require(len(keys) == total)
                return tuple(pages)
            require(rows and len(keys) < total and text(cursor) and cursor not in cursors)
            cursors.add(cursor)
            args["cursor"] = cursor
        raise ActionFailure("limit")
    except ReadFailure:
        access.invalidate()
        raise ActionFailure("contract") from None
    except ActionFailure:
        # 首张页已登记快照和回执。后续断页、错批或超限都要废止本次访问，禁止继续拼组。
        access.invalidate()
        raise
    finally:
        directory.reading = False
