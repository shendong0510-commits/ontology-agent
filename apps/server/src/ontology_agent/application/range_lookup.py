"""按简称或属性核准一次完整范围查询。按受权范围和观察时点检查每一页，再冻结候选。"""

from dataclasses import KW_ONLY, dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from secrets import token_urlsafe
from types import MappingProxyType
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import (
    CatalogRef, Condition, DefinitionDetail, ObjectResult, ObjectType, QueryPage,
)
from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.agent.grounding.semantic_binding import bind_time, local_instant, parse_instant
from ontology_agent.domain.entities import (
    EntityLookup, EntityRule, LookupEvidence, MeasuredValue, RangeBasis, RangeCandidate, RangeMatch,
)
from ontology_agent.domain.event_window import (
    EventPlantScope, EventReviewCutoff, event_instant, valid_plant_scope, valid_review,
)
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.link_basis import LinkBasis
from ontology_agent.domain.reading import Scope
from ontology_agent.domain.temporal import ClockProposal, TimeField, TimeSpec

from .grounding import DefinitionSession, InitialTask, LocatedDefinitions, TimePurpose
from .property_units import matches_unit
from .scoped_event import covers_plant, scoped_link


@dataclass(frozen=True, repr=False)
class RangeCondition:
    """本轮核准的等值条件。日期的来源须能说明该属性为什么代表所问业务日。"""

    role: str
    field: CatalogRef
    value: str | int
    source: str


@dataclass(frozen=True, repr=False)
class LocalDay(RangeCondition):
    """明确声明时间戳按目录时区的自然日划分。原话还限定同列钟点时须另有用途依据。"""

    value: str
    clock_purpose: TimePurpose | None = None
    clock: ClockProposal | None = None


@dataclass(frozen=True, repr=False)
class Measure(RangeCondition):
    """量值须与所问单位一起核对。单位列和已核准的固定单位只能给出一种。"""

    unit: str
    unit_source: str
    unit_field: CatalogRef | None = None
    fixed_unit: str | None = None


@dataclass(frozen=True, repr=False)
class PartitionScope:
    """独立核实的必要分区。按原件绑定全部平台筛选，不能从结果行推算。"""

    task: InitialTask
    conditions: tuple[RangeCondition, ...]
    plants: tuple[str, ...]
    source: str


@dataclass(frozen=True, repr=False)
class AttributeSpec:
    """受信运行端核准本轮完整条件。source 保证筛选不漏可能成员，local_source 授权按指定值和钟点比对。"""

    task: InitialTask
    owner: CatalogRef
    filters: tuple[RangeCondition, ...]
    source: str
    as_of: str
    _: KW_ONLY
    local: tuple[RangeCondition, ...] = ()
    local_source: str | None = None
    clock_purpose: TimePurpose | None = None
    clock: ClockProposal | None = None
    clock_day: str | None = None
    partitions: PartitionScope | None = None

    @property
    def terms(self) -> tuple[RangeCondition, ...]:
        """平台先限定完整范围，读后逐行核对全部条件。"""
        return self.filters + self.local


@dataclass(frozen=True, repr=False)
class RangeSpec:
    """仅由受信运行端提供。source 须证明末段规则和这些筛选足以界定全部成员。"""

    task: InitialTask
    owner: CatalogRef
    identifier: CatalogRef
    separator: str
    source: str
    day: RangeCondition
    conditions: tuple[RangeCondition, ...]
    as_of: str
    partitions: PartitionScope | None = None
    review_cutoff: EventReviewCutoff | None = None
    plant_scope: EventPlantScope | None = None

    @property
    def terms(self) -> tuple[RangeCondition, ...]:
        """分区核准、实际查询和定位凭据共用这一顺序。"""
        return (self.day, *self.conditions)


@dataclass(frozen=True, repr=False)
class RangeInput:
    """与实际发送一致的类型、选列和条件。读取期间不再从可变的详情重新解释类型。"""

    # 范围首读由定位会话持有签发件。局部判断沿独立核准的原始类型引用取证，不借事件会话的权限。
    target: LocatedDefinitions | CatalogRef
    object_type: ObjectType
    word: Mention | None
    spec: RangeSpec | AttributeSpec
    select: tuple[DefinitionDetail, ...]
    where: tuple[Condition, ...]
    integers: frozenset[CatalogRef]
    zone: ZoneInfo | None
    time: TimeSpec | None
    scope_link: LinkBasis | None = None

    @property
    def task(self) -> InitialTask:
        return self.spec.task

    @property
    def review_cutoff(self) -> EventReviewCutoff | None:
        """按属性定位不参与事件回看。"""
        return self.spec.review_cutoff if isinstance(self.spec, RangeSpec) else None

    @property
    def plant_scope(self) -> EventPlantScope | None:
        """属性和明细读法不取得单厂事件的权限。"""
        return self.spec.plant_scope if isinstance(self.spec, RangeSpec) else None


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _approved(spec: RangeSpec) -> bool:
    """关联事件交付仅复核编号范围，沿用首读时的全部条件与选列检查。"""
    return isinstance(spec, RangeSpec) and _approved_columns(spec) is not None


