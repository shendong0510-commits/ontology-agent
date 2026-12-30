"""在不持有原访问的情况下核对事件底稿内的引用、读权和两组读取，只接受登记时支持的事件。"""

from datetime import time, timedelta
from unicodedata import normalize
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import CatalogRef, ObjectResult
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.delivery.answer_generation import _local_ref as local_id
from ontology_agent.agent.evidence import assess_event
from ontology_agent.agent.grounding import bind_lookup
from ontology_agent.agent.grounding.semantic_binding import local_instant
from ontology_agent.agent.tools.selection import _event_bound
from ontology_agent.domain.entities import EntityLookup, LookupEvidence, RangeCandidate, RangeMatch
from ontology_agent.domain.event_window import EventTarget
from ontology_agent.domain.reading import ReadOption, View

from .event_delivery import (
    DeliveryOwner, EventOriginal, Permissions, _linked_pages_match, _requirements, _valid_pages,
)
from .range_delivery import RangeOriginal


def _field(ref: CatalogRef, owner: str) -> str:
    name, _, field = ref.ref.partition(".")
    if ref.kind != "property" or name != owner or not field or field.strip() != field or "." in field:
        raise ValueError
    return field


def _check_rows(result: ObjectResult, *, exact: bool = False, linked: bool = False) -> None:
    """专用页中的平台字典只允许登记所需的行、列及水位，禁止附带任意对象。"""
    allowed = {"objectType", "key", "title", "properties"}
    if exact:
        allowed.update(("code", "match", "constraints"))
    if linked:
        allowed.add("from")
    for page in result.pages:
        if (
            any(r.keys() - {"objectType", "rows", "plants"} for r in page.row_scope)
            or any(r.keys() != {"objectType", "property", "reason"} or type(r["reason"]) is not str
                   for r in page.withheld)
            or any(w.keys() - {"objectType", "coveredThrough", "behind", "stale", "lagSeconds"}
                   or type(w.get("lagSeconds", 0)) is not int for w in page.freshness)
        ):
            raise ValueError
        for row in page.items:
            if (
                row.keys() - allowed or type(row.get("title")) is not str or type(row.get("properties")) is not dict
                or any(type(value) not in (str, int, bool, type(None)) for value in row["properties"].values())
            ):
                raise ValueError


def _check_exact(original: EventOriginal, target: EventTarget) -> None:
    """沿原查找声明复核唯一命中及前提。别名不一定回显，不用标题推测别名。"""
    result = original.lookup
    page = result.pages[target.lookup_page - 1]
    hit, = page.items
    match = hit["match"]
    constraints = hit.get("constraints", {})
    if (
        target.condition is not None or match not in ("name", "code", "alias") or original.by not in (None, match)
        or hit["objectType"] != target.object_type or key_value(original.key_kinds[0], hit["key"]) != target.key
        or type(constraints) is not dict or len(original.constraints) != len(constraints)
        or {c.role for c in original.constraints} != constraints.keys()
        or any(p.unique != (len(result.pages) == 1) or p.searched != page.searched or p.corrections != page.corrections
               or not all(item.strip() for item in (*p.searched, *p.corrections)) for p in result.pages)
        or ("code" in hit and type(hit["code"]) is not str)
    ):
        raise ValueError
    for term, kind in zip(original.constraints, original.prerequisite_kinds, strict=True):
        # 前提键可能按十进制文本发出、按整数回显，必须用同一份声明分别解释两端原值。
        expected = key_value(kind, term.key)
        if (
            not term.role.strip() or not term.source.strip() or expected is None
            or key_value(kind, constraints[term.role]) != expected
        ):
            raise ValueError
    if match != "alias":
        value = hit["title" if match == "name" else "code"]
        if match not in page.corrections or value.strip().lower() != normalize("NFKC", original.word.text).strip().lower():
            raise ValueError


