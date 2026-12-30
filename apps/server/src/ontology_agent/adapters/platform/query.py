"""按当前目录与受信条件查询对象或一步关联，核对实际起止对和缺项说明。"""

import operator
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field

from ._objects import ObjectPage, ObjectResult, ObjectType, key_type, key_value, property_name, read_pages, verified
from ._read import ReadFailure, invalidate, same_value
from .details import DefinitionDetail
from .discovery import ReadAccess

_COMPARE = {
    "eq": operator.eq, "gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le,
    "contains": operator.contains,
}


@dataclass(frozen=True, repr=False)
class Condition:
    """运行方已批准的一个筛选条件。属性须用当前详情原件，值沿用平台传输格式。"""

    property: DefinitionDetail
    op: Literal["eq", "gt", "gte", "lt", "lte", "contains"]
    value: str | int | bool


@dataclass(frozen=True, repr=False)
class LinkStep:
    """运行端已核准的一步方向。链接和终点沿用本轮详情，端名取自起点一侧。"""

    target: ObjectType
    link: DefinitionDetail
    direction: Literal["forward", "reverse"]
    api_name: str
    allow_trial: bool = False


@dataclass(frozen=True, repr=False)
class QueryGapReport:
    """按原顺序保留本页报告。起止类型和外键方向用于结合逐页行权复核允许的原因。"""

    key_type: Literal["string", "integer"]
    source: str
    target: str
    foreign: bool
    missing_keys: tuple[dict, ...]
    unlinked: tuple[dict, ...] | None


@dataclass(frozen=True, repr=False)
class QueryPage(ObjectPage):
    """缺键和未关联分开保留原因与首次出现的页。关联行的 from 始终指向起点。"""

    missing_keys: tuple[dict, ...]
    unlinked: tuple[dict, ...] = ()
    # 整组无缺项时保持旧底稿格式。有缺项时每页都保留报告，包括空报告。
    gap_report: Annotated[QueryGapReport | None, Field(exclude_if=lambda value: value is None)] = None


def _first_reports(
    report: QueryGapReport, row_scope: tuple[dict, ...], origins: set, gaps: dict, requested: set | None = None,
) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """首读与重读共用同一去重规则。按起点累计分类和原因，只交付本页首次出现的报告。"""
    rows = {r["objectType"]: r["rows"] for r in row_scope}
    start = rows[report.source]

    def first(items: tuple, field: str, reasons: set[str]) -> tuple[dict, ...]:
        if type(items) is not tuple:
            raise ValueError
        new, reported = [], set()
        for item in items:
            if type(item) is not dict or item.keys() != {"key", "reason"} or type(item["reason"]) is not str:
                raise ValueError
            key = key_value(report.key_type, item["key"])
            claim = (field, item["reason"])
            if (
                key is None or (requested is not None and key not in requested) or key in origins or key in reported
                or item["reason"] not in reasons or gaps.get(key, claim) != claim
            ):
                raise ValueError
            reported.add(key)
            if key not in gaps:
                gaps[key] = claim
                # 两个字段都是标量。业务侧修改去重报告不能连同逐页原件一起改掉。
                new.append(item.copy())
        return tuple(new)

    missing = first(report.missing_keys, "missingKeys", {"not_found" if start == "all" else "unresolved"})
    if report.unlinked is None:
        return missing, ()
    # 终点和途经的中间对象都可读全，才能确认没有关联。起点自身的空外键可以单独核实。
    related = (rows.keys() - {report.source}) | {report.target}
    complete = all(rows[name] == "all" for name in related)
    reasons = {"unmatched" if report.foreign else "empty"} if complete else {"unresolved"}
    if report.foreign:
        reasons.add("missing_key")
    return missing, first(report.unlinked, "unlinked", reasons if start != "none" else set())