def range_conditions(session: DefinitionSession, spec: RangeSpec) -> tuple | None:
    """在当前完整目录上核对范围原件，只返回可跨访问比较的值。详情和实际命中仍由首读核实。"""
    if (
        type(spec) is not RangeSpec or spec.task is not session.view or session.check()
        or session.directory is None or session.directory.stop or not _text(spec.separator)
        or not isinstance(spec.owner, CatalogRef) or spec.owner.kind != "objectType"
    ):
        return None
    columns = _approved_columns(spec)
    if columns is None or _value("date", spec.day.value) is None:
        return None
    # CatalogRef 按值相等，不能用集合成员测试代替本次原件核对。分区中的条件身份由上一步检查。
    rows = {id(ref): row for ref, row in zip(session.directory.refs, session.directory.items, strict=True)}
    if id(spec.owner) not in rows or any(id(ref) not in rows for ref in columns):
        return None
    if any(
        ref.ref.partition(".")[0] != spec.owner.ref or rows[id(ref)].get("objectType") != spec.owner.ref
        for ref in columns
    ):
        return None

    day = spec.day
    local = isinstance(day, LocalDay)
    kinds = tuple(rows[id(ref)].get("baseType") for ref in columns)
    if (
        kinds[:2] != ("string", "timestamp" if local else "date")
        or any(rows[id(c.field)].get("filterable") is not True for c in spec.terms)
        or any(kind not in ("string", "integer") or _value(kind, c.value) is None
               for kind, c in zip(kinds[2:], spec.conditions, strict=True))
    ):
        return None
    clock = None
    if local and (day.clock_purpose is not None or day.clock is not None):
        use, proposal = day.clock_purpose, day.clock
        if (
            type(use) is not TimePurpose or use.scope is not session.view or use.access is not session.access
            or use.revision != session.view.revision or use.owner is not spec.owner
            or type(use.fields) is not tuple or len(use.fields) != 1 or use.fields[0] is not day.field
            or not _text(use.purpose) or not _text(use.source)
            or type(proposal) is not ClockProposal or type(proposal.start) is not int
            or not _text(proposal.text) or proposal.attribute != day.field.ref.partition(".")[2]
        ):
            return None
        zone = session.directory_zone(spec.task.zone)
        if zone is None:
            return None
        field = TimeField(spec.owner.ref, proposal.attribute, use.source)
        result = bind_time(spec.task.question, spec.owner.ref, spec.as_of, TimeSpec((field,), proposal, zone.key))
        if result.condition is None or result.condition.value.date().isoformat() != day.value:
            return None
        # 用途只允许日列本身。字段和版本已包含在下方的条件里。
        clock = use.revision, use.purpose, use.source, proposal.start, proposal.text, proposal.attribute

    terms = tuple((c.role, tuple(c.field), c.value, c.source) for c in spec.terms)
    scope = spec.partitions
    partition = (tuple(scope.plants), scope.source) if scope else None
    return tuple(spec.owner), tuple(spec.identifier), spec.separator, spec.source, kinds, terms, partition, clock


