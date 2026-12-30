"""普通时间规则只派发已核准的键和参数。单键与集合共用签名检查和原回执重读。"""

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from ontology_agent.domain.event_window import EventPlantScope, EventReviewCutoff, event_instant

from ._objects import ObjectStop, ObjectType, key_type, key_value, verified
from ._read import ReadFailure, call, invalidate, same_value
from .discovery import ReadAccess
from .query import _value
from .reread import RereadResult, _reread, _rows, _text, _watermarks
from .rule import RuleResult

type VerdictStop = ObjectStop | Literal[
    "unresolved", "not_found", "data_issue", "unknown_watermark",
    "pending_update", "lagging", "early_watermark", "late_watermark",
]


@dataclass(frozen=True)
class VerdictResult:
    """仅完整单页交给受权程序。返回成功仍需核对实际时刻、业务覆盖和命中分支。"""

    stop: VerdictStop | None
    requests: int
    request_ids: tuple[str, ...] = field(default=(), repr=False)
    body: dict | None = field(default=None, repr=False)
    retryable: bool | None = None
    _saved: tuple[str, dict] | None = field(default=None, repr=False)


def _original_rule(access: ReadAccess, rule: RuleResult) -> dict:
    """重列和撤权会一并废弃规则。复制或改写正文不能获得新的派发依据。"""
    directory = access._directory
    issued = directory.rules.get(id(rule)) if directory else None
    if not issued or issued[0] is not rule or not same_value(issued[1], rule.rule):
        raise ReadFailure(access.stop or "unavailable")
    verified(access, rule.function, "function")
    return issued[1]


def _arguments(rule: dict, owner: str, arguments: dict, names: Sequence[str]) -> dict:
    """运行端核准时间用途和具体比较。目标名只供本地检查，不能发给平台做选列。"""
    parameter = rule.get("appliesAt")
    outputs = rule["outputs"]
    if (
        rule.get("category") != "rule" or rule["objectType"] != owner
        or not names or not all(_text(k) and k.strip() == k and k in outputs for k in names)
        or len(set(names)) != len(names)
        or not _text(parameter) or type(arguments) is not dict or arguments.keys() != {parameter}
        or _value("timestamp", arguments[parameter]) is None
        or parameter not in rule["inputs"] or len(rule["inputs"]) < 2
    ):
        raise ReadFailure("contract")
    for name in names:
        selected = outputs[name]
        cases = selected.get("cases", ())
        if (
            selected.get("type") != "boolean" or not _text(selected.get("label"))
            or len(cases) != 1 or cases[0].keys() != {"value"} or not cases[0]["value"]
        ):
            raise ReadFailure("contract")
    for name, spec in rule["inputs"].items():
        source = spec["source"]
        if spec["type"] != "timestamp":
            raise ReadFailure("contract")
        if name == parameter:
            if not same_value(source, {"parameter": True}):
                raise ReadFailure("contract")
        else:
            prefix, _, local = source.get("property", "").partition(".")
            if (
                source.keys() != {"property"} or prefix != owner or not local or "." in local
                or local.strip() != local or spec.get("cutoff") != parameter
            ):
                raise ReadFailure("contract")
    return {parameter: arguments[parameter]}


def _output(cell: dict, spec: dict, unknown: set[str]) -> bool:
    """逐项核对缺项说明或命中分支。每列按自己的声明检查，分支号从 1 开始。"""
    if cell.keys() == {"unknown", "missing"}:
        missing = cell["missing"]
        # 缺项说明不能把有值的输入（尤其是核准的观察参数）改称未知。
        return (
            cell["unknown"] is True and type(missing) is list and bool(missing)
            and len(set(missing)) == len(missing) and unknown.issuperset(missing)
        )
    branch = cell.get("case")
    if type(branch) is not int or not 1 <= branch <= len(spec["cases"]):
        return False
    if spec["type"] == "boolean":
        return cell.keys() == {"value", "case"} and type(cell["value"]) is bool
    if spec["type"] == "duration":
        return (
            cell.keys() == {"value", "case", "unit"} and type(cell["value"]) is int
            and cell["unit"] == spec["unit"]
        )
    return False


