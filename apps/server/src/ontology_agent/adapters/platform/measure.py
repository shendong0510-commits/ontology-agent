"""从本次完整目录合批读取明细合计口径。只核对声明，不执行登记查询或读取业务行。"""

import re
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field

from ._read import ReadFailure, ReadStop, call, invalidate, same_value, valid_version
from .discovery import CatalogRef, ReadAccess, _Directory
from .query import _sequence, _value
from .reread import _text


@dataclass(frozen=True, repr=False)
class MeasureItem:
    """definition 保留整项原文。取证前仍须重核原件、所需详情与本次业务读权。"""

    ref: CatalogRef
    definition: dict
    requires: tuple[CatalogRef, ...]
    request_id: str


@dataclass(frozen=True)
class MeasureResult:
    """成功时两组按输入顺序分别交付。缺项只表示未提供口径，不能据此认定唯一或计零。"""

    stop: ReadStop | None
    requests: int
    request_ids: tuple[str, ...] = field(default=(), repr=False)
    retryable: bool | None = None
    items: tuple[MeasureItem, ...] | None = field(default=None, repr=False)
    missing: tuple[CatalogRef, ...] = field(default=(), repr=False)


def verify_measure(access: ReadAccess, item: MeasureItem) -> bool:
    """仅核准未改写的签发原件。重列同版目录或重新连接后须重新获取。"""
    directory = access._directory
    return (
        directory is not None and access.measure_tool is not None
        and type(item) is MeasureItem and directory.issued_measures.get(id(item)) is item
        and same_value(item.definition, directory.measures[item.ref])
    )


def _queries(directory: _Directory, refs: Sequence[CatalogRef]) -> tuple[CatalogRef, ...]:
    """先逐项验原件再去重，避免同值副本混进批次。超限交由上层决定是否完整分批。"""
    if not _sequence(refs):
        raise ReadFailure("contract")
    unique = {}
    for ref in refs:
        if (
            type(ref) is not CatalogRef or not all(type(part) is str for part in ref) or ref.kind != "query"
            or directory.refs.get(ref.key) is not ref or ref not in directory.listed
        ):
            raise ReadFailure("unavailable")
        query = directory.listed[ref]
        if (
            query.get("status") not in ("active", "recommended") or query.get("operation") != "objects"
            or query.get("implementation") != {"kind": "view"} or query.get("parameters") != {}
        ):
            raise ReadFailure("unavailable")
        request = query.get("request")
        if (
            not valid_version(ref, directory.release) or not re.fullmatch(r"[A-Z][A-Za-z0-9]{0,63}", ref.ref)
            or not _text(query.get("name")) or type(request) is not dict or request.keys() != {"objectSet", "select"}
            or not _sequence(request["select"]) or type(request["objectSet"]) is not dict
            or not _text(request["objectSet"].get("objectType"))
        ):
            raise ReadFailure("contract")
        unique[ref] = None
        if len(unique) > 32:
            raise ReadFailure("contract")
    return tuple(unique)


def _unique_texts(values: object) -> bool:
    """只核对非空、互异的文本数组，不改写常量或声明顺序。"""
    return (
        type(values) is list and bool(values) and all(_text(v) and _value("string", v) is not None for v in values)
        and len(set(values)) == len(values)
    )


def _dependency_version(dep: CatalogRef, declared: str, effective: int, release: int) -> bool:
    """声明取自查询生效时。只有对象能在此后换版，参与计算的属性和关系必须同版。"""
    if declared == dep.version:
        return valid_version(dep, effective)
    return (
        dep.kind == "objectType" and valid_version(dep._replace(version=declared), effective)
        and valid_version(dep, release) and effective < int(dep.version)
    )