def _approved_columns(spec: RangeSpec | AttributeSpec) -> tuple[CatalogRef, ...] | None:
    """比对许可须先于结果存在。必要分区按真实平台筛选原件核准，不能漏掉一项后继续。"""
    if not _text(spec.source) or parse_instant(spec.as_of) is None:
        return None
    if isinstance(spec, AttributeSpec):
        filters = spec.filters
        if not isinstance(filters, tuple) or not filters or not isinstance(spec.local, tuple):
            return None
        if any(type(c) is not RangeCondition for c in filters) or any(
            type(c) not in (RangeCondition, Measure) for c in spec.local
        ):
            return None
        if spec.clock_purpose is not None:
            if not isinstance(spec.clock_purpose, TimePurpose) or not isinstance(spec.clock_purpose.fields, tuple):
                return None
        elif spec.clock is not None or spec.clock_day is not None:
            return None
        if (spec.local or spec.clock_purpose) and not _text(spec.local_source):
            return None
    else:
        if type(spec.day) not in (RangeCondition, LocalDay) or not valid_review(
            spec.review_cutoff, event_instant(spec.as_of),
        ):
            return None
        if not isinstance(spec.conditions, tuple) or any(type(c) is not RangeCondition for c in spec.conditions):
            return None
        filters = spec.terms
    terms = spec.terms
    if any(
        not _text(c.role) or not _text(c.source)
        or not (_text(c.value) or type(c.value) is int)
        for c in terms
    ):
        return None
    if len({c.role for c in terms}) != len(terms):
        return None
    scope = spec.partitions
    if scope is not None and not (
        isinstance(scope, PartitionScope) and scope.task is spec.task and _text(scope.source)
        and isinstance(scope.conditions, tuple) and len(scope.conditions) == len(filters)
        and all(original is c for original, c in zip(scope.conditions, filters, strict=True))
        and isinstance(scope.plants, tuple) and bool(scope.plants) and all(map(_text, scope.plants))
    ):
        return None
    if isinstance(spec, RangeSpec) and spec.plant_scope is not None:
        # 只认获准角色的等值条件。别的筛选恰好取同一值、或只声明了必要分区，都不够。
        plant = spec.plant_scope
        if (
            not valid_plant_scope(plant) or scope is None or scope.plants != (plant.plant,)
            or not any(c.role == plant.condition_role and c.value == plant.plant for c in spec.conditions)
        ):
            return None
    # 单位列和量值同选。钟点也必须可读，但不用它预先筛去时间未知的行。
    refs = [spec.identifier] if isinstance(spec, RangeSpec) else []
    for term in spec.terms:
        refs.append(term.field)
        if isinstance(term, Measure):
            if not _text(term.unit) or not _text(term.unit_source):
                return None
            if term.unit_field is None:
                if not _text(term.fixed_unit):
                    return None
            elif term.fixed_unit is None:
                refs.append(term.unit_field)
            else:
                return None
    if isinstance(spec, AttributeSpec) and spec.clock_purpose:
        refs.extend(spec.clock_purpose.fields)
    if any(not isinstance(ref, CatalogRef) or ref.kind != "property" for ref in refs):
        return None
    return tuple(refs) if len(set(refs)) == len(refs) else None


async def _checked_clock(
    session: DefinitionSession, target: LocatedDefinitions, spec: RangeSpec | AttributeSpec,
    purpose: TimePurpose | None, proposal: ClockProposal | None, day: str | None,
) -> TimeSpec | str:
    """两种范围共用原话与目录核验。已有钟点按观察本地日解释，不能代替明确的异日条件。"""
    resolved = await session.time(target, purpose, proposal, task_zone=spec.task.zone)
    if resolved.spec is None:
        return resolved.reason
    if isinstance(spec, RangeSpec) and resolved.purpose.fields[0] is not spec.day.field:
        return "invalid_field"
    if resolved.spec.proposal.attribute in {c.role for c in spec.terms}:
        return "invalid_range"
    binding = bind_time(spec.task.question, spec.owner.ref, spec.as_of, resolved.spec)
    if binding.condition is None:
        return binding.reason
    if day is not None and binding.condition.value.date().isoformat() != day:
        return "invalid_clock_day"
    return resolved.spec


async def _day_conditions(
    session: DefinitionSession, target: LocatedDefinitions, spec: RangeSpec,
) -> tuple[tuple[Condition, ...], ZoneInfo | None, TimeSpec | None] | str:
    """日期列按等值查。只有明确声明的自然日才用时间戳区间，另核实同列钟点。"""
    day = spec.day
    field = session.details[day.field]
    if not isinstance(day, LocalDay):
        if field.definition.get("baseType") != "date":
            return "invalid_field"
        return (Condition(field, "eq", day.value),), None, None

    if not _text(day.value) or day.field.ref.partition(".")[2] in {c.role for c in spec.terms}:
        return "invalid_range"
    clock = None
    if day.clock_purpose is not None or day.clock is not None:
        clock = await _checked_clock(session, target, spec, day.clock_purpose, day.clock, day.value)
        if isinstance(clock, str):
            return clock
        zone = ZoneInfo(clock.zone)
    else:
        checked = await session.time_field(spec.owner, (day.field,), day.source, spec.task.zone)
        if isinstance(checked, str):
            return checked
        _, zone = checked

    try:
        today = date.fromisoformat(day.value)
        # 日期加一天，再分别还原两个零点。真实跨度可能短于或长于 24 小时。
        start = local_instant(today, time.min, zone)
        end = local_instant(today + timedelta(days=1), time.min, zone)
    except (ValueError, OverflowError):
        return "invalid_day"
    if today.isoformat() != day.value or start is None or end is None:
        return "invalid_day"
    return (Condition(field, "gte", start.isoformat()), Condition(field, "lt", end.isoformat())), zone, clock


