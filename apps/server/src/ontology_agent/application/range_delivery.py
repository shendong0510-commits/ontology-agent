"""从范围首读的原件复核唯一性，保留展示时逐项核权所需的依据。"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, time, timedelta
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import CatalogRef, ObjectResult
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection, _value
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.grounding import bind_lookup
from ontology_agent.agent.grounding.semantic_binding import local_instant
from ontology_agent.domain.entities import EntityRule, RangeBasis, RangeCandidate, RangeMatch
from ontology_agent.domain.event_window import EventTarget
from ontology_agent.domain.temporal import TimeField, TimeSpec

from .grounding import TimePurpose
from .linked_event import LinkedEventRun
from .range_lookup import LocalDay, RangeInput, _approved, _gap


@dataclass(frozen=True, repr=False)
class RangeOriginal:
    """按原页行序保存已签发的引用。原值在页中，底稿不携带任务连接或候选的只读映射。"""

    question: str
    basis: RangeBasis
    rule: EntityRule
    select: tuple[tuple[CatalogRef, str], ...]
    where: tuple[tuple[CatalogRef, str, str | int], ...]
    normalized: tuple[tuple[str, str], ...]
    candidate_refs: tuple[str, ...]
    clock_purpose: str | None

    def semantic_permissions(self) -> set[tuple[str, str]]:
        """除原页与列外，排除其他候选所用的范围声明、分区及时间用途也须有本次读权。"""
        required = {("segment", self.rule.source)}
        required.update(("filter", ref.ref) for ref, _, _ in self.where)
        required.update(("condition", source) for _, _, _, source in self.basis.conditions)
        if self.basis.partition_source:
            required.add(("partition", self.basis.partition_source))
            required.update(("plant", plant) for plant in self.basis.plants)
        if self.basis.zone:
            required.add(("zone", self.basis.zone))
        if self.basis.time:
            required.add(("clock", self.basis.time.fields[0].source))
        if review := self.basis.review_cutoff:
            # 来源与版本共同决定许可，不能凭同名来源的另一个版本解锁旧依据。
            required.add((f"event_review:{review.source}", review.version))
        return required


def _day_filters(query: RangeInput) -> tuple | None:
    """日期列只核等值。时间戳即使没有钟点，也须按目录时区分别核对两个当地零点。"""
    spec = query.spec
    day, zone = spec.day, query.zone
    if not isinstance(day, LocalDay):
        if zone is not None or query.time is not None:
            return None
        return ((day.field, "eq", day.value),)
    if (
        not isinstance(day.value, str) or not isinstance(zone, ZoneInfo)
        or not zone.key or zone.key != query.task.access.time_zone
    ):
        return None
    field = day.field.ref.partition(".")[2]
    if field in (term.role for term in spec.terms):
        return None
    purpose = day.clock_purpose
    if purpose is not None or day.clock is not None or query.time is not None:
        if (
            not isinstance(purpose, TimePurpose) or day.clock is None
            or not isinstance(purpose.purpose, str) or not purpose.purpose.strip()
            or not isinstance(purpose.source, str) or not purpose.source.strip()
            or purpose.scope is not query.task or purpose.revision != query.task.revision
            or purpose.access is not query.task.access or purpose.owner is not spec.owner
            or not isinstance(purpose.fields, tuple) or len(purpose.fields) != 1 or purpose.fields[0] is not day.field
            or not same_record(query.time, TimeSpec(
                (TimeField(spec.owner.ref, field, purpose.source),), day.clock, zone.key,
            ))
        ):
            return None
    try:
        today = date.fromisoformat(day.value)
        start = local_instant(today, time.min, zone)
        end = local_instant(today + timedelta(days=1), time.min, zone)
    except (ValueError, OverflowError):
        return None
    if start is None or end is None or today.isoformat() != day.value:
        return None
    return ((day.field, "gte", start.isoformat()), (day.field, "lt", end.isoformat()))


def _rows_match(
    query: RangeInput, result: ObjectResult, candidates: tuple[RangeCandidate, ...],
    kind: str, columns: dict, checks: list, normalized: dict,
) -> bool:
    """逐页逐行对照原候选。即使末段不匹配，也不能放过条件不符、重键或被替换的行。"""
    if sum(len(page.items) for page in result.pages) != len(candidates):
        return False
    keys, refs = set(), set()
    identifier, day = tuple(columns)[:2]
    pk = query.object_type.primary_key.ref.ref.partition(".")[2]
    issued = iter(candidates)
    for page in result.pages:
        # 调用方已核对每页只有起点本身的一份范围和一份水位。
        if _gap(query.spec, page):
            return False
        for row in page.items:
            candidate = next(issued)
            props = row.get("properties")
            key = key_value(kind, row.get("key"))
            if (
                not isinstance(candidate, RangeCandidate) or not isinstance(candidate.match, RangeMatch)
                or candidate.object_type != query.object_type.name or row.get("objectType") != candidate.object_type
                or not isinstance(candidate.ref, str) or candidate.ref in refs
                or candidate.source != page.request_id or "from" in row
                or key is None or key in keys or not same_record(key, candidate.match.key)
                or not same_record(page.page, candidate.match.page)
                or not isinstance(props, dict) or props.keys() != columns.keys()
                or not isinstance(candidate.match.properties, Mapping) or not isinstance(candidate.attributes, Mapping)
                or not same_record(props, dict(candidate.match.properties))
                or not same_record(props[identifier], candidate.value)
            ):
                return False
            keys.add(key)
            refs.add(candidate.ref)
            # 沿用实际发参的类型比较器。时间戳按瞬间比较，字符串编号不做数值归一。
            values = {name: _value(dtype, props[name]) for name, dtype in columns.items()}
            if (
                None in values.values() or values.get(pk, key) != key
                or any(not compare(values[name], expected) for name, compare, expected in checks)
            ):
                return False
            attributes = normalized | {day: props[day]} if query.zone else normalized
            if not same_record(attributes, dict(candidate.attributes)):
                return False
    return True


def capture_range(
    run: LinkedEventRun, query: RangeInput, result: ObjectResult, target: EventTarget,
) -> RangeOriginal | None:
    """仅使用原交接的整组签发依据。核对原选列与筛选，再在同一组候选上重做唯一性判断。"""
    session, spec = run._session, query.spec
    frozen = session._matches
    proof = frozen.evidence if frozen else None
    basis = run.range_basis
    if (
        basis is None or proof is None or proof.basis is not basis or proof.by is not None
        or not isinstance(proof.candidates, tuple) or not isinstance(proof.constraints, Mapping)
        or not same_record(proof.word, query.word) or not session.owns(query.target)
        or spec.owner is not query.target.candidates[0].ref or spec.owner is not query.object_type.detail.ref
        or spec.as_of != target.as_of or not _approved(spec) or session.range_gaps
        or not same_record(spec.review_cutoff, target.review_cutoff)
        or not same_record(spec.plant_scope, target.plant_scope)
        or (spec.plant_scope is not None and not same_record(query.scope_link, target.link_basis))
    ):
        return None
    day_filters = _day_filters(query)
    if day_filters is None:
        return None
    try:
        # 只读核实本次访问签发的定义和比较值，不重发查询，也不再签发临时引用。
        kind = key_type(session.access, query.object_type)
        columns = _projection(session.access, query.object_type, query.select)
        _, checks = _filters(session.access, query.object_type, query.where)
    except ReadFailure:
        return None
    fields = (spec.identifier, *(term.field for term in spec.terms))
    if len(fields) != len(query.select) or any(a is not b.ref for a, b in zip(fields, query.select)):
        return None
    select = tuple(zip(fields, columns.values(), strict=True))
    integers = {ref for ref, dtype in select if dtype == "integer"}
    if kind == "integer":
        integers.add(query.object_type.primary_key.ref)
    where = tuple((item.property.ref, item.op, item.value) for item in query.where)
    expected = day_filters + tuple((c.field, "eq", c.value) for c in spec.conditions)
    if (
        select[0][1] != "string" or select[1][1] != ("timestamp" if query.zone else "date")
        or any(dtype not in ("integer", "string") for _, dtype in select[2:])
        or query.integers != integers or not same_record(where, expected)
    ):
        return None
    normalized = {c.role: str(int(c.value)) if c.field in integers else c.value for c in spec.terms}
    rule = EntityRule(
        target.object_type, "range_segment", spec.source, tuple(normalized), spec.separator, spec.day.role,
    )
    scope = spec.partitions
    expected_basis = RangeBasis(
        query.task.task_id, query.task.revision, spec.as_of, spec.identifier.ref,
        tuple((c.role, c.field.ref, c.value, c.source) for c in spec.terms),
        scope.plants if scope else (), scope.source if scope else None, result.request_ids,
        query.zone.key if query.zone else None, query.time, review_cutoff=spec.review_cutoff,
        plant_scope=spec.plant_scope, scope_link=query.scope_link,
    )
    if (
        not same_record(basis, expected_basis) or not same_record(rule, proof.rule)
        or proof.receipt != result.receipt or not same_record(normalized, dict(proof.constraints))
        or not _rows_match(query, result, proof.candidates, kind, columns, checks, normalized)
    ):
        return None
    bound = bind_lookup(
        frozen, scope=target.scope, question=query.task.question, as_of=target.as_of, clock=query.time,
    )
    if isinstance(bound, str):
        return None
    selected, condition = bound
    hit = selected.candidate.match
    if (
        selected.candidate.ref != target.ref or selected.sources != target.sources
        or not same_record(hit.key, target.key) or not same_record(hit.page, target.lookup_page)
        or not same_record(condition, target.condition)
    ):
        return None
    return RangeOriginal(
        proof.question, basis, rule, select, where, tuple(normalized.items()), tuple(c.ref for c in proof.candidates),
        spec.day.clock_purpose.purpose if query.time else None,
    )
