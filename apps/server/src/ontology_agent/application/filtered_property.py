"""按获准的等值条件核实整组记录。复核依据与直接按键读取分开，不能裁掉未命中行来证明唯一。"""

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ontology_agent.adapters.platform import DefinitionDetail, ObjectResult, QueryPage, RereadResult
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.adapters.platform._read import same_value
from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.grounding.entity_linking import link_entity
from ontology_agent.domain.entities import (
    EntityLookup, EntityRule, LookupEvidence, MeasuredValue, RangeBasis, RangeCandidate, RangeMatch,
)
from ontology_agent.domain.event_window import EventReviewCutoff, event_instant
from ontology_agent.domain.reading import Scope
from ontology_agent.domain.selection import DefinitionRef

from .grounding import InitialTask
from .property_evidence import PropertyEvidence, PropertySource, UnitSource, verified_value
from .range_lookup import watermark_gap

if TYPE_CHECKING:
    from .filtered_goal import FilteredGoal


@dataclass(frozen=True, kw_only=True, repr=False)
class FilterScope:
    """受信端仅批准可核范围及预算。未限定厂区时要求完整行权，时刻等值下推须另有精度保证。"""

    task: InitialTask
    as_of: str
    use_observation: bool
    scope_source: str
    scope_version: str
    max_pages: int
    max_rows: int
    plant: str | None = None
    day: str | None = None
    today: bool = False
    day_source: str | None = None
    timestamp_eq: bool = False
    page_size: int | None = None

    def valid(self, task: InitialTask, observed_at: datetime) -> bool:
        """许可只对本次任务和原始观察时点有效。业务日另由钟点绑定核准。"""
        return (
            self.task is task and self.use_observation is True and event_instant(self.as_of) == observed_at
            and type(self.timestamp_eq) is bool and type(self.today) is bool
            and all(type(x) is str and x.strip() for x in (self.scope_source, self.scope_version))
            and (self.plant is None or type(self.plant) is str and bool(self.plant.strip()))
            and all(type(x) is int and x > 0 for x in (self.max_pages, self.max_rows))
            and (self.page_size is None or type(self.page_size) is int and 1 <= self.page_size <= 200)
        )

    def business_date(self, zone: str | None) -> str | None:
        """明示业务日和按观察日换算二选一。两者都需要独立出处和真实目录时区。"""
        if (
            not zone or self.today != (self.day is None)
            or type(self.day_source) is not str or not self.day_source.strip()
        ):
            return None
        try:
            local = ZoneInfo(zone)
            if self.today:
                observed = event_instant(self.as_of)
                return observed.astimezone(local).date().isoformat() if observed else None
            if type(self.day) is str and date.fromisoformat(self.day).isoformat() == self.day:
                return self.day
        except (OverflowError, ValueError, ZoneInfoNotFoundError):
            return None
        return None


@dataclass(frozen=True, repr=False)
class ConditionSource:
    """用户原词和按定义解释的值分开保留。推给平台的条件也必须选择回来并逐行核实。"""

    label: str
    original: str
    column: DefinitionRef
    value: str | int
    unit: str | None
    unit_source: UnitSource | None
    pushed: bool

    @property
    def name(self) -> str:
        return self.column.ref.partition(".")[2]


@dataclass(frozen=True, repr=False)
class FilteredBasis:
    """按条件读取的整组依据。只存逐页摘要，不保留其他记录的标识、标题或原值。"""

    application: str
    ontology: str
    scope_source: str
    scope_version: str
    plant: str | None
    day: str | None
    day_source: str | None
    zone: str | None
    conditions: tuple[ConditionSource, ...]
    select: tuple[str, ...]
    page_size: int | None
    definitions: tuple[tuple[str, DefinitionRef, str], ...]
    pages: tuple[str, ...]

    @property
    def definition_ids(self) -> tuple[str, ...]:
        """当前查看委托按这些请求号独立获取获准定义。"""
        return tuple(dict.fromkeys(request for request, _, _ in self.definitions))


