"""复用范围简称与整组回执，为图中的单键判断提供实际命中键。可选背景只随原关联行读取。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ontology_agent.adapters.platform import CatalogRef, Condition, DefinitionDetail, LinkStep, ObjectResult, ObjectType
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform.query import _filters, _link, _projection
from ontology_agent.agent.grounding import link_ends, usable
from ontology_agent.agent.grounding.entity_linking import link_entity
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .goal_intake import _primary
from .published_event import EventIntent
from .range_lookup import RangeInput, RangeSpec, freeze_range, watermark_gap
from .scoped_event import covers_plant
from .scoped_identifier import identifier_range
from .verdict_goal import BoundVerdict


type Background = Callable[[DeliveryAccess, DefinitionRef, str, Literal["read", "display"]], bool]


@dataclass(frozen=True, repr=False)
class BackgroundValue:
    """关联记录上的附带原值。只能另行说明，不能参与判断。"""

    ref: DefinitionRef
    role: str
    name: str
    value: str


@dataclass(frozen=True, repr=False)
class VerdictChain:
    """保留两次独立查询的原件与范围，不保存任务连接或上一轮的显示权。"""

    start: str
    word: str
    key: str | int
    day: str
    plant: str
    lookup: ObjectResult
    relation: str | None
    linked: ObjectResult | None
    background: tuple[BackgroundValue, ...]

    def groups(self) -> tuple[ObjectResult, ...]:
        return (self.lookup, self.linked) if self.linked else (self.lookup,)


def approved(
    allow: Background | None, access: DeliveryAccess, column: DefinitionRef, role: str,
    purpose: Literal["read", "display"],
) -> bool:
    """授权不明时仅省略可选列。整页是否有效仍须按原回执核准。"""
    try:
        return allow is not None and allow(access, column, role, purpose) is True
    except Exception:
        return False


def requirements(
    session: FirstLookup, goal: BoundVerdict, intent: EventIntent, required: set[CatalogRef],
    properties: dict[str, CatalogRef], access: DeliveryAccess, allow: Background | None,
) -> tuple[RangeSpec, CatalogRef, tuple[CatalogRef, ...]] | str:
    """先核原范围。附带列与必要详情共用同一批次，不能挤占判断所需的定义或增加一次请求。"""
    rows = goal.words.rows
    spec = identifier_range(session, rows, goal.start, goal.reference, intent)
    if isinstance(spec, str):
        return spec
    key = _primary(rows[goal.start], properties)
    if not rows[goal.start].get("name"):
        return "workspace_definitions"
    if not key:
        return "missing_key"
    required.update((goal.start, key, spec.identifier, *(term.field for term in spec.terms)))
    extras = []
    if goal.relation:
        required.add(goal.relation)
        for role, kind in (("status", "string"), ("plannedTime", "timestamp")):
            # 规则输入中的计划列在读完表达式后才能确定是否参与判断。额外同角色列须唯一。
            candidates = [
                r for r in properties.values() if rows[r].get("objectType") == goal.owner.ref
                and rows[r].get("role") == role and usable(rows[r].get("status"), session.allow_trial)
            ]
            outside = set(candidates) - required
            if len(outside) > 1:
                continue
            for ref in candidates:
                if (
                    rows[ref].get("baseType") != kind or not rows[ref].get("name")
                    or len(required | {ref}) > min(session.max_definitions, 50)
                    or not approved(allow, access, DefinitionRef(*ref), role, "read")
                ):
                    continue
                required.add(ref)
                extras.append(ref)
    return spec, key, tuple(extras)


@dataclass(frozen=True, repr=False)
class VerdictRange:
    """已核范围和可能的关联。没有定位键前，这些定义本身不能签发关联查询。"""

    query: RangeInput
    link: LinkStep | None
    inputs: tuple[tuple[str, DefinitionDetail], ...]
    extras: tuple[DefinitionDetail, ...]

    def locate(self, result: ObjectResult) -> tuple[str | int | None, str | None]:
        """即使页内已有一个可能的简称，也要核完非命中行、范围和水位。"""
        if any(page.withheld or page.unlinked or page.missing_keys for page in result.pages):
            return None, "incomplete"
        lookup, gaps = freeze_range(self.query, result)
        if gaps:
            return None, gaps[0][1]
        match = link_entity(lookup, scope=lookup.scope, question=self.query.task.question, as_of=self.query.spec.as_of)
        if match.reason != "bound":
            return None, {"ambiguous": "multiple_matches", "no_match": "no_matches"}.get(match.reason, "uncertain_match")
        return match.candidate.match.key, None

    def endpoint(self, origin: str | int, result: ObjectResult) -> tuple[str | int | None, str | None]:
        """允许定义为一对多，只有实际单笔且两端仍在原厂范围才可继续。"""
        spec, owner = self.query.spec, self.query.object_type
        target, hit = self.link.target, None
        for page in result.pages:
            if not covers_plant(page, spec.plant_scope, owner.name, target.name):
                return None, "scope_mismatch"
            if page.withheld or page.issues:
                return None, "data_issue"
            if any(watermark_gap(w, event_instant(spec.as_of), spec.review_cutoff) for w in page.freshness):
                return None, "verdict_watermark"
            if page.missing_keys or page.unlinked:
                return None, "unresolved" if page.missing_keys or page.unlinked[0]["reason"] == "unresolved" else "unlinked"
            for row in page.items:
                if key_value(owner.primary_key.definition["baseType"], row["from"]) != origin:
                    return None, "origin_changed"
                if hit is not None:
                    return None, "multiple_targets"
                hit = key_value(target.primary_key.definition["baseType"], row["key"])
        return (hit, None) if hit is not None else (None, "origin_changed")

    def chain(self, lookup: ObjectResult, key: str | int, linked: ObjectResult | None) -> VerdictChain:
        """仅摘取已核实命中行上的非空附带值，端名只展示发布的业务名称。"""
        spec, fields, relation = self.query.spec, [], None
        if linked:
            row, = (item for page in linked.pages for item in page.items)
            side = "from" if self.link.direction == "forward" else "to"
            doc = self.link.link.definition
            relation = doc["ends"][side].get("name") or doc.get("name") or "关联记录"
            for column in self.extras:
                value = row["properties"].get(column.ref.ref.partition(".")[2])
                if isinstance(value, str) and value.strip():
                    fields.append(BackgroundValue(
                        DefinitionRef(*column.ref), column.definition["role"], column.definition["name"], value,
                    ))
        return VerdictChain(
            self.query.object_type.detail.definition["name"], self.query.word.text, key, spec.day.value,
            spec.plant_scope.plant, lookup, relation, linked, tuple(fields),
        )


def prepare_verdict_range(
    session: FirstLookup, goal: BoundVerdict, prepared: tuple[RangeSpec, CatalogRef, tuple[CatalogRef, ...]],
    owner: ObjectType, dependencies: dict[str, DefinitionDetail],
) -> VerdictRange | str:
    """核实两端和所选输出实际依赖。此时仍未读行，不能提前构造实例键。"""
    spec, key, optional = prepared
    access, details = session.access, session.details
    start = ObjectType(details[goal.start], details[key])
    kind = key_type(access, start)
    select = (details[spec.identifier], *(details[t.field] for t in spec.terms))
    where = tuple(Condition(details[t.field], "eq", t.value) for t in spec.terms)
    _projection(access, start, select)
    _filters(access, start, where)
    query = RangeInput(goal.start, start, goal.reference, spec, select, where,
                       frozenset({key}) if kind == "integer" else frozenset(), None, None)
    if not goal.relation:
        return VerdictRange(query, None, (), ())
    link = details[goal.relation]
    ends = link_ends(link.definition, start.name, owner.name, None)
    if not ends or len(ends) != 1 or start.name == owner.name:
        return "invalid_link"
    step = LinkStep(owner, link, *ends[0], session.allow_trial)
    if _link(access, start, step) not in ("one-to-many", "one-to-one"):
        return "invalid_link"
    used = {d.ref for d in dependencies.values()}
    extras = []
    for role in ("status", "plannedTime"):
        if role == "plannedTime" and not any(d.definition["role"] == role for d in dependencies.values()):
            continue
        candidates = [
            ref for ref, row in goal.words.rows.items() if ref.kind == "property" and row.get("objectType") == owner.name
            and row.get("role") == role and ref not in used and usable(row.get("status"), session.allow_trial)
        ]
        if len(candidates) == 1 and candidates[0] in optional:
            extras.append(details[candidates[0]])
    _projection(access, owner, (*dependencies.values(), *extras))
    return VerdictRange(query, step, tuple(dependencies.items()), tuple(extras))