def _value(kind: str, raw: object):
    """仅在核对时按平台基础类型解释非空值。格式不符返回 None，传输和交付保留原值。"""
    if kind in ("string", "integer"):
        return key_value(kind, raw)
    if kind == "boolean":
        return raw if type(raw) is bool else None
    if type(raw) is not str:
        return None
    if kind == "decimal" and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", raw):
        return Decimal(raw)
    try:
        if kind == "date" and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            return date.fromisoformat(raw)
        if kind == "timestamp" and re.fullmatch(
            r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:[Zz]|[+-]\d\d:[0-5]\d)", raw, re.ASCII,
        ):
            return datetime.fromisoformat(raw.upper())
    except ValueError:
        return None
    return None


def _sequence(values: Sequence) -> bool:
    """显式传入的空集合和裸字符串都不能当作省略条件。"""
    return isinstance(values, Sequence) and not isinstance(values, (str, bytes, bytearray)) and bool(values)


def _projection(access: ReadAccess, owner: ObjectType, select: Sequence[DefinitionDetail]) -> dict[str, str]:
    """选列按已核实的局部属性名发出，冻结本次核对返回行所需的类型。"""
    if not _sequence(select):
        raise ReadFailure("contract")
    columns = {}
    for prop in select:
        name = property_name(access, owner, prop)
        kind = prop.definition.get("baseType")
        if name in columns or kind not in ("string", "integer", "boolean", "decimal", "date", "timestamp"):
            raise ReadFailure("contract")
        columns[name] = kind
    return columns


def _can_filter(doc: dict, op: str) -> bool:
    """平台对包含词同时要求可筛选和可搜索的文本列。仅有搜索索引不授予范围读取资格。"""
    return op in _COMPARE and doc.get("filterable") is True and (
        op != "contains" or doc.get("baseType") == "string" and doc.get("searchable") is True
    )


def _filters(access: ReadAccess, owner: ObjectType, where: Sequence[Condition]) -> tuple[dict, list]:
    """只构造单项比较或一层合取。平台条件树的 100 项限额也计入 and 节点。"""
    if not _sequence(where) or len(where) > 99:
        raise ReadFailure("contract")
    terms, checks = [], []
    for term in where:
        if type(term) is not Condition or type(term.op) is not str:
            raise ReadFailure("contract")
        name = property_name(access, owner, term.property)
        doc = term.property.definition
        value = _value(doc.get("baseType"), term.value)
        # LOCATE 对空串也会命中，不能把它用成无条件扫描。非空片段原样传递，百分号等均是字面值。
        if not _can_filter(doc, term.op) or value is None or term.op == "contains" and not value.strip():
            raise ReadFailure("contract")
        terms.append({"property": name, "op": term.op, "value": term.value})
        checks.append((name, _COMPARE[term.op], value))
    return (terms[0] if len(terms) == 1 else {"op": "and", "conditions": terms}), checks


def _link(access: ReadAccess, start: ObjectType, step: LinkStep) -> str:
    """起止类型通过核实后，复查允许方向与端名。基数用于解释中间对象和外键缺失。"""
    doc = verified(access, step.link, "linkType")
    side, other = ("from", "to") if step.direction == "forward" else ("to", "from")
    allowed = {"active", "recommended"}
    if step.allow_trial is True:
        allowed.add("trial")
    if (
        step.direction not in ("forward", "reverse") or step.direction not in doc.get("queryable", ())
        or doc.get(side) != start.name or doc.get(other) != step.target.name
        or not {start.detail.ref, step.target.detail.ref}.issubset(step.link.requires)
        or not isinstance(step.api_name, str) or not step.api_name or step.api_name.strip() != step.api_name
        or doc.get("ends", {}).get(side, {}).get("apiName") != step.api_name
        or any(d.get("status") not in allowed for d in (start.detail.definition, step.target.detail.definition, doc))
        or doc.get("cardinality") not in ("one-to-one", "one-to-many", "many-to-many")
    ):
        raise ReadFailure("contract")
    return doc["cardinality"]


