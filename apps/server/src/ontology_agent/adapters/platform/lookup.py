"""按已核实的类型和查找前提发送原话，逐行保留精确命中和待核实的建议。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from unicodedata import normalize

from ._objects import ObjectPage, ObjectResult, ObjectType, key_type, key_value, read_pages
from ._read import ReadFailure, invalidate
from .discovery import ReadAccess

type Constraints = Mapping[str, tuple[ObjectType, str | int]]


@dataclass(frozen=True, repr=False)
class LookupPage(ObjectPage):
    """unique 只描述本次平台精确匹配，不足以证明用户指代。行内 match 与实际回显原样保留。"""

    status: str
    coverage: str
    unique: bool
    searched: tuple[str, ...]
    corrections: tuple[str, ...]


def _constraints(access: ReadAccess, obj: ObjectType, supplied: Constraints) -> tuple[dict, dict]:
    """前提角色一一绑定到已核实的对象类型。发送原键，比较时才按声明解释整数键。"""
    required = obj.detail.definition.get("lookupRequires", ())
    if not isinstance(supplied, Mapping) or len(supplied) != len(required):
        raise ReadFailure("contract")
    values, kinds = {}, {}
    for req in required:
        role = req["role"]
        pair = supplied.get(role)
        if not role.strip() or role in values or not isinstance(pair, tuple) or len(pair) != 2:
            raise ReadFailure("contract")
        target, value = pair
        kind = key_type(access, target)
        if (
            target.name != req["objectType"] or target.detail.ref not in obj.detail.requires
            or key_value(kind, value) is None
        ):
            raise ReadFailure("contract")
        values[role], kinds[role] = value, kind
    return values, kinds


async def lookup_objects(
    access: ReadAccess, object_type: ObjectType, text: str, *, constraints: Constraints,
    max_pages: int, max_rows: int, by: Literal["name", "code"] | None = None, page_size: int | None = None,
) -> ObjectResult:
    """用受权运行端给出的原词和前提键查找。不选实例，不自动重查或补写未回显的别名。"""
    if not isinstance(text, str) or not text.strip() or by not in (None, "name", "code"):
        return ObjectResult("contract", access.requests)
    try:
        kind = key_type(access, object_type)
        values, kinds = _constraints(access, object_type, constraints)
    except ReadFailure as error:
        return ObjectResult(error.stop, access.requests)
    name = object_type.name
    params = {"objectType": name, "text": text, "constraints": values}
    if by:
        params["by"] = by
    term = normalize("NFKC", text).strip().lower()
    seen: set[str | int] = set()
    similar = None
    index = None

    def check(body: dict, fields: dict) -> LookupPage:
        nonlocal similar, index
        page = LookupPage(
            **fields, status=body["status"], coverage=body["coverage"], unique=body["unique"],
            searched=tuple(body["searched"]), corrections=tuple(body["corrections"]),
        )
        more = "next" in body
        if page.coverage != ("partial" if more else "complete"):
            invalidate(access)
        if page.status == "no_index":
            if page.page != 1 or more or page.items or page.unique or page.searched or page.corrections:
                invalidate(access)
            return page

        # 前提被扣留时平台应返回 no_index，不能把换了搜索范围的结果合并为同一组。
        if (
            not page.searched or any(item["property"] in page.searched for item in page.withheld)
            or (by and by not in page.corrections)
            or index not in (None, (page.searched, page.corrections))
            or (more and not page.items)
        ):
            invalidate(access)
        index = page.searched, page.corrections
        for row in page.items:
            key = key_value(kind, row["key"])
            actual, match = row.get("constraints", {}), row["match"]
            if (
                row["objectType"] != name or key is None or key in seen
                or actual.keys() != values.keys()
                or any(key_value(t, actual[k]) != key_value(t, values[k]) for k, t in kinds.items())
                or (by and match != by)
                or (similar is not None and similar != (match == "similar"))
            ):
                invalidate(access)
            # 平台只对原词做 NFKC。别名和相似建议不一定能从标题、编码或重点属性复现。
            if match in ("name", "code"):
                value = row.get("title" if match == "name" else "code")
                if match not in page.corrections or value is None or value.strip().lower() != term:
                    invalidate(access)
            seen.add(key)
            similar = match == "similar"
        if page.unique != (page.page == 1 and not more and len(seen) == 1 and not similar):
            invalidate(access)
        return page

    return await read_pages(
        access, "lookup_objects", params, {name}, check,
        max_pages=max_pages, max_rows=max_rows, page_size=page_size,
    )