def _digest(value: object) -> str:
    """同一 JSON 值忽略对象成员顺序，保留列表顺序、标量类型和原始数值字形。"""
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _basis(goal: FilteredGoal, result: ObjectResult, details: tuple[DefinitionDetail, ...]) -> FilteredBasis:
    """保留实际筛选、选列与全部依赖。没有业务日条件时不向用户暗示进行了日期过滤。"""
    grant = goal.scope
    zone = grant.task.access.time_zone
    timed = any(term.word.role == "time" for term in goal.conditions)
    conditions = []
    for term in goal.conditions:
        column = DefinitionRef(*term.attribute.ref)
        unit_field = DefinitionRef(*term.unit_property.ref) if term.unit_property else None
        conditions.append(ConditionSource(
            term.label.text, term.word.mention.text, column, term.value, term.unit,
            UnitSource(column, unit_field) if term.unit else None,
            any(c.property is term.attribute for c in goal.where),
        ))
    return FilteredBasis(
        grant.task.access._application, grant.task.access._ontology, grant.scope_source, grant.scope_version,
        grant.plant, grant.business_date(zone) if timed else None, grant.day_source if timed else None, zone,
        tuple(conditions), tuple(item.ref.ref.partition(".")[2] for item in goal.columns), grant.page_size,
        tuple((item.request_id, DefinitionRef(*item.ref), _digest((item.definition, item.requires))) for item in details),
        tuple(_digest((p.items, p.row_scope, p.freshness, p.issues, p.withheld, p.missing_keys)) for p in result.pages),
    )


def _comparable(kind: str, value: str | int) -> str:
    """时间按同一瞬间核对，保留秒及小数。不得仅比较小时、分钟或截断原记录。"""
    if kind == "timestamp":
        return _value(kind, value).astimezone(UTC).isoformat()
    return str(int(value)) if kind == "integer" else str(value)


def _locate(goal: FilteredGoal, result: ObjectResult, proof: FilteredBasis, review: EventReviewCutoff | None):
    """直接用 G11 核全组候选。只有其他条件已排除的记录，才允许仍有一列无法判断。"""
    task, owner = goal.scope.task, goal.owner
    first = result.pages[0]
    scope = Scope(task.authorization, str(first.release), first.data_snapshot)
    expected, kinds = {}, {}
    for term, condition in zip(goal.conditions, proof.conditions, strict=True):
        name = condition.name
        kinds[name] = term.attribute.definition["baseType"]
        if condition.unit:
            expected[name] = MeasuredValue(
                Decimal(condition.value), condition.unit, condition.original,
                term.unit_property.ref.ref if term.unit_property else None, term.attribute.definition.get("unit"),
            )
        else:
            expected[name] = _comparable(kinds[name], condition.value)
    rule = EntityRule(owner.name, "attributes", proof.scope_source, tuple(expected))
    basis = RangeBasis(
        task.task_id, task.revision, goal.scope.as_of, None,
        tuple((c.name, c.column.ref, c.value, c.original) for c in proof.conditions),
        (proof.plant,) if proof.plant else (), proof.scope_source, result.request_ids,
        zone=proof.zone, local_source=proof.scope_source, review_cutoff=review,
    )
    rows = []
    for page in result.pages:
        for row in page.items:
            props = row["properties"]
            key = key_value(owner.primary_key.definition["baseType"], row["key"])
            values = {name: _comparable(kind, props[name]) for name, kind in kinds.items() if props[name] is not None}
            rows.append(RangeCandidate(
                str(key), owner.name, page.request_id, values,
                match=RangeMatch(key, page.page, props), basis=basis,
            ))
    group = tuple(rows)
    evidence = LookupEvidence(task.question, None, None, scope, result.receipt, rule, expected, group, basis)
    lookup = EntityLookup(rule, scope, result.receipt, "range", "complete", group, "", expected, evidence)
    return link_entity(lookup, scope=scope, question=task.question, as_of=goal.scope.as_of)


