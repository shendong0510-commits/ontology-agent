"""在对象查询已绑定的清单上批查普通时间规则。保留完整单页，历史查看沿用原回执。"""

from collections.abc import Sequence
from copy import deepcopy

from ontology_agent.domain.event_window import (
    EventPlantScope, EventReviewCutoff, event_instant, valid_plant_scope, valid_review,
)

from ._objects import ObjectType, key_type, key_value, property_name, verified
from ._read import ReadFailure, call, invalidate, same_value, valid_version
from .discovery import ReadAccess
from .query import _sequence
from .rule import RuleResult
from .verdict import VerdictResult, _arguments, _complete, _coverage, _header, _original_rule


def _dependencies(access: ReadAccess, rule: RuleResult, owner: ObjectType) -> None:
    """按签发的直接依赖核实输入属性。同名可见属性不能代替函数声明的来源。"""
    required = set(rule.function.requires)
    if owner.detail.ref not in required or len(required) != len(rule.function.requires):
        raise ReadFailure("contract")
    issued = {d.ref: d for d in access._directory.issued.values() if d.ref in required}
    if issued.keys() != required:
        raise ReadFailure("unavailable")
    for detail in (*issued.values(), owner.primary_key):
        doc = verified(access, detail, detail.ref.kind)
        if "status" in doc and doc["status"] not in ("active", "recommended"):
            raise ReadFailure("unavailable")
        if not valid_version(detail.ref, access.release):
            raise ReadFailure("contract")
    properties = {ref.ref: item for ref, item in issued.items() if ref.kind == "property"}
    for spec in rule.rule["inputs"].values():
        if name := spec["source"].get("property"):
            prop = properties[name]
            property_name(access, owner, prop)
            if prop.definition["baseType"] != "timestamp":
                raise ReadFailure("contract")


async def call_row_verdicts(
    access: ReadAccess, rule: RuleResult, owner: ObjectType, keys: Sequence[str | int], *,
    outputs: Sequence[str], as_of: str, plant_scope: EventPlantScope | None = None,
    review_cutoff: EventReviewCutoff | None = None,
) -> VerdictResult:
    """上游先核实键的出处、时间用途和每项比较，空集跳过。只派发一次，原件仍须逐键复算。"""
    directory = access._directory
    if not directory or "call_function" not in access._tools or not directory.data_snapshot:
        return VerdictResult(access.stop or "unavailable", access.requests)
    if directory.reading:
        return VerdictResult("busy", access.requests)
    if not _sequence(keys) or not _sequence(outputs):
        return VerdictResult("contract", access.requests)
    if len(keys) > 50:
        return VerdictResult("limit", access.requests)

    ids = []
    directory.reading = True
    try:
        try:
            original = _original_rule(access, rule)
            kind = key_type(access, owner)
            requested = list(keys)
            observed = event_instant(as_of)
            if (
                observed is None or not valid_review(review_cutoff, observed) or not valid_plant_scope(plant_scope)
                or not event_instant(original["validFrom"]) <= observed
                or ("validUntil" in original and not observed < event_instant(original["validUntil"]))
                or any(k is None or not same_value(key_value(kind, k), k) for k in requested)
                or len(set(requested)) != len(requested)
            ):
                raise ReadFailure("contract")
            args = _arguments(original, owner.name, {original["appliesAt"]: as_of}, outputs)
            _dependencies(access, rule, owner)
        except (KeyError, AttributeError, ValueError, TypeError, IndexError, RecursionError):
            raise ReadFailure("contract") from None

        gap = None
        pending = set(requested)

        def check(body: dict) -> None:
            nonlocal gap
            try:
                _original_rule(access, rule)
                key_type(access, owner)
                _dependencies(access, rule, owner)
                _header(access, body, original)
                gap = _coverage(access, body, frozenset({owner.name}), observed, plant_scope, review_cutoff)
                if gap:
                    return
                # 这些键已在同一清单内实际读到。缺键是前后范围矛盾，不能降为某个输入未知。
                if body["missingKeys"]:
                    invalidate(access)
                for row in body["items"]:
                    if (
                        row.keys() != {"key", "inputs", "outputs"} or type(row["key"]) not in (str, int)
                        or not _complete(row, original, args)
                    ):
                        invalidate(access)
                    pending.remove(row["key"])
                if pending:
                    invalidate(access)
            except (KeyError, AttributeError, ValueError, TypeError, RecursionError):
                invalidate(access)

        body = await call(
            access, "call_function", ids, check_response=check, function=original["id"],
            keys=requested, arguments=args.copy(), dataSnapshot=directory.data_snapshot,
        )
        if gap:
            return VerdictResult(gap, access.requests, tuple(ids))
        return VerdictResult(None, access.requests, tuple(ids), deepcopy(body), _saved=(ids[0], deepcopy(body)))
    except ReadFailure as error:
        return VerdictResult(error.stop, access.requests, tuple(ids), retryable=error.retryable)
    finally:
        directory.reading = False
