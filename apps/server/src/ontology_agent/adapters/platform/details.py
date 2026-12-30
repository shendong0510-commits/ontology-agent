"""按当前目录的可见引用分批核对定义，沿必要依赖取齐同版依据。"""

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

from ._read import ReadFailure, ReadStop, call, invalidate, reference, same_value
from .discovery import CatalogRef, ReadAccess

type DetailStop = ReadStop | Literal["missing", "limit"]


@dataclass(frozen=True)
class DefinitionDetail:
    """保留获准的原件和本次请求出处。运行端另行批准可用于模型选择的说明。"""

    ref: CatalogRef = field(repr=False)
    definition: dict[str, Any] = field(repr=False)
    requires: tuple[CatalogRef, ...] = field(repr=False)
    related: tuple[CatalogRef, ...] = field(repr=False)
    request_id: str


@dataclass(frozen=True)
class DetailResult:
    """只有已核清全部必要依赖时才返回 items。missing 不区分不存在与当前不可见。"""

    stop: DetailStop | None
    requests: int
    request_ids: tuple[str, ...]
    retryable: bool | None = None
    missing: tuple[CatalogRef, ...] = field(default=(), repr=False)
    items: tuple[DefinitionDetail, ...] | None = field(default=None, repr=False)


async def get_definitions(
    access: ReadAccess, refs: Sequence[CatalogRef], *, max_definitions: int,
) -> DetailResult:
    """核实本次授权下的起点，每批最多 50 项。关联线索留给调用方，不自动展开。"""
    request_ids: list[str] = []
    details: list[DefinitionDetail] = []
    missing: list[CatalogRef] = []

    def finish(stop: DetailStop | None, retryable: bool | None = None) -> DetailResult:
        return DetailResult(
            stop=stop, requests=access.requests, request_ids=tuple(request_ids), retryable=retryable,
            missing=tuple(missing) if stop == "missing" else (),
            items=tuple(details) if stop is None else None,
        )

    directory = access._directory
    if directory is None or not refs or "get_definitions" not in access._tools:
        return finish(access.stop or "unavailable")
    # 必须先逐一核实身份，再去重。相同的值可能来自另一连接或已经失效的目录。
    roots = tuple(refs)
    if not roots or any(
        type(ref) is not CatalogRef or not all(type(part) is str for part in ref)
        or directory.refs.get(ref.key) is not ref for ref in roots
    ):
        return finish("unavailable")
    if type(max_definitions) is not int or max_definitions < 0:
        return finish("contract")

    queue = list(dict.fromkeys(roots))
    seen = set(queue)
    pending: dict[tuple[str, str], CatalogRef] = {}
    try:
        while len(details) < len(queue):
            if len(queue) > max_definitions:
                return finish("limit")
            batch = queue[len(details):len(details) + 50]
            body = await call(
                access, "get_definitions", request_ids,
                refs=[{"kind": ref.kind, "id": ref.ref} for ref in batch],
            )
            # found 与 missing 必须恰好分割请求集合。缺项也要核对完本批，防止漏报或冒领。
            expected = {ref.key: ref for ref in batch}
            found = {}
            for row in body["items"]:
                ref = reference(access, row["definition"], pending)
                if expected.pop(ref.key, None) is not ref:
                    invalidate(access)
                requires = tuple(reference(access, item, pending) for item in row["requires"])
                related = tuple(reference(access, item, pending) for item in row.get("related", ()))
                # 选列和筛选可能分别取回同一属性。版本相同却给出不同类型或依赖时，两份都不能用。
                previous = directory.definitions.get(ref)
                if previous and (
                    not same_value(previous.definition, row["definition"]) or set(previous.requires) != set(requires)
                ):
                    invalidate(access)
                found[ref] = DefinitionDetail(ref, row["definition"], requires, related, request_ids[-1])
            for item in body["missing"]:
                ref = expected.pop((item["kind"], item["id"]), None)
                if ref is None:
                    invalidate(access)
                missing.append(ref)
            if expected:
                invalidate(access)
            if missing:
                return finish("missing")

            # 按原请求顺序展开，首次入队即标记，回边和多条路径共享的依赖只读一次。
            for ref in batch:
                detail = found[ref]
                details.append(detail)
                for dependency in detail.requires:
                    if dependency not in seen:
                        seen.add(dependency)
                        queue.append(dependency)
    except ReadFailure as error:
        return finish(error.stop, error.retryable)

    directory.refs.update(pending)
    for detail in details:
        if detail.ref not in directory.definitions:
            directory.definitions[detail.ref] = deepcopy(detail)
        directory.issued[id(detail)] = detail
    return finish(None)