def _attribute_error(
    session: DefinitionSession, spec: AttributeSpec, kinds: dict[CatalogRef, str],
) -> str | None:
    """本地比对不经过平台筛选，仍须按原声明核准值类型和单位，不能绕过固定单位。"""
    catalog = dict(zip(session.directory.refs, session.directory.items, strict=True))
    for term in spec.terms:
        field = term.field
        listed, detail = catalog[field], session.details[field].definition
        if any(listed.get(k) != detail.get(k) for k in ("status", "objectType", "baseType", "filterable")):
            return "stale"
        kind = kinds[field]
        fixed = column = None
        if isinstance(term, Measure):
            if kind not in ("decimal", "integer") or term.unit_field and kinds[term.unit_field] != "string":
                return "invalid_field"
            fixed = term.fixed_unit if term.fixed_unit == term.unit else None
            column = term.unit_field.ref if term.unit_field else None
        elif kind not in ("string", "integer"):
            return "invalid_field"
        # 目录或详情任一处已声明计量单位时，不能降成整数条件或改用同行的另一个单位。
        if not matches_unit(detail, fixed=fixed, column=column, listed=listed):
            return "invalid_field"
        if _value(kind, term.value) is None:
            return "invalid_range"
    return None


async def prepare_range(
    session: DefinitionSession, target: LocatedDefinitions, word: Mention | None, spec: RangeSpec | AttributeSpec,
) -> RangeInput | str:
    """合批核对主键和所有必要列。PA06 在发送前检查详情原件、列归属、可筛选性与值格式。"""
    owner = target.candidates[0].ref
    if spec.task is not session.view or spec.owner is not owner:
        return "stale"
    if isinstance(spec, RangeSpec):
        if word is None or not valid_segment(spec.task.question, word, spec.separator):
            return "invalid_mention"
    elif word is not None:
        return "invalid_mention"
    fields = _approved_columns(spec)
    if fields is None:
        return "invalid_range"
    name = session.details[owner].definition.get("primaryKey", {}).get("property")
    key = next((ref for ref in session.directory.refs if ref.kind == "property" and ref.ref == name), None)
    if key is None:
        return "missing_key"
    if stop := await session.verify((key, *fields)):
        return stop
    select = tuple(session.details[ref] for ref in fields)
    kinds = {ref: session.details[ref].definition.get("baseType") for ref in (key, *fields)}
    obj = ObjectType(session.details[owner], session.details[key])
    if isinstance(spec, RangeSpec):
        if kinds[spec.identifier] != "string" or any(
            kinds[c.field] not in ("string", "integer") for c in spec.conditions
        ):
            return "invalid_field"
        result = await _day_conditions(session, target, spec)
        if isinstance(result, str):
            return result
        where, zone, clock = result
        filters = spec.conditions
    else:
        if stop := _attribute_error(session, spec, kinds):
            return stop
        filters, where, zone, clock = spec.filters, (), None, None
        if spec.clock_purpose:
            clock = await _checked_clock(session, target, spec, spec.clock_purpose, spec.clock, spec.clock_day)
            if isinstance(clock, str):
                return clock
            zone = ZoneInfo(clock.zone)
    where += tuple(Condition(session.details[c.field], "eq", c.value) for c in filters)
    integers = frozenset(ref for ref, kind in kinds.items() if kind == "integer")
    link = None
    if isinstance(spec, RangeSpec) and spec.plant_scope is not None:
        link = scoped_link(session, target)
        if link is None:
            return "invalid_link"
    return RangeInput(target, obj, word, spec, select, where, integers, zone, clock, link)


def watermark_gap(
    water: dict, observed: datetime | None, review: EventReviewCutoff | None, *, require_seconds: bool = True,
) -> str | None:
    """逐类型核对业务水位。普通范围允许分钟精度，事件从交接起沿用更严的时间戳格式。"""
    parse = event_instant if require_seconds or review is not None else parse_instant
    through = parse(water.get("coveredThrough"))
    if (
        through is None or observed is None or "unknownReason" in water or type(water.get("stale")) is not bool
        or type(water.get("behind")) is not bool or not valid_review(review, observed)
    ):
        return "unknown_watermark"
    if water["behind"]:
        return "pending_update"
    if review is None and water["stale"]:
        return "lagging"
    if through < observed:
        return "early_watermark"
    # 即使没有陈旧标志，更晚的水位也可能包含截止之后的改期或新增行。
    if review is not None and through > observed:
        return "late_watermark"
    return None