def verify_filtered_property(
    goal: FilteredGoal, result: ObjectResult, *, observed_at: datetime, release: int, snapshot: str | None,
    review_cutoff: EventReviewCutoff | None, details: tuple[DefinitionDetail, ...],
) -> PropertyEvidence:
    """只核验 PA06 当次返回的完整页组。授权范围必须相等，更宽行权不能扩大所问范围。"""
    if result.stop:
        return PropertyEvidence(result.stop)
    pages = result.pages
    if not pages or not result.receipt or not snapshot or len(pages) != len(result.request_ids):
        return PropertyEvidence("incomplete")
    owner, grant = goal.owner, goal.scope
    # 关联所求不在起点行上。这里要证明的仅是起点的实际主键。
    column = owner.primary_key if goal.link else goal.attribute
    grain = owner.detail.definition["grain"]
    selected = {item.ref.ref.partition(".")[2] for item in goal.columns}
    sources = []
    for number, page in enumerate(pages, 1):
        # 适配器已逐项核准请求回显、游标、唯一键、列类型与返回值满足筛选。
        if (
            type(page) is not QueryPage or page.receipt != result.receipt or page.page != number
            or page.request_id != result.request_ids[number - 1] or page.release != release
            or page.data_snapshot != snapshot or page.data_version != pages[0].data_version
            or page.missing_keys or page.unlinked or len(page.row_scope) != 1 or len(page.freshness) != 1
        ):
            return PropertyEvidence("incomplete")
        scope, water = page.row_scope[0], page.freshness[0]
        plants = tuple(scope.get("plants", ()))
        if (
            scope["objectType"] != owner.name or water["objectType"] != owner.name
            or (scope["rows"], plants) != (("plants", (grant.plant,)) if grant.plant else ("all", ()))
        ):
            return PropertyEvidence("scope_mismatch")
        if page.withheld or page.issues or any(
            item["objectType"] != owner.name or item.get("grain", grain) != grain or item["properties"].keys() != selected
            for item in page.items
        ):
            return PropertyEvidence("data_issue")
        if gap := watermark_gap(water, observed_at, review_cutoff):
            return PropertyEvidence(gap)
        sources.append(PropertySource(
            page.request_id, page.receipt, number, release, snapshot, page.data_version, owner.name, None,
            column.ref.ref.partition(".")[2], grain, scope["rows"], plants, observed_at, review_cutoff,
            water.get("coveredThrough"), water.get("stale"), water.get("behind"), False,
        ))

    basis = _basis(goal, result, details)
    linked = _locate(goal, result, basis, review_cutoff)
    if linked.reason != "bound":
        uncertain = "uncertain_measure" if any(term.unit for term in basis.conditions) else "uncertain_match"
        reason = {"ambiguous": "multiple_matches", "no_match": "no_matches"}.get(linked.reason, uncertain)
        return PropertyEvidence(reason, sources=tuple(sources), filtered=basis)
    hit = linked.candidate.match
    index = hit.page - 1
    sources[index] = replace(sources[index], key=hit.key, matched=True)
    if goal.link:
        return PropertyEvidence("located", sources=tuple(sources), filtered=basis)
    return replace(verified_value(goal, hit.properties, tuple(sources)), filtered=basis)


@dataclass(frozen=True, repr=False)
class LinkedReview:
    """只为本次传入的底稿核准两组回执。旧回调即使深拷贝整份底稿，也不能代替两次重读。"""

    proof: PropertyEvidence
    lookup: RereadResult
    linked: RereadResult