def _complete(item: dict, rule: dict, arguments: dict) -> bool:
    """核对整行。合法未知留给调用方解释，不能替换成空值、零或否定。"""
    inputs, outputs = item["inputs"], item["outputs"]
    if inputs.keys() != rule["inputs"].keys() or outputs.keys() != rule["outputs"].keys():
        return False
    unknown = set()
    for name, cell in inputs.items():
        if name not in arguments and cell.keys() == {"unknown", "reason"}:
            if cell["unknown"] is not True or not _text(cell["reason"]):
                return False
            unknown.add(name)
            continue
        if cell.keys() != {"value"} or (instant := _value("timestamp", cell["value"])) is None:
            return False
        # 回包允许换时区表示同一时刻，不能替换原请求核准的观察时点。
        if name in arguments and instant != _value("timestamp", arguments[name]):
            return False
    return all(_output(cell, rule["outputs"][name], unknown) for name, cell in outputs.items())


def _header(access: ReadAccess, body: dict, rule: dict) -> None:
    """普通按键调用只有一页，不能接受登记查询或另一组已用过的回执。"""
    directory = access._directory
    snapshot, receipt = body["dataSnapshot"], body["receipt"]
    if (
        "next" in body or "operation" in body or "groups" in body or not same_value(body["page"], 1)
        or not same_value(body["function"], {"id": rule["id"], "version": rule["version"]})
        or directory.data_snapshot not in (None, snapshot) or receipt in directory.receipts
        or str(UUID(receipt)) != receipt
        or not same_value(body["release"], directory.release) or not _text(body["dataVersion"])
    ):
        invalidate(access)
    # 即便本次缺键或水位不足，合法数据页也已开出读取清单，后续不能切换。
    directory.data_snapshot = snapshot
    directory.receipts.add(receipt)


def _coverage(
    access: ReadAccess, body: dict, types: frozenset[str], observed: datetime,
    plant: EventPlantScope | None, review: EventReviewCutoff | None,
) -> VerdictStop | None:
    """普通和关联批查都须逐类型核对行权和覆盖。单厂不能扩至全部，回看不接受截止后的水位。"""
    if body["withheld"] or any(row["rows"] == "none" for row in body["rowScope"]):
        invalidate(access, "forbidden")
    rows = _rows(body["rowScope"])
    if rows.keys() != types or any(
        (row["rows"] != "plants" or row["plants"] != [plant.plant]) if plant else row["rows"] != "all"
        for row in rows.values()
    ):
        invalidate(access, "forbidden")
    if body["issues"]:
        return "data_issue"
    if not body["freshness"] or any("coveredThrough" not in water for water in body["freshness"]):
        return "unknown_watermark"
    marks = _watermarks(body["freshness"])
    if marks.keys() != types:
        invalidate(access)
    for raw, behind, stale in marks.values():
        through = event_instant(raw)
        if through is None:
            return "unknown_watermark"
        if behind:
            return "pending_update"
        if stale and not review:
            return "lagging"
        if through < observed:
            return "early_watermark"
        if review and through > observed:
            return "late_watermark"
    return None