def _gap(spec: RangeSpec | AttributeSpec, page: QueryPage) -> str | None:
    """直查只有一种对象。PA06 已排除必要列被扣留或漏回的页，数据问题暂不豁免。"""
    if isinstance(spec, RangeSpec) and spec.plant_scope is not None:
        if not covers_plant(page, spec.plant_scope, spec.owner.ref):
            return "partial_scope"
    rows, = page.row_scope
    if rows["rows"] == "plants":
        if not spec.partitions or not set(spec.partitions.plants).issubset(rows["plants"]):
            return "partial_scope"
    elif rows["rows"] != "all":
        return "no_access"
    if page.issues:
        return "data_issue"
    water, = page.freshness
    review = spec.review_cutoff if isinstance(spec, RangeSpec) else None
    return watermark_gap(water, parse_instant(spec.as_of), review, require_seconds=False)


def _expected(term: RangeCondition, integers: frozenset[CatalogRef]) -> str | MeasuredValue:
    """按声明规范整数，文本保留前导零。计量条件保留原单位出处，不经过浮点数。"""
    if isinstance(term, Measure):
        return MeasuredValue(
            Decimal(term.value), term.unit, term.unit_source,
            term.unit_field.ref if term.unit_field else None, term.fixed_unit,
        )
    return str(int(term.value)) if term.field in integers else term.value


def freeze_range(query: RangeInput, result: ObjectResult) -> tuple[EntityLookup, tuple[tuple[str, str], ...]]:
    """仅完整覆盖时签发整组候选。逐页保留覆盖不足的请求标识和原因。"""
    spec = query.spec
    first = result.pages[0]
    scope = Scope(query.task.authorization, str(first.release), first.data_snapshot)
    terms = spec.terms
    conditions = MappingProxyType({c.role: _expected(c, query.integers) for c in terms})
    text = query.word.text if query.word else ""
    if isinstance(spec, RangeSpec):
        identifier = spec.identifier.ref
        rule = EntityRule(
            query.object_type.name, "range_segment", spec.source, tuple(conditions), spec.separator, spec.day.role,
        )
    else:
        identifier = None
        rule = EntityRule(query.object_type.name, "attributes", spec.source, tuple(conditions))
    gaps = tuple((page.request_id, reason) for page in result.pages if (reason := _gap(spec, page)))
    if gaps:
        empty = EntityLookup(rule, scope, result.receipt, "range", "unknown", (), text, conditions)
        return empty, gaps

    partitions = spec.partitions
    basis = RangeBasis(
        query.task.task_id, query.task.revision, spec.as_of, identifier,
        tuple((c.role, c.field.ref, c.value, c.source) for c in terms),
        partitions.plants if partitions else (), partitions.source if partitions else None, result.request_ids,
        query.zone.key if query.zone else None, query.time,
        spec.local_source if isinstance(spec, AttributeSpec) else None,
        review_cutoff=query.review_cutoff, scope_link=query.scope_link,
        plant_scope=replace(query.plant_scope) if query.plant_scope is not None else None,
    )
    rows = []
    for page in result.pages:
        for item in page.items:
            key = int(item["key"]) if query.object_type.primary_key.ref in query.integers else item["key"]
            props = item["properties"]
            hit = RangeMatch(key, page.page, MappingProxyType(dict(props)))
            values = {}
            if query.time:
                attribute = query.time.proposal.attribute
                if props[attribute] is not None:
                    values[attribute] = props[attribute]
            for c in terms:
                name = c.field.ref.partition(".")[2]
                actual = props[name]
                if actual is None:
                    # 空值是尚未核实的条件，不能当作零，也不能删除这条候选。
                    continue
                if isinstance(c, LocalDay):
                    # 时间戳已通过 PA06 的两个边界校验。原值供钟点核对，日期只投影到独立角色。
                    values[name] = actual
                    values[c.role] = parse_instant(actual).astimezone(query.zone).date().isoformat()
                else:
                    values[c.role] = str(int(actual)) if c.field in query.integers else actual
            rows.append(RangeCandidate(
                token_urlsafe(12), rule.object_type, page.request_id,
                MappingProxyType(values), props[identifier.partition(".")[2]] if identifier else None,
                match=hit, basis=basis,
            ))
    candidates = tuple(rows)
    proof = LookupEvidence(
        query.task.question, query.word, None, scope, result.receipt, rule, conditions, candidates, basis,
    )
    lookup = EntityLookup(
        rule, scope, result.receipt, "range", "complete", candidates, text, conditions, proof,
    )
    return lookup, ()
