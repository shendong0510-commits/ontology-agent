"""在已绑定的目录发布内按词查找候选。读到末页并核实所有命中后才登记可查详情的引用。"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from ._read import ReadFailure, ReadStop, call, invalidate, next_cursor, reference
from .discovery import CatalogRef, ReadAccess

type SearchStop = ReadStop | Literal["truncated"]


class SearchMatch(NamedTuple):
    """index 指向原词表中的位置，同一个词出现在不同位置时仍可区分。"""

    index: int
    via: str
    exact: bool


@dataclass(frozen=True, repr=False)
class SearchHit:
    """保留每个同名候选及其出处。替代线索不能作为详情引用。"""

    ref: CatalogRef
    name: str
    group: str
    status: str
    replaced_by: str | None
    matches: tuple[SearchMatch, ...]
    request_id: str


@dataclass(frozen=True)
class SearchResult:
    """仅成功读全后返回 items，空元组表示没有命中，截断不能证明唯一。"""

    stop: SearchStop | None
    requests: int
    request_ids: tuple[str, ...]
    stopped_page: int | None
    retryable: bool | None = None
    items: tuple[SearchHit, ...] | None = field(default=None, repr=False)


def _words(values: Sequence[str]) -> bool:
    """拒绝单个字符串，不能把一个原词拆成多个字符。数量和可选种类另由制品校验。"""
    return isinstance(values, Sequence) and not isinstance(values, str) and all(
        isinstance(value, str) and value.strip() for value in values
    )


def _matches(access: ReadAccess, rows: list[dict], size: int) -> tuple[SearchMatch, ...]:
    """每个下标最多有一个命中途径。别名和链接端名未必随结果返回，不用主名称重新匹配。"""
    matches: dict[int, SearchMatch] = {}
    for row in rows:
        index, via, exact = row["index"], row["via"], row["exact"]
        if type(index) is not int or not 0 <= index < size or index in matches:
            invalidate(access)
        if exact != (via in {"name", "alias", "apiName"}):
            invalidate(access)
        matches[index] = SearchMatch(index, via, exact)
    return tuple(matches.values())


async def search_definitions(
    access: ReadAccess, terms: Sequence[str], *, kinds: Sequence[str] | None = None, max_hits: int,
) -> SearchResult:
    """按运行端给定的词序分页搜索。与目录和详情共用额度，失败或截断时不登记候选。"""
    page = 1
    request_ids: list[str] = []
    hits: dict[tuple[str, str], SearchHit] = {}

    def finish(stop: SearchStop | None, retryable: bool | None = None) -> SearchResult:
        return SearchResult(
            stop=stop, requests=access.requests, request_ids=tuple(request_ids),
            stopped_page=page if stop else None, retryable=retryable,
            items=tuple(hits.values()) if stop is None else None,
        )

    directory = access._directory
    if directory is None or "search_definitions" not in access._tools:
        return finish(access.stop or "unavailable")
    if type(max_hits) is not int or max_hits < 0:
        return finish("contract")
    if not _words(terms) or (kinds is not None and not _words(kinds)):
        return finish("contract")

    # 固定本次调用的原词与种类，后续页面只改变 cursor。
    words = list(terms)
    allowed = list(kinds) if kinds is not None else None
    params: dict[str, list[str] | str] = {"kinds": allowed} if allowed is not None else {}
    pending: dict[tuple[str, str], CatalogRef] = {}
    cursors: set[str] = set()
    try:
        while True:
            body = await call(access, "search_definitions", request_ids, terms=words, **params)
            cursor = next_cursor(access, body, page, cursors)
            for row in body["items"]:
                ref = reference(access, row, pending)
                if ref.key in hits or (allowed is not None and ref.kind not in allowed):
                    invalidate(access)
                hits[ref.key] = SearchHit(
                    ref, row["name"], row["group"], row["status"], row.get("replacedBy"),
                    _matches(access, row["matches"], len(words)), request_ids[-1],
                )
            # 末页也可能越过项数上限。恰好用完额度时只有无后续游标才算读全。
            if len(hits) > max_hits or (cursor is not None and (len(hits) == max_hits or not access.remaining)):
                return finish("truncated")
            if cursor is None:
                directory.refs.update(pending)
                return finish(None)
            params["cursor"] = cursor
            page += 1
    except ReadFailure as error:
        return finish(error.stop, error.retryable)
