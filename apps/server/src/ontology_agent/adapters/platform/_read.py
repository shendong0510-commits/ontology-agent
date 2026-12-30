"""目录与数据读取共用的单次 MCP 调用、受信制品校验和安全错误分类。"""

import re
from collections.abc import Callable
from typing import Any, Literal, Never

from jsonschema import Draft202012Validator
from mcp import ConnectionClosedError, SessionNotFoundError
from referencing.exceptions import Unresolvable

from .diagnostics import SdkTimer
from .discovery import _DATA_TOOLS, _DIRECTORY_TOOLS, _VERSIONED_TOOLS, CatalogRef, ReadAccess, Stop

type ReadStop = Stop | Literal[
    "unavailable", "contract", "rejected", "unauthenticated", "forbidden",
    "snapshot_expired", "data_not_ready", "state_conflict", "data_unavailable",
]


class ReadFailure(Exception):
    """只在适配器内部传递固定分类，外层保留已计次数和收到的请求标识。"""

    def __init__(self, stop: ReadStop, retryable: bool | None = None):
        self.stop = stop
        self.retryable = retryable


def invalidate(access: ReadAccess, stop: ReadStop = "contract", retryable: bool | None = None) -> Never:
    """授权或回执不再可信时，同一连接上的工具和定义依据一起失效。"""
    access.invalidate()
    raise ReadFailure(stop, retryable)


def valid_version(ref: CatalogRef, release: int) -> bool:
    """规则和口径都按定义版本核对。它可以早于本次发布，不能由调用方另填。"""
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", ref.version)) and int(ref.version) <= release


def next_cursor(access: ReadAccess, body: dict, page: int, seen: set[str]) -> str | None:
    """按连续页号核对。游标只判空白与循环，续页必须原样传回。"""
    if body["page"] != page:
        invalidate(access)
    cursor = body.get("next")
    if cursor is not None:
        if not cursor.strip() or cursor in seen:
            invalidate(access, "invalid_cursor")
        seen.add(cursor)
    return cursor


def reference(
    access: ReadAccess, item: dict, pending: dict[tuple[str, str], CatalogRef],
) -> CatalogRef:
    """同键必须同版。新线索暂存在本轮结果中，完整核实后才能成为下一次读取的起点。"""
    key = item["kind"], item["id"]
    version = item["version"]
    if not all(value.strip() for value in (*key, version)):
        invalidate(access)
    known = access._directory.refs.get(key) if access._directory else None
    ref = known or pending.get(key)
    if ref is None:
        ref = pending[key] = CatalogRef(*key, version)
    elif ref.version != version:
        invalidate(access)
    return ref


def _valid(validator: Draft202012Validator, value: object) -> bool:
    """递归制品在校验时仍可能遇到过深的值，不能让异常原文进入诊断。"""
    try:
        return validator.is_valid(value)
    except (RecursionError, Unresolvable, ValueError, TypeError):
        return False


def same_value(left: object, right: object) -> bool:
    """递归核对 JSON 值与类型，避免 Python 将布尔值当成整数。"""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_value(a, b) for a, b in zip(left, right))
    return left == right


def _reject(access: ReadAccess, name: str, body: dict) -> Never:
    """仅保留运行端能处理的固定分类。数据游标被拒时保留清单，重核权限由运行端负责。"""
    code, status, retry = body["code"], body["status"], body["retryable"]
    if status in (401, 403):
        invalidate(access, "unauthenticated" if status == 401 else "forbidden", retry)
    if code == "snapshot_expired":
        invalidate(access, "snapshot_expired", retry)
    if name in _DATA_TOOLS:
        if code in ("data_not_ready", "state_conflict"):
            invalidate(access, code, retry)
        if code in ("invalid_cursor", "data_unavailable"):
            raise ReadFailure(code, retry)
    if name in _VERSIONED_TOOLS and code == "state_conflict":
        # 平台核实原定义时发现当前发布或权限代次已变化。
        invalidate(access, "state_conflict", retry)
    if code == "invalid_cursor":
        invalidate(access, "invalid_cursor", retry)
    raise ReadFailure("rejected", retry)


