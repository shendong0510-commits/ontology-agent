"""按当前 REST 读权核对查询或函数的原始页组，不暴露原文或部分结果。"""

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from uuid import UUID

import httpx2
from jsonschema import Draft202012Validator

from ._objects import ObjectResult, key_value
from ._read import same_value
from .query import QueryGapReport, QueryPage, _first_reports
from .transport import _endpoint, _private_logs

type RereadStop = Literal[
    "original", "configuration", "budget", "denied", "scope_changed",
    "changed", "not_replayable", "unavailable", "protocol",
]


@dataclass(frozen=True)
class RereadResult:
    """仅整组核实后提供原请求编号和当前行权，规则、字段用途与展示权仍须上层独立核实。"""

    stop: RereadStop | None
    requests: int
    request_ids: tuple[str, ...] = field(default=(), repr=False)
    row_scope: tuple[dict, ...] = field(default=(), repr=False)


class _Stop(Exception):
    """在内部传递固定停因，原始服务端错误不带出适配器。"""

    def __init__(self, reason: RereadStop):
        self.reason = reason


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _instant(value: object) -> bool:
    return _text(value) and Draft202012Validator.FORMAT_CHECKER.conforms(value, "date-time")


def _watermarks(entries) -> dict[str, tuple[str, bool, bool]]:
    """每个对象类型必须有一个已知覆盖时点。延迟随重读时钟改变，无须与原值相等。"""
    result = {}
    for entry in entries:
        if (
            type(entry) is not dict
            or entry.keys() != {"objectType", "coveredThrough", "behind", "lagSeconds", "stale"}
            or not _text(entry["objectType"]) or entry["objectType"] in result
            or not _instant(entry["coveredThrough"])
            or type(entry["lagSeconds"]) is not int or entry["lagSeconds"] < 0
            or type(entry["behind"]) is not bool or type(entry["stale"]) is not bool
        ):
            raise ValueError
        result[entry["objectType"]] = (entry["coveredThrough"], entry["behind"], entry["stale"])
    return result


def _rows(entries) -> dict:
    """每个类型只接纳一项明确的授权范围，厂区明细不能缺失或重复。"""
    rows = {}
    for row in entries:
        name = row["objectType"]
        if not _text(name) or name in rows:
            raise ValueError
        if row["rows"] == "plants":
            plants = row["plants"]
            if (
                row.keys() != {"objectType", "rows", "plants"} or type(plants) is not list
                or not plants or not all(map(_text, plants)) or len(set(plants)) != len(plants)
            ):
                raise ValueError
        elif row["rows"] != "all" or row.keys() != {"objectType", "rows"}:
            raise ValueError
        rows[name] = row
    return rows


def _scope(page: QueryPage, linked: bool) -> tuple[dict, dict]:
    """原件限于已核过的查询页。拒绝重复行列范围、跨类型借用和混入另一查询方式的行。"""
    rows, hidden = _rows(page.row_scope), {}
    for field in page.withheld:
        key = (field["objectType"], field["property"])
        if (
            field.keys() != {"objectType", "property", "reason"} or field["reason"] != "not_released"
            or key[0] not in rows or not _text(key[1]) or key in hidden
        ):
            raise ValueError
        hidden[key] = field
    # 一步关联可能是自关联，也可能经过一个中间类型。
    if not 1 <= len(rows) <= (3 if linked else 1):
        raise ValueError
    for issue in page.issues:
        if (
            issue["objectType"] not in rows or issue["kind"] not in ("out_of_domain", "unmapped", "cardinality")
            or issue.keys() - {"objectType", "kind", "key", "property", "constraint", "link"}
            or ("key" in issue and type(issue["key"]) not in (str, int))
            or any(type(issue[k]) is not str for k in issue.keys() & {"property", "constraint", "link"})
        ):
            raise ValueError
    fields = {"objectType", "key", "title", "properties"}
    if linked:
        fields.add("from")
    for row in page.items:
        if (
            row.keys() != fields
            or row["objectType"] not in rows or type(row["key"]) not in (str, int) or type(row["title"]) is not str
            or (linked and type(row["from"]) not in (str, int)) or type(row["properties"]) is not dict
            or any((row["objectType"], k) in hidden or type(v) not in (int, str, bool, type(None))
                   for k, v in row["properties"].items())
        ):
            raise ValueError
    return rows, hidden