async def query_objects(
    access: ReadAccess, object_type: ObjectType, *, select: Sequence[DefinitionDetail],
    max_pages: int, max_rows: int, keys: Sequence[str | int] | None = None,
    where: Sequence[Condition] | None = None, page_size: int | None = None, around: LinkStep | None = None,
) -> ObjectResult:
    """直查可按键或条件。一步关联必须给键，where 限定起点，select 只选终点字段。"""
    try:
        kind = key_type(access, object_type)
        obj = {"objectType": object_type.name}
        target, target_kind, cardinality = object_type, kind, None
        if around is not None:
            if type(around) is not LinkStep or keys is None:
                raise ReadFailure("contract")
            target, target_kind = around.target, key_type(access, around.target)
            cardinality = _link(access, object_type, around)
            obj["searchAround"] = {"link": around.api_name}
        columns = _projection(access, target, select)
        requested, checks = set(), []
        if keys is not None:
            if not _sequence(keys) or len(keys) > 500:
                raise ReadFailure("contract")
            obj["keys"] = list(keys)
            requested = {key_value(kind, raw) for raw in obj["keys"]}
            if None in requested:
                raise ReadFailure("contract")
        if where is not None:
            obj["where"], checks = _filters(access, object_type, where)
        if not requested and not checks:
            raise ReadFailure("contract")
    except ReadFailure as error:
        return ObjectResult(error.stop, access.requests)

    start_pk = object_type.primary_key.ref.ref.partition(".")[2]
    pk = target.primary_key.ref.ref.partition(".")[2]
    used = {(target.name, name) for name in (*columns, pk)}
    used.add((object_type.name, start_pk))
    used.update((object_type.name, name) for name, _, _ in checks)
    pairs, origins, targets, gaps = set(), set(), {}, {}
    foreign = around is not None and around.direction == "reverse" and cardinality != "many-to-many"
    reports = []

    def check(body: dict, fields: dict) -> QueryPage:
        if (not around and "unlinked" in body) or any(
            (item["objectType"], item["property"]) in used for item in body["withheld"]
        ):
            invalidate(access)
        for row in body["items"]:
            key = key_value(target_kind, row["key"])
            origin = key_value(kind, row.get("from")) if around else key
            props = row["properties"]
            if (
                row["objectType"] != target.name or (not around and "from" in row)
                or key is None or origin is None or origin in gaps or (origin, key) in pairs
                or (requested and origin not in requested) or props.keys() != columns.keys()
            ):
                invalidate(access)
            values = {name: _value(dtype, props[name]) for name, dtype in columns.items()}
            if any(props[k] is not None and v is None for k, v in values.items()) or values.get(pk, key) != key:
                invalidate(access)
            # 共享终点仍是不同的起止对。终点的字段不能替代起点同名的筛选属性。
            values[pk] = key
            if around:
                first = targets.setdefault(key, row)
                if first is not row and (row["title"] != first["title"] or not same_value(props, first["properties"])):
                    invalidate(access)
                values = {start_pk: origin}
            for name, compare, expected in checks:
                if name in values and (values[name] is None or not compare(values[name], expected)):
                    invalidate(access)
            pairs.add((origin, key))
            origins.add(origin)

        report = QueryGapReport(
            kind, object_type.name, target.name, foreign, tuple(body["missingKeys"]),
            tuple(body["unlinked"]) if "unlinked" in body else None,
        )
        try:
            missing, unlinked = _first_reports(report, fields["row_scope"], origins, gaps, requested)
        except ValueError:
            invalidate(access)
        reports.append(report)
        # 平台在筛选前核对键。可见但不满足 where 的对象既没有行，也不会报告缺键。
        if not checks and "next" not in body and origins | gaps.keys() != requested:
            invalidate(access)
        return QueryPage(**fields, missing_keys=missing, unlinked=unlinked)

    result = await read_pages(
        access, "query_objects", {"objectSet": obj, "select": list(columns)}, {object_type.name, target.name}, check,
        max_pages=max_pages, max_rows=max_rows, page_size=page_size, allow_bridge=cardinality == "many-to-many",
    )
    if result.pages and gaps:
        pages = tuple(replace(page, gap_report=raw) for page, raw in zip(result.pages, reports, strict=True))
        return replace(result, pages=pages)
    return result