def _dependencies(directory: _Directory, ref: CatalogRef, item: dict, *, tool: str) -> tuple[CatalogRef, ...]:
    """按登记查询和口径重建依赖集合。回包只能引用完整目录已签发的条目。"""
    extended = tool in ("get_measure_v2", "get_measure_v3")
    query = directory.listed[ref]
    request = query["request"]
    source, measure = request["objectSet"], item["measure"]
    detail, subject = item["objectType"], measure["subject"]
    if (
        item["name"] != query["name"] or source["objectType"] != detail
        or not _text(measure["name"]) or not all(map(_text, measure.get("aliases", ())))
        or measure["empty"] not in ("zero", "unknown")
    ):
        raise ValueError

    effective = int(ref.version)
    required = {}
    for row in item["requires"]:
        dep = directory.refs[row["kind"], row["id"]]
        current = directory.listed[dep]
        if (
            dep in required or not _dependency_version(dep, row["version"], effective, directory.release)
            or not _text(row["name"]) or row["name"] != current["name"]
            or (dep.kind == "objectType" and current.get("status") not in ("active", "recommended"))
        ):
            raise ValueError
        # 原件保留声明时的版本，核对主键、关系和列只用本批目录中的当前定义。
        required[dep] = current
    used = set()

    def use(kind: str, name: str) -> dict:
        dependency = directory.refs[kind, name]
        used.add(dependency)
        return required[dependency]

    def column(owner: str, name: str) -> dict:
        prefix, _, local = name.partition(".")
        prop = use("property", name)
        if prefix != owner or not local or "." in local or local.strip() != local or prop["objectType"] != owner:
            raise ValueError
        return prop

    def key(owner: str, name: str) -> str:
        kind = column(owner, name)["baseType"]
        if kind not in ("integer", "string") or use("objectType", owner)["primaryKey"]["property"] != name:
            raise ValueError
        return kind

    def link(parent: str, child: str, name: str, foreign: str, kind: str) -> None:
        edge = use("linkType", name)
        if (
            edge["from"] != parent or edge["to"] != child or edge["cardinality"] not in ("one-to-one", "one-to-many")
            or column(child, foreign)["baseType"] != kind
        ):
            raise ValueError

    def quantity(owner: str, name: str, unit_name: str) -> None:
        amount, unit = column(owner, name), column(owner, unit_name)
        if (
            amount["baseType"] != "decimal" or amount["role"] != "quantity" or "unit" in amount
            or amount["unitProperty"] != unit_name or unit["baseType"] != "string"
        ):
            raise ValueError

    def condition(owner: str, node: dict) -> None:
        prop = column(owner, node["property"])
        if prop.get("filterable") is not True:
            raise ValueError
        if node["op"] == "isNull":
            return
        if node["op"] == "in":
            if (
                not extended or prop["baseType"] != "string" or node.keys() != {"op", "property", "values"}
                or len(node["values"]) > 500 or not _unique_texts(node["values"])
            ):
                raise ValueError
            return
        kind, value = prop["baseType"], node["value"]
        # 登记的整数常量仅允许精确整数，与可用十进制串传递的大主键不同。
        if (
            node.keys() != {"op", "property", "value"} or _value(kind, value) is None
            or (kind == "integer" and (type(value) is not int or abs(value) >= 2**53))
            or (kind == "decimal" and not re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?", value))
            or (node["op"] != "eq" and kind not in ("integer", "decimal", "date", "timestamp"))
        ):
            raise ValueError

    key(detail, measure["primaryKey"])
    subject_kind = key(subject, measure["subjectKey"])
    link(subject, detail, measure["subjectLink"], measure["subjectForeignKey"], subject_kind)
    quantity(detail, measure["quantity"], measure["unit"])
    for name in measure.get("timestamps", ()):
        stamp = column(detail, name)
        if stamp["baseType"] != "timestamp" or stamp["role"] != "actualTime":
            raise ValueError
    if "baseline" in measure:
        baseline = measure["baseline"]
        quantity(subject, baseline["quantity"], baseline["unit"])
        if not _text(baseline["differenceName"]):
            raise ValueError
    if "balance" in measure:
        balance = measure["balance"]
        if (
            not extended or "baseline" not in measure or balance.keys() != {"name", "deductions"}
            or not _text(balance["name"]) or not _unique_texts(balance["deductions"])
            or measure["quantity"] in balance["deductions"]
        ):
            raise ValueError
        # 附加量可能不在登记视图的选列里，仍要逐列核对明细归属、主量单位及完整依赖。
        for name in balance["deductions"]:
            quantity(detail, name, measure["unit"])
    if "parent" in measure:
        parent = measure["parent"]
        owner = parent["objectType"]
        link(owner, detail, parent["link"], parent["foreignKey"], key(owner, parent["primaryKey"]))
        link(subject, owner, parent["subjectLink"], parent["subjectForeignKey"], subject_kind)
        # 明细集合从 v2 开始可用，上级集合必须由 v3 完整声明，即使只有一个允许值。
        allowed = ("eq", "in") if tool == "get_measure_v3" else ("eq",)
        if parent["where"]["op"] not in allowed:
            raise ValueError
        condition(owner, parent["where"])

    # 目录只在选列与筛选的属性位置使用局部名。条件常量即使长得像列名也不能改。
    def qualify(name: str) -> str:
        return name if "." in name else f"{detail}.{name}"

    selected = {qualify(name) for name in request["select"]}
    if (
        len(selected) != len(request["select"]) or measure["primaryKey"] not in selected
        or ("where" in source) != ("where" in item)
    ):
        raise ValueError
    for name in selected:
        column(detail, name)
    if "where" in source:
        where = deepcopy(source["where"])
        pending = [where]
        while pending:
            node = pending.pop()
            if node["op"] == "and":
                pending.extend(node["conditions"])
                continue
            if node["op"] == "not" and node["condition"]["op"] == "isNull":
                node = node["condition"]
            elif node["op"] not in ("eq", "gt", "gte", "lt", "lte", "in"):
                raise ValueError
            node["property"] = qualify(node["property"])
            condition(detail, node)
        if not same_value(where, item["where"]):
            raise ValueError
    if used != required.keys():
        raise ValueError
    return tuple(required)


async def get_measure(access: ReadAccess, refs: Sequence[CatalogRef]) -> MeasureResult:
    """一次只读 1 至 32 个不同查询的定义，不拆分、不重试，不建立数据清单。"""
    ids: list[str] = []
    directory = access._directory
    tool = access.measure_tool
    if directory is None or tool is None:
        return MeasureResult(access.stop or "unavailable", access.requests)
    try:
        roots = _queries(directory, refs)
        pending = {(ref.ref, ref.version): ref for ref in roots}
        found = {}

        def check(body: dict) -> None:
            # 先核完分割及每项声明，再一起签发。旧版可见项突然缺失同样会撤销旧依据。
            try:
                for row in body["items"]:
                    ref = pending.pop((row["query"], row["version"]))
                    deps = _dependencies(directory, ref, row, tool=tool)
                    found[ref] = MeasureItem(ref, deepcopy(row), deps, ids[0])
                for row in body["missing"]:
                    pending.pop((row["query"], row["version"]))
                if pending:
                    raise ValueError
                for ref in roots:
                    current = found[ref].definition if ref in found else None
                    if ref in directory.measures and not same_value(directory.measures[ref], current):
                        raise ValueError
            except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
                invalidate(access)

        params = [dict(query=ref.ref, version=ref.version) for ref in roots]
        await call(access, tool, ids, check_response=check, refs=params)
        items = tuple(found[ref] for ref in roots if ref in found)
        missing = tuple(ref for ref in roots if ref not in found)
        for item in items:
            directory.measures[item.ref] = deepcopy(item.definition)
            directory.issued_measures[id(item)] = item
        directory.measures.update(dict.fromkeys(missing))
        return MeasureResult(None, access.requests, tuple(ids), items=items, missing=missing)
    except ReadFailure as error:
        return MeasureResult(error.stop, access.requests, tuple(ids), retryable=error.retryable)