def _page(access: ReadAccess, body: dict, rule: dict, key: str | int) -> VerdictStop | None:
    """核对唯一键和完整覆盖。缺键与行权一同解释，不能把受限范围内的空结果当作不存在。"""
    _header(access, body, rule)
    name = rule["objectType"]
    if body["withheld"] or any(row["rows"] == "none" for row in body["rowScope"]):
        invalidate(access, "forbidden")
    if _rows(body["rowScope"]).keys() != {name}:
        invalidate(access)
    if body["issues"]:
        return "data_issue"
    if not body["freshness"] or any("coveredThrough" not in row for row in body["freshness"]):
        return "unknown_watermark"
    if _watermarks(body["freshness"]).keys() != {name}:
        invalidate(access)
    missing, items = body["missingKeys"], body["items"]
    if missing:
        if items or len(missing) != 1 or not same_value(missing[0]["key"], key):
            invalidate(access)
        if body["rowScope"][0]["rows"] == "all" and missing[0]["reason"] == "not_found":
            return "not_found"
        return "unresolved"
    if (
        len(items) != 1 or not same_value(items[0]["key"], key)
        or not _complete(items[0], rule, body["request"]["arguments"])
    ):
        invalidate(access)
    return None


async def call_verdict(
    access: ReadAccess, rule: RuleResult, owner: ObjectType, key: str | int, arguments: dict,
    *, output: str | None = None,
) -> VerdictResult:
    """独占一次单键读取，不重试。多输出时须指明核准的布尔项，返回完整原件供调用方核验。"""
    ids: list[str] = []
    directory = access._directory
    if not directory or "call_function" not in access._tools:
        return VerdictResult(access.stop or "unavailable", access.requests)
    if directory.reading:
        return VerdictResult("busy", access.requests)
    directory.reading = True
    try:
        original = _original_rule(access, rule)
        if key is None or not same_value(key_value(key_type(access, owner), key), key):
            raise ReadFailure("contract")
        if output is None and len(original["outputs"]) == 1:
            output, = original["outputs"]
        approved = _arguments(original, owner.name, arguments, (output,))
        params = dict(function=original["id"], keys=[key], arguments=approved)
        if directory.data_snapshot is not None:
            params["dataSnapshot"] = directory.data_snapshot
        gap = None

        def check(body: dict) -> None:
            nonlocal gap
            _original_rule(access, rule)
            key_type(access, owner)
            try:
                gap = _page(access, body, original, key)
            except (ValueError, KeyError, TypeError, AttributeError):
                invalidate(access)

        body = await call(access, "call_function", ids, check_response=check, **params)
        if gap:
            return VerdictResult(gap, access.requests, tuple(ids))
        return VerdictResult(None, access.requests, tuple(ids), deepcopy(body), _saved=(ids[0], deepcopy(body)))
    except ReadFailure as error:
        return VerdictResult(error.stop, access.requests, tuple(ids), retryable=error.retryable)
    finally:
        directory.reading = False


def _history_page(body: dict, saved: dict, application: str) -> tuple[dict, dict]:
    """各类判断先比对本地原件。平台的 same 不含函数身份、数据版本和水位。"""
    if (
        not same_value(body, saved) or body["application"] != application
        or str(UUID(body["receipt"])) != body["receipt"]
    ):
        raise ValueError
    expected = {k: body[k] for k in (
        "function", "items", "missingKeys", "rowScope", "withheld", "issues", "dataVersion",
    )}
    return expected, _watermarks(body["freshness"])


def reread_verdict(
    original: VerdictResult, *, application: str, url: str, token: str,
    max_requests: int, max_bytes: int, timeout: float,
) -> RereadResult:
    """当前受众委托只读原回执和第一页。REST 省略的请求及清单必须先与首次调用的底稿一致。"""
    try:
        if (
            type(original) is not VerdictResult or original.stop is not None or original.retryable is not None
            or original._saved is None or original.request_ids != (original._saved[0],)
            or type(original.requests) is not int or original.requests < 1
        ):
            return RereadResult("original", 0)
        body = deepcopy(original.body)
        page = _history_page(body, original._saved[1], application)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return RereadResult("original", 0)
    return _reread(
        body["receipt"], body["release"], "call_function", original.request_ids, [page],
        application=application, url=url, token=token, max_requests=max_requests, max_bytes=max_bytes, timeout=timeout,
    )
