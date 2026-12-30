"""核实对象与主键的目录依据，按同一清单和单次读取回执交付完整的数据页组。"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from ._read import ReadFailure, ReadStop, call, invalidate, next_cursor, same_value
from .details import DefinitionDetail
from .discovery import _OBJECT_TOOLS, ReadAccess

type ObjectStop = ReadStop | Literal["busy", "limit"]


@dataclass(frozen=True, repr=False)
class ObjectType:
    """运行端选定的具体类型和主键属性。两件都须是本轮取齐必要依赖的详情原件。"""

    detail: DefinitionDetail
    primary_key: DefinitionDetail

    @property
    def name(self) -> str:
        return self.detail.ref.ref


@dataclass(frozen=True, repr=False)
class ObjectPage:
    """授权端按页复核来源和限制。水位与问题逐页保留，不能只看最后一页。"""

    request_id: str
    receipt: str
    page: int
    release: int
    data_snapshot: str
    data_version: str
    row_scope: tuple[dict, ...]
    withheld: tuple[dict, ...]
    issues: tuple[dict, ...]
    freshness: tuple[dict, ...]
    items: tuple[dict, ...]


@dataclass(frozen=True)
class ObjectResult:
    """仅读全才有 pages。中断时记录已收到的请求标识和停止页，不返回前几页的行。"""

    stop: ObjectStop | None
    requests: int
    request_ids: tuple[str, ...] = field(default=(), repr=False)
    stopped_page: int | None = None
    retryable: bool | None = None
    receipt: str | None = field(default=None, repr=False)
    pages: tuple[ObjectPage, ...] | None = field(default=None, repr=False)


def verified(access: ReadAccess, detail: DefinitionDetail, kind: str) -> dict:
    """检查原件身份和可变内容，返回本次访问保留的底稿。"""
    directory = access._directory
    if not directory or type(detail) is not DefinitionDetail or directory.issued.get(id(detail)) is not detail:
        raise ReadFailure(access.stop or "unavailable")
    saved = directory.definitions[detail.ref].definition
    if detail.ref.kind != kind or not same_value(saved, detail.definition):
        raise ReadFailure("unavailable")
    return saved


def property_name(access: ReadAccess, owner: ObjectType, prop: DefinitionDetail) -> str:
    """目录属性为 Type.local，查询只传 local。外部标识和实际所属类型必须同时匹配。"""
    doc = verified(access, prop, "property")
    prefix, _, local = prop.ref.ref.partition(".")
    if (
        prefix != owner.name or not local or local.strip() != local or "." in local
        or doc.get("objectType") != owner.name
        or owner.detail.ref not in prop.requires
    ):
        raise ReadFailure("contract")
    return local


def key_type(access: ReadAccess, obj: ObjectType) -> str:
    """主键引用不包含基础类型，依据同版的主键属性解释字符串和整数。"""
    if type(obj) is not ObjectType:
        raise ReadFailure("contract")
    doc = verified(access, obj.detail, "objectType")
    property_name(access, obj, obj.primary_key)
    kind = obj.primary_key.definition.get("baseType")
    if doc.get("primaryKey", {}).get("property") != obj.primary_key.ref.ref or kind not in ("string", "integer"):
        raise ReadFailure("contract")
    return kind


def key_value(kind: str, value: object) -> str | int | None:
    """整数键可用十进制字符串回传。只有整数声明才做数值比较，字符串保留前导零。"""
    if kind == "string" and type(value) is str and "\x00" not in value:
        return value
    if kind == "integer":
        if type(value) is str and re.fullmatch(r"-?[0-9]+", value):
            try:
                value = int(value)
            except ValueError:
                return None
        if type(value) is int and -(2**63) <= value < 2**63:
            return value
    return None


def _scope(access: ReadAccess, body: dict, types: set[str], allow_bridge: bool) -> tuple[dict, dict]:
    """按类型和属性核对行列限制。范围和扣留项不能缺失、重报或被返回行绕过。"""
    rows = {item["objectType"]: item for item in body["rowScope"]}
    withheld = {(item["objectType"], item["property"]): item["reason"] for item in body["withheld"]}
    # 多对多可能经一个中间对象连接。它同样有行权限和水位，跨页不可增删或换名。
    extra = rows.keys() - types
    if (
        not types <= rows.keys() or len(rows) != len(body["rowScope"])
        or (extra and not allow_bridge) or len(extra) > 1 or any(not name.strip() for name in extra)
        or any((r["rows"] == "plants") != ("plants" in r) for r in rows.values())
        or (body["items"] and any(r["rows"] == "none" for r in rows.values()))
        or len(withheld) != len(body["withheld"]) or any(name not in rows for name, _ in withheld)
        or {r["objectType"] for r in body["freshness"]} != rows.keys() or len(body["freshness"]) != len(rows)
        or any(r["objectType"] not in rows for r in body["issues"])
    ):
        invalidate(access)
    for row in body["items"]:
        name = row["objectType"]
        if name not in types or any((name, k) in withheld for k in row["properties"]):
            invalidate(access)
    return rows, withheld


async def read_pages(
    access: ReadAccess, name: str, params: dict, types: set[str], check: Callable[[dict, dict], ObjectPage],
    *, max_pages: int, max_rows: int, page_size: int | None, allow_bridge: bool = False,
) -> ObjectResult:
    """数据入口共用一次独占读取。首页固定发参，续页仅更换游标，下一组才带上新清单。"""
    directory = access._directory
    if not directory or name not in _OBJECT_TOOLS or name not in access._tools:
        return ObjectResult(access.stop or "unavailable", access.requests)
    if directory.reading:
        return ObjectResult("busy", access.requests)
    if any(type(n) is not int or n < 0 for n in (max_pages, max_rows)):
        return ObjectResult("contract", access.requests)
    if page_size is not None:
        if type(page_size) is not int or not 1 <= page_size <= 200:
            return ObjectResult("contract", access.requests)
        params["pageSize"] = page_size
    if directory.data_snapshot is not None:
        params["dataSnapshot"] = directory.data_snapshot

    pages: list[ObjectPage] = []
    ids: list[str] = []
    cursors: set[str] = set()
    identity = None
    count = 0

    def finish(stop: ObjectStop | None, retryable: bool | None = None) -> ObjectResult:
        return ObjectResult(
            stop, access.requests, tuple(ids), number if stop else None, retryable,
            pages[0].receipt if pages and directory is access._directory else None,
            tuple(pages) if stop is None else None,
        )

    directory.reading = True
    try:
        while True:
            number = len(pages) + 1
            if number > max_pages or (pages and count == max_rows):
                return finish("limit")
            body = await call(access, name, ids, **params)
            cursor = next_cursor(access, body, number, cursors)
            scope = _scope(access, body, types, allow_bridge)
            receipt, snapshot, version = body["receipt"], body["dataSnapshot"], body["dataVersion"]
            if (
                directory.data_snapshot not in (None, snapshot) or not version.strip()
                or len(body["items"]) > (page_size or 50)
                or (not pages and receipt in directory.receipts)
                or (identity is not None and (receipt, version, scope) != identity)
            ):
                invalidate(access)
            page = check(body, dict(
                request_id=ids[-1], receipt=receipt, page=number, release=body["release"],
                data_snapshot=snapshot, data_version=version, row_scope=tuple(body["rowScope"]),
                withheld=tuple(body["withheld"]), issues=tuple(body["issues"]),
                freshness=tuple(body["freshness"]), items=tuple(body["items"]),
            ))
            if not pages:
                # 即使无索引、超限或下一页被拒，首个有效页也已经开出清单和回执。
                directory.data_snapshot = snapshot
                directory.receipts.add(receipt)
                identity = receipt, version, scope
            pages.append(page)
            count += len(page.items)
            if count > max_rows:
                return finish("limit")
            if cursor is None:
                return finish(None)
            params["cursor"] = cursor
    except ReadFailure as error:
        return finish(error.stop, error.retryable)
    finally:
        directory.reading = False
