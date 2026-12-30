"""沿已核实的单值关系读取原值。起点命中只提供键，终点事实必须由新的完整回执证明。"""

from dataclasses import dataclass, replace
from datetime import datetime

from ontology_agent.adapters.platform import ObjectResult, QueryPage
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.domain.event_window import EventReviewCutoff
from ontology_agent.domain.selection import DefinitionRef

from .filtered_goal import FilteredGoal
from .filtered_property import _digest
from .property_evidence import PropertyEvidence, PropertySource, verified_value
from .range_lookup import watermark_gap


@dataclass(frozen=True, repr=False)
class LinkedBasis:
    """两端引用及方向来自核准的定义。保留实际键对、投影和整组签名，不保存其他行。"""

    link: DefinitionRef
    direction: str
    api_name: str
    label: str
    subject: str
    target: str
    start_key: str | int
    target_key: str | int
    select: tuple[str, ...]
    pages: tuple[str, ...]


def origin_key(located: PropertyEvidence) -> str | int:
    """只接受已核完所有条件的唯一键。原话中的值没有资格作为关联起点。"""
    hit, = (s for s in located.sources if s.matched)
    if located.reason != "located" or not located.filtered or hit.key is None:
        raise ValueError("未核实唯一起点")
    return hit.key


def verify_linked_property(
    goal: FilteredGoal, located: PropertyEvidence, result: ObjectResult, *,
    observed_at: datetime, release: int, snapshot: str | None, review_cutoff: EventReviewCutoff | None,
) -> PropertyEvidence:
    """PA07 已核键、端名、列、游标与跨页冲突。本层还要核两端范围、水位及唯一性，不能把空页当作未关联。"""
    if result.stop:
        return PropertyEvidence(result.stop)
    pages, step, origin = result.pages, goal.link, located.sources[0]
    if (
        not step or not pages or len(pages) != len(result.request_ids) or not result.receipt
        or result.receipt == origin.receipt or not snapshot or snapshot != origin.data_snapshot
        or origin.release != release or origin.observed_at != observed_at or origin.review_cutoff != review_cutoff
        or set(result.request_ids).intersection(s.request_id for s in located.sources)
    ):
        return PropertyEvidence("incomplete")
    start_key = origin_key(located)
    target = step.target
    grain = target.detail.definition["grain"]
    select = tuple(c.ref.ref.partition(".")[2] for c in goal.target_columns)
    sources, signatures = [], []
    hit = missing = None
    for number, page in enumerate(pages, 1):
        if (
            type(page) is not QueryPage or page.page != number or page.request_id != result.request_ids[number - 1]
            or page.receipt != result.receipt or page.data_snapshot != snapshot or page.release != release
            or page.data_version != pages[0].data_version or len(page.row_scope) != 2 or len(page.freshness) != 2
        ):
            return PropertyEvidence("incomplete")
        if page.issues or page.withheld:
            return PropertyEvidence("data_issue")
        scopes = {s["objectType"]: (s["rows"], tuple(s.get("plants", ()))) for s in page.row_scope}
        marks = {w["objectType"]: w for w in page.freshness}
        # 筛选始终属于起点。允许看见全部终点时也只能说明这笔所指对象的属性。
        expected = (origin.row_scope, origin.plants)
        if (
            scopes.get(origin.object_type) != expected or scopes.get(target.name) not in (expected, ("all", ()))
            or marks.keys() != scopes.keys()
        ):
            return PropertyEvidence("scope_mismatch")
        for mark in marks.values():
            if gap := watermark_gap(mark, observed_at, review_cutoff):
                return PropertyEvidence(gap)
        for item in (*page.missing_keys, *page.unlinked):
            if key_value(goal.owner.primary_key.definition["baseType"], item["key"]) != start_key:
                return PropertyEvidence("contract")
            # 起点未通过筛选、起点缺少外键、关联为空和无权核实是不同的停因。
            if page.missing_keys:
                missing = "unresolved" if item["reason"] == "unresolved" else "origin_changed"
            else:
                missing = {"missing_key": "missing_link_key", "unresolved": "unresolved"}.get(item["reason"], "unlinked")
        key = None
        for row in page.items:
            if hit is not None:
                return PropertyEvidence("multiple_targets")
            key = key_value(target.primary_key.definition["baseType"], row["key"])
            if (
                row["objectType"] != target.name or key is None or row.get("grain", grain) != grain
                or key_value(goal.owner.primary_key.definition["baseType"], row["from"]) != start_key
                or row["properties"].keys() != set(select)
            ):
                return PropertyEvidence("contract")
            hit = row["properties"]
        water = marks[target.name]
        sources.append(PropertySource(
            page.request_id, page.receipt, number, release, snapshot, page.data_version, target.name, key,
            goal.attribute.ref.ref.partition(".")[2], grain, *scopes[target.name], observed_at, review_cutoff,
            water.get("coveredThrough"), water.get("stale"), water.get("behind"), key is not None,
        ))
        signatures.append(_digest((page.items, page.row_scope, page.freshness, page.issues, page.withheld, page.missing_keys)))
    if missing or hit is None:
        return PropertyEvidence(missing or "origin_changed")
    matched, = (s for s in sources if s.matched)
    definition = step.link.definition
    side = "from" if step.direction == "forward" else "to"
    label = definition["ends"][side].get("name") or definition.get("name") or "所指对象"
    basis = LinkedBasis(
        DefinitionRef(*step.link.ref), step.direction, step.api_name, label, goal.owner.detail.definition["name"],
        target.detail.definition["name"], start_key, matched.key, select, tuple(signatures),
    )
    evidence = verified_value(goal, hit, (*located.sources, *sources))
    return replace(evidence, filtered=located.filtered, linked=basis)