def _range_filters(saved: RangeOriginal, target: EventTarget) -> dict[str, str]:
    """从保留的条件和类型核回筛选。时间戳的当地日界按各自零点确定，不能把一天固定成 24 小时。"""
    basis, rule = saved.basis, saved.rule
    identifier, day, *terms = saved.select
    role, _, value, _ = basis.conditions[0]
    date = _value("date", value)
    columns = {_field(ref, target.object_type): kind for ref, kind in saved.select}
    if (
        rule.object_type != target.object_type or rule.by != "range_segment" or rule.day_field != role
        or not rule.source.strip() or date is None or basis.identifier != identifier[0].ref or identifier[1] != "string"
        or day[1] != ("timestamp" if basis.zone else "date") or len(columns) != len(saved.select)
        or len(terms) + 1 != len(basis.conditions) or any(kind not in ("integer", "string") for _, kind in terms)
        or (basis.partition_source is not None) != bool(basis.plants) or not all(p.strip() for p in basis.plants)
        or (basis.partition_source is not None and not basis.partition_source.strip())
        or (basis.zone is not None and not basis.zone.strip())
        or (basis.time is None) != (saved.clock_purpose is None)
    ):
        raise ValueError
    if basis.zone:
        zone = ZoneInfo(basis.zone)
        start, end = (local_instant(d, time.min, zone) for d in (date, date + timedelta(days=1)))
        field = _field(day[0], target.object_type)
        if start is None or end is None or field in rule.required:
            raise ValueError
        where = [(day[0], "gte", start.isoformat()), (day[0], "lt", end.isoformat())]
        if basis.time:
            clock, = basis.time.fields
            if (
                basis.time.zone != basis.zone or clock.owner != target.object_type or clock.attribute != field
                or not saved.clock_purpose.strip()
            ):
                raise ValueError
    else:
        if basis.time is not None:
            raise ValueError
        where = [(day[0], "eq", value)]
    normalized = {}
    for (ref, kind), (name, full, expected, source) in zip(saved.select[1:], basis.conditions, strict=True):
        if ref.ref != full or name in normalized or not name.strip() or not source.strip():
            raise ValueError
        if name != role:
            if _value(kind, expected) is None:
                raise ValueError
            where.append((ref, "eq", expected))
        normalized[name] = str(int(expected)) if kind == "integer" else expected
    if (
        not same_record(saved.where, tuple(where)) or saved.normalized != tuple(normalized.items())
        or tuple(normalized) != rule.required
    ):
        raise ValueError
    return columns


def _check_range(original: EventOriginal, target: EventTarget, pk: str) -> None:
    """排除页同样决定唯一性。只从原行还原已登记的候选编号，不重新签发定位或读取对象。"""
    saved, result = original.range_lookup, original.lookup
    basis, scope = saved.basis, target.plant_scope
    if (
        original.by is not None or original.constraints or original.prerequisite_kinds or basis.task_id != target.task_id
        or basis.revision != original.claim.observation.request.revision or basis.request_ids != result.request_ids
        or basis.local_source is not None or basis.as_of != target.as_of or basis.review_cutoff != target.review_cutoff
        or basis.plant_scope != scope or basis.scope_link != (target.link_basis if scope else None)
        or scope and (basis.plants != (scope.plant,) or not any(
            name == scope.condition_role and value == scope.plant for name, _, value, _ in basis.conditions[1:]
        ))
        or len(set(saved.candidate_refs)) != len(saved.candidate_refs) or not all(map(local_id, saved.candidate_refs))
    ):
        raise ValueError
    columns = _range_filters(saved, target)
    identifier, day = tuple(columns)[:2]
    conditions = dict(saved.normalized)
    keys, candidates = set(), []
    for page in result.pages:
        rows, = page.row_scope
        if rows["rows"] == "plants" and (not basis.plants or not set(basis.plants) <= set(rows["plants"])):
            raise ValueError
        for row in page.items:
            key = key_value(original.key_kinds[0], row["key"])
            props = row["properties"]
            if (
                key is None or key in keys or row["objectType"] != target.object_type or props.keys() != columns.keys()
                or any(_value(kind, props[name]) is None for name, kind in columns.items())
                or (pk in props and _value(columns[pk], props[pk]) != key)
            ):
                raise ValueError
            keys.add(key)
            for ref, op, expected in saved.where:
                name = _field(ref, target.object_type)
                value, bound = _value(columns[name], props[name]), _value(columns[name], expected)
                if (op == "eq" and value != bound) or (op == "gte" and value < bound) or (op == "lt" and value >= bound):
                    raise ValueError
            candidates.append(RangeCandidate(
                saved.candidate_refs[len(candidates)], target.object_type, page.request_id,
                conditions | {day: props[day]} if basis.zone else conditions, props[identifier],
                match=RangeMatch(key, page.page, props), basis=basis,
            ))
    if len(candidates) != len(saved.candidate_refs):
        raise ValueError
    proof = LookupEvidence(
        saved.question, original.word, None, target.scope, result.receipt, saved.rule, conditions, tuple(candidates), basis,
    )
    lookup = EntityLookup(
        saved.rule, target.scope, result.receipt, "range", "complete", proof.candidates, original.word.text, conditions, proof,
    )
    bound = bind_lookup(lookup, scope=target.scope, question=saved.question, as_of=target.as_of, clock=basis.time)
    if isinstance(bound, str):
        raise ValueError
    selected, condition = bound
    if (
        selected.candidate.ref != target.ref or selected.sources != target.sources
        or selected.candidate.match.page != target.lookup_page or not same_record(selected.candidate.match.key, target.key)
        or not same_record(condition, target.condition)
    ):
        raise ValueError