def _check_gap_reports(pages: tuple[QueryPage, ...], linked: bool) -> None:
    """整组重放首次去重。旧缺项组缺少逐页原件，即使去重结果看似完整也不能猜测。"""
    first = pages[0].gap_report
    if first is None:
        if any(page.gap_report is not None or page.missing_keys or page.unlinked for page in pages):
            raise ValueError
        return
    names = {row["objectType"] for row in pages[0].row_scope}
    if (
        type(first) is not QueryGapReport or first.key_type not in ("integer", "string")
        or first.source not in names or first.target not in names or type(first.foreign) is not bool
        or (first.foreign and not linked)
        or len(names - {first.source, first.target}) > (0 if first.foreign else 1)
    ):
        raise ValueError
    origins, gaps = set(), {}
    for page in pages:
        report = page.gap_report
        if (
            type(report) is not QueryGapReport or (report.unlinked is not None) != linked
            or report.key_type != first.key_type or report.foreign is not first.foreign
            or report.source != first.source or report.target != first.target
        ):
            raise ValueError
        for row in page.items:
            origin = key_value(report.key_type, row["from" if linked else "key"])
            if row["objectType"] != report.target or origin is None or origin in gaps:
                raise ValueError
            origins.add(origin)
        missing, unlinked = _first_reports(report, page.row_scope, origins, gaps)
        # 严格比较逐项类型，避免元组相等把布尔键与整数键视为同一个值。
        if (
            not same_value(list(missing), list(page.missing_keys))
            or not same_value(list(unlinked), list(page.unlinked))
        ):
            raise ValueError
    if not gaps:
        raise ValueError


def _original(original: ObjectResult, linked: bool) -> list[dict]:
    """发送前检查原查询组的页序、回执、权限范围和逐页缺项依据。"""
    if (
        type(original) is not ObjectResult or type(linked) is not bool
        or original.stop is not None or original.stopped_page is not None or original.retryable is not None
        or not _text(original.receipt) or str(UUID(original.receipt)) != original.receipt
        or type(original.pages) is not tuple or not original.pages or type(original.request_ids) is not tuple
        or type(original.requests) is not int or original.requests < len(original.pages)
        or len(original.pages) != len(original.request_ids) or not all(map(_text, original.request_ids))
        or len(set(original.request_ids)) != len(original.pages)
    ):
        raise ValueError
    marks = []
    identity = None
    for number, page in enumerate(original.pages, 1):
        if (
            type(page) is not QueryPage or type(page.page) is not int or page.page != number
            or page.receipt != original.receipt or page.request_id != original.request_ids[number - 1]
            or type(page.release) is not int or page.release < 0
            or not _text(page.data_snapshot) or not _text(page.data_version)
            or any(type(group) is not tuple or any(type(row) is not dict for row in group)
                   for group in (page.items, page.issues, page.row_scope, page.withheld, page.freshness,
                                 page.missing_keys, page.unlinked))
        ):
            raise ValueError
        rows, hidden = _scope(page, linked)
        current = (page.release, page.data_snapshot, page.data_version, rows, hidden)
        watermarks = _watermarks(page.freshness)
        if (identity is not None and identity != current) or watermarks.keys() != rows.keys():
            raise ValueError
        marks.append(watermarks)
        identity = current
    _check_gap_reports(original.pages, linked)
    return marks


def _receipt(body: dict, receipt: str, release: int, tool: str, count: int) -> None:
    """说明只证明该回执可尝试重读，显示名和源表不会用作授权或清单号。"""
    if (
        body.keys() != {"receipt", "release", "actor", "readAt", "source", "tool", "pages",
                        "complete", "sources", "replayable"}
        or type(body["actor"]) is not str or not _instant(body["readAt"])
        or type(body["release"]) is not int or type(body["pages"]) is not int
        or type(body["complete"]) is not bool or type(body["replayable"]) is not bool
        or type(body["sources"]) is not list or any(
            type(src) is not dict or src.keys() != {"table", "snapshot"}
            or not _text(src["table"]) or not _text(src["snapshot"]) for src in body["sources"]
        )
    ):
        raise _Stop("protocol")
    if (
        body["receipt"] != receipt or body["release"] != release
        or body["source"] != "agent" or body["tool"] != tool
        or body["pages"] != count or not body["complete"] or not body["replayable"]
    ):
        raise _Stop("not_replayable")


def _check_page(
    body: dict, receipt: str, release: int, number: int, expected: dict, marks: dict, application: str,
) -> tuple[bool, tuple]:
    """先查可见性。权限收窄后平台可能只返回行范围和空数组，不能当作内容变化。"""
    if (
        body.keys() != {"receipt", "release", "page", "same", "result"} or type(body["same"]) is not bool
        or body["receipt"] != receipt or not same_value(body["release"], release)
        or not same_value(body["page"], number) or type(body["result"]) is not dict
    ):
        raise _Stop("protocol")
    result = body["result"]
    if (
        not same_value(result.get("rowScope"), expected["rowScope"])
        or not same_value(result.get("withheld"), expected["withheld"])
    ):
        raise _Stop("scope_changed")
    if result.get("application") != application:
        raise _Stop("denied")
    if (
        result.keys() != expected.keys() | {"application", "freshness"}
        or type(result["freshness"]) is not list
    ):
        raise _Stop("protocol")
    current = _watermarks(result["freshness"])
    # 当前时钟可以让原水位变旧，不能让已经陈旧的水位凭空恢复。
    same = (
        body["same"] and all(same_value(result[k], expected[k]) for k in expected.keys() - {"rowScope", "withheld"})
        and current.keys() == marks.keys()
        and all(now[:2] == marks[name][:2] and (now[2] or not marks[name][2]) for name, now in current.items())
    )
    return same, tuple(result["rowScope"])


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _bad_number(value):
    # 查询结果只传整数，精确小数按字符串传输。拒绝浮点溢出、NaN 和 Infinity。
    raise ValueError