def _group(
    application: str, expected: dict, sources: tuple[PropertySource, ...], signatures: tuple[str, ...],
    pages: Mapping[str, dict], *, linked: bool,
) -> ObjectResult:
    """按原请求和每页签名还原一组查询。命中以外的页同样影响唯一性，不能省略。"""
    cursors, originals = set(), []
    for page, signature in zip(sources, signatures, strict=True):
        raw = pages[page.request_id]
        # 与 PA06、PA07 的解包一致。按条件查找时，未附缺键说明等价于空列表。
        missing = raw.get("missingKeys", [])
        if (
            not same_value(raw["request"], expected) or raw["application"] != application
            or raw["receipt"] != page.receipt or not same_value(raw["release"], page.release)
            or not same_value(raw["page"], page.page)
            or raw["dataVersion"] != page.data_version or raw["dataSnapshot"] != page.data_snapshot
            or ("unlinked" in raw and (not linked or raw["unlinked"] != []))
            or _digest((
                raw["items"], raw["rowScope"], raw["freshness"], raw["issues"], raw["withheld"],
                missing,
            )) != signature
        ):
            raise ValueError("页组与原查询不符")
        cursor = raw.get("next")
        if page.page == len(sources):
            if cursor is not None:
                raise ValueError("尚有后续页")
        elif type(cursor) is not str or not cursor.strip() or cursor in cursors:
            raise ValueError("缺页或游标未推进")
        else:
            expected["cursor"] = cursor
            cursors.add(cursor)
        originals.append(QueryPage(
            page.request_id, page.receipt, page.page, page.release, page.data_snapshot, page.data_version,
            tuple(raw["rowScope"]), tuple(raw["withheld"]), tuple(raw["issues"]), tuple(raw["freshness"]),
            tuple(raw["items"]), tuple(missing),
        ))
    if not originals:
        raise ValueError("缺少查询页")
    return ObjectResult(
        None, len(originals), tuple(p.request_id for p in originals), receipt=originals[0].receipt, pages=tuple(originals),
    )


def review_filtered(
    proof: PropertyEvidence, *, definitions: Mapping[str, dict], pages: Mapping[str, dict],
    reread: Callable[[ObjectResult, bool], RereadResult] | None = None,
) -> PropertyEvidence | LinkedReview | None:
    """受信委托按原请求号取定义与完整查询回包。关联属性还须在本次授权下分别复核两组原件。"""
    basis = proof.filtered
    if not basis or not proof.sources:
        return None
    try:
        # 绑定声明、依赖和版本。仅重新查到相同属性值，不能证明筛选含义和单位仍然成立。
        release = proof.sources[0].release
        for request, ref, signature in basis.definitions:
            body = definitions[request]
            header = {"kind": ref.kind, "id": ref.ref}
            if (
                body["application"] != basis.application or not same_value(body["release"], release) or body["missing"] != []
                or body["request"]["ontology"] != basis.ontology or not same_value(body["request"]["release"], release)
                or header not in body["request"]["refs"]
            ):
                return None
            record, = (
                row for row in body["items"] if row["definition"]["kind"] == ref.kind
                and row["definition"]["id"] == ref.ref
            )
            requires = tuple((r["kind"], r["id"], r["version"]) for r in record["requires"])
            if _digest((record["definition"], requires)) != signature:
                return None

        terms = [{"property": c.name, "op": "eq", "value": c.value} for c in basis.conditions if c.pushed]
        where = terms[0] if len(terms) == 1 else {"op": "and", "conditions": terms}
        expected = {
            "ontology": basis.ontology, "release": release, "select": list(basis.select),
            "objectSet": {"objectType": proof.sources[0].object_type, "where": where},
        }
        if basis.page_size is not None:
            expected["pageSize"] = basis.page_size
        # 先核对原定义、全部条件及每一页的逐值签名。输入完全一致，才可复用已核的唯一定位。
        count = len(basis.pages)
        first = _group(basis.application, expected.copy(), proof.sources[:count], basis.pages, pages, linked=False)
        if not (link := proof.linked):
            return deepcopy(proof) if len(proof.sources) == count else None
        if reread is None:
            return None
        expected.update(
            objectSet=dict(expected["objectSet"], keys=[link.start_key], searchAround={"link": link.api_name}),
            dataSnapshot=proof.sources[0].data_snapshot, select=list(link.select),
        )
        second = _group(basis.application, expected, proof.sources[count:], link.pages, pages, linked=True)
        # PA09 对每组分别核当前读权与原件。前组失败不再调取后一组，不能只凭终点原值放行。
        checks = []
        for group, linked in ((first, False), (second, True)):
            checked = reread(deepcopy(group), linked)
            if (
                type(checked) is not RereadResult or checked.stop is not None
                or checked.requests != 1 + len(group.pages) or checked.request_ids != group.request_ids
                or checked.row_scope != group.pages[-1].row_scope
            ):
                return None
            checks.append(checked)
        return LinkedReview(proof, *checks)
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