def check_original(
    original: EventOriginal, owner: DeliveryOwner, authorization: str,
) -> tuple[Permissions, Permissions, Permissions]:
    """独立核回任务、定义、原请求与关联行，最终从原件生成完整的三组核权要求。"""
    claim, lookup, linked = original.claim, original.lookup, original.linked
    observation = claim.observation
    request = observation.request
    target = request.target
    if type(target) is not EventTarget or target.link_basis is None or target.scope.access != authorization:
        raise ValueError
    # 只给纯证据核验器提供已结束的观察和原请求。没有派发器、可用读法或剩余额度。
    view = View(
        "", target.scope, "", (target,), (), 0, observation=observation, attempted=frozenset({request.option_ref}),
        task_id=owner.run_id, event_request=request, required_grain=request.grain,
    )
    link, basis = target.link, target.link_basis
    option = ReadOption(request.option_ref, "query_objects", "", target, signature=request.signature, grain=link.grain)
    if (
        not local_id(target.ref) or not local_id(request.option_ref) or not request.signature.strip()
        or not request.grain.strip() or not target.scope.snapshot.strip() or not _event_bound(view, target)
        or assess_event(view, target, option, pending_revision=None)[0] != claim
        or original.word.start < 0 or not all(t.strip() for t in original.word.terms)
        or lookup.requests < len(lookup.pages) or linked.requests < lookup.requests + len(linked.pages)
        or not set(lookup.request_ids).isdisjoint(linked.request_ids)
    ):
        raise ValueError
    first, second = original.definition_groups()
    origin, key, *extras = first
    start_key, relation, end, end_key, *fields = second
    ranged = original.range_lookup
    if (
        origin.key != ("objectType", target.object_type) or start_key != key or relation.key != ("linkType", link.name)
        or end.key != ("objectType", link.target_type) or not basis.detail_source.strip()
        or (basis.direction, basis.api_name) != (link.direction, link.api_name)
        or (origin, relation, end) != tuple(CatalogRef(d.kind, d.ref, d.version) for d in (basis.start, basis.link, basis.target))
        or tuple(_field(f, end.ref) for f in fields) != (link.start, link.end, link.actual)
        or len({end_key, *fields}) != 4
        or len({r.key for r in original.definitions}) != len(set(original.definitions))
        or any(not all(v.strip() for v in ref) for ref in original.definitions)
    ):
        raise ValueError
    pk = _field(key, origin.ref)
    if ranged:
        if extras != [ref for ref, _ in ranged.select]:
            raise ValueError
    else:
        if len(extras) != len(original.constraints) * 2:
            raise ValueError
        for term, obj, field in zip(original.constraints, extras[::2], extras[1::2], strict=True):
            if term.owner != obj or obj.kind != "objectType":
                raise ValueError
            _field(field, obj.ref)
    required = {(origin.ref, pk)}
    if ranged:
        required.update((origin.ref, _field(ref, origin.ref)) for ref in extras)
    linked_fields = {(origin.ref, pk), (end.ref, _field(end_key, end.ref))}
    linked_fields.update((end.ref, _field(ref, end.ref)) for ref in fields)
    if (
        not _valid_pages(lookup, target, target.lookup_page, target.sources[1], target.lookup_version,
                         frozenset(required), kind="range" if ranged else "exact")
        or lookup.request_ids[target.lookup_page - 1] != target.sources[2]
        or not _linked_pages_match(claim, linked, frozenset(linked_fields), *original.key_kinds,
                                   allow_bridge=target.plant_scope is None)
    ):
        raise ValueError
    _check_rows(lookup, exact=not ranged)
    _check_rows(linked, linked=True)
    if ranged:
        _check_range(original, target, pk)
    else:
        _check_exact(original, target)
    return _requirements(original)