@contextmanager
def _closing(resource):
    """清理失败时不核准本组，也不覆盖已经取得的拒绝或超限等停因。"""
    completed = False
    try:
        yield resource
        completed = True
    finally:
        if close := getattr(resource, "close", None):
            try:
                close()
            except Exception:
                if completed:
                    raise _Stop("unavailable") from None


def _response(response: httpx2.Response, max_bytes: int, deadline: float) -> dict:
    """按流限制总等待与响应体量，错误正文不参与分类，逐层拒绝 JSON 重复键。"""
    if response.status_code in (401, 403, 404):
        raise _Stop("denied")
    if response.status_code != 200:
        raise _Stop("unavailable")
    if (
        response.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json"
        or response.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        raise _Stop("protocol")
    data = bytearray()
    # 只接受未压缩的字节。显式结束迭代，避免超限时嵌套生成器在析构中输出关流异常原文。
    with _closing(iter(response.stream)) as chunks:
        for chunk in chunks:
            if monotonic() >= deadline:
                raise _Stop("unavailable")
            if len(data) + len(chunk) > max_bytes:
                raise _Stop("protocol")
            data.extend(chunk)
    if monotonic() >= deadline:
        raise _Stop("unavailable")
    body = json.loads(
        data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_bad_number, parse_float=_bad_number,
    )
    if type(body) is not dict:
        raise _Stop("protocol")
    return body


def reread_query(
    original: ObjectResult, *, linked: bool, application: str, url: str, token: str,
    max_requests: int, max_bytes: int, timeout: float,
) -> RereadResult:
    """工作线程按当前用户的独立 REST 委托核准一个页组。每次响应单独限制字节和等待，不重试。"""
    try:
        marks = _original(original, linked)
    except (ValueError, TypeError, KeyError, RecursionError):
        return RereadResult("original", 0)
    expected = []
    for page, watermarks in zip(original.pages, marks, strict=True):
        report = page.gap_report
        result = {
            "dataVersion": page.data_version, "items": list(page.items), "issues": list(page.issues),
            "missingKeys": list(report.missing_keys) if report else [],
            "rowScope": list(page.row_scope), "withheld": list(page.withheld),
        }
        if linked:
            result["unlinked"] = list(report.unlinked) if report else []
        expected.append((result, watermarks))
    return _reread(
        original.receipt, original.pages[0].release, "query_objects", original.request_ids, expected,
        application=application, url=url, token=token, max_requests=max_requests, max_bytes=max_bytes, timeout=timeout,
    )


def _reread(
    receipt: str, release: int, tool: str, request_ids: tuple[str, ...], expected: list[tuple[dict, dict]], *,
    application: str, url: str, token: str, max_requests: int, max_bytes: int, timeout: float,
) -> RereadResult:
    """仅接收已核准的回执和逐页预期值。先核实说明，再按原页号重读，不提交业务参数。"""
    if type(max_requests) is not int or max_requests < 1 + len(expected):
        return RereadResult("budget", 0)
    endpoint = _endpoint(url, "/api/v1", token, timeout)
    if endpoint is None or not _text(application) or type(max_bytes) is not int or max_bytes <= 0:
        return RereadResult("configuration", 0)
    root = f"{endpoint}/receipts/{receipt}"
    sent = 0

    def read(page: int | None = None) -> dict:
        nonlocal sent
        request = httpx2.Request(
            "GET" if page is None else "POST", root if page is None else f"{root}/pages/{page}/reread",
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity", "Accept": "application/json"},
            extensions={"timeout": httpx2.Timeout(timeout).as_dict()},
        )
        deadline = monotonic() + timeout
        sent += 1
        with _closing(transport.handle_request(request)) as response:
            return _response(response, max_bytes, deadline)

    try:
        # 直接交给独占传输，每次新建请求，没有客户端 Cookie 存储、跳转或环境代理。
        with _private_logs(), _closing(httpx2.HTTPTransport(trust_env=False, retries=0)) as transport:
            _receipt(read(), receipt, release, tool, len(expected))
            changed = False
            for number, (values, watermarks) in enumerate(expected, 1):
                same, scope = _check_page(read(number), receipt, release, number, values, watermarks, application)
                # 前页的普通内容变化不能掩盖后页失权，整组核完才给出 changed。
                changed |= not same
    except _Stop as error:
        return RereadResult(error.reason, sent)
    except (ValueError, RecursionError):
        return RereadResult("protocol", sent)
    except Exception:
        # 连接、等待、断流和清理异常都不能将 URL、委托或响应带回调用端。
        return RereadResult("unavailable", sent)
    if changed:
        return RereadResult("changed", sent)
    return RereadResult(None, sent, request_ids, scope)