async def call(
    access: ReadAccess, name: str, request_ids: list[str], *,
    check_response: Callable[[dict], None] | None = None, **params: Any,
) -> dict:
    """扣一次请求，核实结构与回显后执行单次响应的专有校验。页组与批次仍由调用方核对。"""
    contract = access._tools.get(name)
    if contract is None or (name not in _DIRECTORY_TOOLS and name not in _DATA_TOOLS):
        raise ReadFailure(access.stop or "unavailable")
    # 同名工具也能执行登记查询，单键与批量判断都必须核对函数专有回包。
    if name == "call_function" and check_response is None:
        raise ReadFailure("unavailable")
    directory = access._directory
    arguments = {**params, "ontology": access._ontology}
    if name != "list_definitions":
        if directory is None:
            raise ReadFailure("unavailable")
        # 规则和口径直接带定义版本，同版定义可以跨多个目录发布沿用。
        if name not in _VERSIONED_TOOLS:
            arguments["release"] = directory.release
    if not _valid(contract.input, arguments):
        raise ReadFailure("contract")
    if not access._reserve():
        raise ReadFailure(access.stop or "budget")
    timer = SdkTimer(access, name)
    try:
        try:
            with timer:
                result = await access._session.call_tool(name, arguments)
        except (ConnectionClosedError, SessionNotFoundError):
            invalidate(access, "invalidated")
        except Exception:
            # 平台撤权后也可能按“未知工具”返回协议错误。不能再用旧清单派发。
            invalidate(access, "protocol")

        meta = result.meta or {}
        request_id = meta.get("requestId")
        valid_id = isinstance(request_id, str) and Draft202012Validator.FORMAT_CHECKER.conforms(request_id, "uuid")
        timer.has_request_id = valid_id
        if valid_id:
            request_ids.append(request_id)
        # 等待期间可能已重列或撤权。仍记下请求标识，不交付迟到的内容。
        if access.stop or access._expired() or access._directory is not directory:
            raise ReadFailure("invalidated")
        if name in _DATA_TOOLS and request_ids.count(request_id) > 1:
            invalidate(access)
        if result.result_type != "complete":
            invalidate(access, "protocol")
        body = result.structured_content
        # 完整校验 oneOf 后，只有开放的 Problem 含 code。不能凭额外的 items 推断成功。
        if (
            not valid_id or not isinstance(body, dict) or not _valid(contract.output, body)
            or result.is_error != ("code" in body)
        ):
            invalidate(access)
        # 按定义版本读取时，成功和拒绝都要独立核对元数据中的当前发布。
        release = meta.get("release")
        if (not result.is_error or name in _VERSIONED_TOOLS) and (
            type(release) is not int or (directory is not None and release != directory.release)
        ):
            invalidate(access)
        if result.is_error:
            if body["requestId"] != request_id:
                invalidate(access)
            _reject(access, name, body)
        if (
            not same_value(body["request"], arguments) or body.get("application") != access._application
            or (name not in _VERSIONED_TOOLS and body["release"] != release)
        ):
            invalidate(access)
        if check_response is not None:
            check_response(body)
        timer.outcome = "verified"
        return body
    except ReadFailure as error:
        # 已派发后原件变得不可用，调用依据失效。业务方仍收到原停因。
        timer.outcome = "invalidated" if error.stop == "unavailable" else error.stop
        # 目录的具体失效原因只进受权诊断。定位和交付仍统一废弃整份目录与已有引用。
        if name in _DIRECTORY_TOOLS and error.stop in ("unauthenticated", "forbidden", "snapshot_expired"):
            raise ReadFailure("invalidated", error.retryable) from None
        raise
    finally:
        timer.store()
