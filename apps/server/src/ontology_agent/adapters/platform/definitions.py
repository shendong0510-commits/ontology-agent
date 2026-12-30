"""用本轮已核实的工具读取定义。只有同一发布的全部页面通过后才交付定义。"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

from ._read import ReadFailure, ReadStop, call, invalidate, next_cursor, reference
from .discovery import CatalogRef, ReadAccess, _Directory

type DefinitionStop = ReadStop | Literal["too_large"]


@dataclass(frozen=True)
class DefinitionResult:
    """refs 与完整目录的 items 同序。详情入口只接受本次绑定的引用，不能用原文自行拼接。"""

    stop: DefinitionStop | None
    requests: int
    request_ids: tuple[str, ...]
    stopped_page: int | None
    retryable: bool | None = None
    release: int | None = None
    time_zone: str | None = field(default=None, repr=False)
    total_bytes: int | None = None
    # 只有完整目录才有 items，空元组表示已证实为空。授权内容不写入诊断。
    items: tuple[dict[str, Any], ...] | None = field(default=None, repr=False)
    refs: tuple[CatalogRef, ...] = field(default=(), repr=False)


async def list_definitions(access: ReadAccess, *, max_bytes: int) -> DefinitionResult:
    """重列时先清旧依据，失败不能回填。仅完整目录或有效的过大摘要能绑定本轮发布。"""
    access._directory = None
    page = 1
    request_ids: list[str] = []
    items: list[dict] = []
    refs: dict[tuple[str, str], CatalogRef] = {}
    total: int | None = None

    def finish(stop: DefinitionStop | None, retryable: bool | None = None) -> DefinitionResult:
        # 迟到的旧请求不能把新目录的发布和时区带回去。
        summary = stop in (None, "too_large")
        return DefinitionResult(
            stop=stop, requests=access.requests, request_ids=tuple(request_ids),
            stopped_page=page if stop else None, retryable=retryable,
            release=access.release if summary else None, time_zone=access.time_zone if summary else None,
            total_bytes=total if summary else None,
            items=tuple(items) if stop is None else None, refs=tuple(refs.values()) if stop is None else (),
        )

    if type(max_bytes) is not int or max_bytes < 0:
        return finish("contract")
    if not all(isinstance(value, str) and value.strip() for value in (access._ontology, access._application)):
        return finish("contract")

    cursors: set[str] = set()
    params = {}
    try:
        while True:
            body = await call(access, "list_definitions", request_ids, **params)
            cursor = next_cursor(access, body, page, cursors)
            if page == 1:
                release, zone, total = int(body["release"]), body["timeZone"], body.get("totalBytes")
                if type(total) is not int or total < 2:
                    invalidate(access)
            elif body["release"] != release or body["timeZone"] != zone or body.get("totalBytes", total) != total:
                invalidate(access)

            for item in body["items"]:
                if (item["kind"], item["id"]) in refs:
                    invalidate(access)
                reference(access, item, refs)
                items.append(item)
            if total > max_bytes:
                access._directory = _Directory(release, zone)
                return finish("too_large")
            if cursor is None:
                directory = _Directory(release, zone, refs)
                if access.measure_tool is not None or "describe_action" in access._tools:
                    # 与交给调用方的可变目录分离，核对口径或行动时不能改写已列出的定义。
                    directory.listed = dict(zip(refs.values(), deepcopy(items), strict=True))
                access._directory = directory
                return finish(None)
            # 游标绑定首页参数，不能在续页补传响应里的 release。
            params = {"cursor": cursor}
            page += 1
    except ReadFailure as error:
        return finish(error.stop, error.retryable)
