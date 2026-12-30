"""在原读取清单上批量核对关联时间规则。只交付完整页组，重读不重新调用函数。"""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from ontology_agent.domain.event_window import (
    EventPlantScope, EventReviewCutoff, event_instant, valid_plant_scope, valid_review,
)

from ._objects import ObjectType, key_type, key_value, verified
from ._read import ReadFailure, call, invalidate, next_cursor, same_value
from .details import DefinitionDetail
from .discovery import ReadAccess
from .query import _sequence
from .related_rule import RelatedRule, TimeRole, bind_related_rule
from .reread import RereadResult, _reread, _text
from .rule import RuleResult
from .verdict import VerdictStop, _coverage, _history_page, _original_rule

type RelatedStop = VerdictStop | Literal["future_actual"]


@dataclass(frozen=True)
class RelatedVerdictResult:
    """成功时逐页保留原键、最大值、判断与时长或缺项。关联来源行须由调用方另证。"""

    stop: RelatedStop | None
    requests: int
    request_ids: tuple[str, ...] = field(default=(), repr=False)
    pages: tuple[dict, ...] | None = field(default=None, repr=False)
    retryable: bool | None = None
    _saved: tuple[tuple[str, dict], ...] = field(default=(), repr=False)


def _items(
    body: dict, plan: RelatedRule, kind: str, pending: set, limited: bool, more: bool,
) -> RelatedStop | None:
    """逐次消去已见的主键，禁止跨页重复、漏键或把受限范围的缺项解释成不存在。"""
    if not (body["items"] or body["missingKeys"]):
        raise ValueError
    gap = None
    for row in body["items"]:
        pending.remove(key_value(kind, row["key"]))
        if not plan.check_item(row):
            gap = "future_actual"
    for missing in body["missingKeys"]:
        pending.remove(key_value(kind, missing["key"]))
        if missing.keys() != {"key", "reason"} or missing["reason"] != ("unresolved" if limited else "not_found"):
            raise ValueError
    if bool(pending) != more:
        raise ValueError
    return gap


async def call_related_verdict(
    access: ReadAccess, rule: RuleResult, owner: ObjectType, keys: Sequence[str | int], *,
    dependencies: Sequence[DefinitionDetail], output: str, duration: str, as_of: str,
    time_roles: Mapping[str, TimeRole], plant_scope: EventPlantScope | None = None,
    review_cutoff: EventReviewCutoff | None = None, max_pages: int = 1,
) -> RelatedVerdictResult:
    """受信端按本次原件核准键来源和各输入的时间用途。只发原键及空参数，不重试或另开清单。"""
    ids: list[str] = []
    pages: list[dict] = []
    directory = access._directory
    if not directory or "call_function" not in access._tools or not directory.data_snapshot:
        return RelatedVerdictResult(access.stop or "unavailable", access.requests)
    if directory.reading:
        return RelatedVerdictResult("busy", access.requests)
    directory.reading = True
    try:
        try:
            kind = key_type(access, owner)
            observed = event_instant(as_of)
            if (
                observed is None or not valid_review(review_cutoff, observed) or not valid_plant_scope(plant_scope)
                or type(max_pages) is not int or max_pages < 0 or not _sequence(keys) or len(keys) > 50
            ):
                raise ReadFailure("contract")
            requested = list(keys)
            pending = {key_value(kind, k) for k in requested}
            if None in pending or len(pending) != len(requested):
                raise ReadFailure("contract")
            plan = bind_related_rule(access, rule, owner, dependencies, output, duration, observed, time_roles)
        except (KeyError, AttributeError, ValueError, TypeError, IndexError, RecursionError):
            raise ReadFailure("contract") from None

        function = {"id": rule.function.ref.ref, "version": rule.function.ref.version}
        params = dict(function=function["id"], keys=requested, arguments={}, dataSnapshot=directory.data_snapshot)
        cursors: set[str] = set()
        cursor = gap = None

        def check(body: dict) -> None:
            nonlocal cursor, gap
            # 等待期间改写原件、重列或失权都会使整组失效。
            _original_rule(access, rule)
            key_type(access, owner)
            for detail in plan.dependencies:
                verified(access, detail, detail.ref.kind)
            try:
                number = len(pages) + 1
                receipt = body["receipt"]
                if (
                    "operation" in body or "groups" in body or not same_value(body["function"], function)
                    or not same_value(body["page"], number) or not same_value(body["release"], directory.release)
                    or body["dataSnapshot"] != directory.data_snapshot or not _text(body["dataVersion"])
                    or str(UUID(receipt)) != receipt or (not pages and receipt in directory.receipts)
                    or (pages and (receipt != pages[0]["receipt"] or body["dataVersion"] != pages[0]["dataVersion"]))
                ):
                    invalidate(access)
                cursor = next_cursor(access, body, number, cursors)
                directory.receipts.add(receipt)
                gap = _coverage(access, body, plan.types, plan.observed, plant_scope, review_cutoff)
                if not gap:
                    gap = _items(body, plan, kind, pending, plant_scope is not None, cursor is not None)
            except (KeyError, AttributeError, ValueError, TypeError, RecursionError):
                invalidate(access)

        while True:
            if len(pages) >= max_pages:
                return RelatedVerdictResult("limit", access.requests, tuple(ids))
            body = await call(access, "call_function", ids, check_response=check, **params)
            if gap:
                return RelatedVerdictResult(gap, access.requests, tuple(ids))
            pages.append(deepcopy(body))
            if cursor is None:
                break
            # 现行按键制品只允许单页。兼容制品也必须实际签发游标，续页只替换它。
            params["cursor"] = cursor
        saved = tuple(zip(ids, deepcopy(pages), strict=True))
        return RelatedVerdictResult(None, access.requests, tuple(ids), tuple(pages), _saved=saved)
    except ReadFailure as error:
        return RelatedVerdictResult(error.stop, access.requests, tuple(ids), retryable=error.retryable)
    finally:
        directory.reading = False


def reread_related_verdict(
    original: RelatedVerdictResult, *, application: str, url: str, token: str,
    max_requests: int, max_bytes: int, timeout: float,
) -> RereadResult:
    """按原回执和页号重核整组。省略的请求与清单先核对本地底稿，绝不重跑函数填补缺项。"""
    try:
        if (
            type(original) is not RelatedVerdictResult or original.stop is not None or original.retryable is not None
            or type(original.pages) is not tuple or not original.pages or type(original.requests) is not int
            or original.requests < len(original.pages) or original.request_ids != tuple(k for k, _ in original._saved)
        ):
            return RereadResult("original", 0)
        pages = deepcopy(original.pages)
        expected = [
            _history_page(body, saved, application)
            for body, (_, saved) in zip(pages, original._saved, strict=True)
        ]
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return RereadResult("original", 0)
    return _reread(
        pages[0]["receipt"], pages[0]["release"], "call_function", original.request_ids, expected,
        application=application, url=url, token=token, max_requests=max_requests, max_bytes=max_bytes, timeout=timeout,
    )
