"""将本轮已核主量对到同范围的上级分笔。保留补列、查空原件，回看只复算，不发新查询。"""

from dataclasses import dataclass, replace

from ontology_agent.adapters.platform import Condition, DefinitionDetail, MeasureItem
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup, _measure
from .derive_facts import Derivations, _stop
from .derive_measure import Measured
from .gap_evidence import GapEvidence, verify_gap
from .gap_plan import comparison_columns
from .gap_reads import linked, positive
from .measure_binding import current_measure
from .measure_lookup import check_pages, key
from .object_sets import Key, ObjectSet
from .published_event import EventIntent
from .scoped_batch import _same_detail
from .scoped_empty import filterable, scoped_empty_reads
from .successor_reads import column


def _declaration(catalog, parents: ObjectSet, baseline: DefinitionRef) -> MeasureItem:
    """选择同一上级的指定基准。若发布来源或同行单位不同，不按查询的列出顺序代选。"""
    choices, sources = [], set()
    for item in catalog.items:
        spec = item.definition["measure"]
        base = spec.get("baseline")
        if (
            not base or spec["subject"] != parents.owner.name or base["quantity"] != baseline.ref
            or not any(DefinitionRef(*r) == baseline for r in item.requires)
        ):
            continue
        choices.append(item)
        sources.add((spec["subjectKey"], base["unit"], item.definition["objectType"],
                     spec["subjectLink"], spec["subjectForeignKey"]))
    if not choices:
        raise QuantityGap("missing_baseline")
    if len(sources) != 1:
        raise QuantityGap("ambiguous")
    return min(choices, key=lambda item: item.ref)


def _columns(definition: MeasureItem, parents: ObjectSet) -> tuple[DefinitionDetail, ...]:
    """只认上级本层签发的展示列或逐列许可。仅用于分区或筛选的原值不能充当展示依据。"""
    columns = comparison_columns(definition, parents.columns)
    permits = parents.permits_used[len(parents.parent.permits_used):]
    allowed = {ref for p in permits if p.owner == DefinitionRef(*parents.owner.detail.ref)
               for ref in (*p.right.display, *p.additional)}
    if any(DefinitionRef(*c.ref) not in allowed for c in columns):
        raise QuantityGap("not_authorized")
    return columns


def _consistent(before: dict, after: dict) -> bool:
    """同一组实键可独立补列，已有的重合原值须相同。"""
    return before.keys() == after.keys() and all(
        same_record(props[name], value)
        for pk, props in after.items() for name, value in before[pk].items() if name in props
    )


def _origin(measured: Measured, parents: ObjectSet, intent: EventIntent) -> tuple[QueryGroup, dict]:
    """关联的 where 只限制起点。上级本身须完整，补列或选行后仍要逐键对回第一次关联。"""
    root = parents.parent
    rule = measured.binding.rule
    edge = rule.parent_owner_link
    if parents.has_unknown or measured.source.original and measured.source.original.has_unknown:
        raise QuantityGap("incomplete")
    if (
        not root or not edge or edge.direction != "forward" or parents.via != edge
        or parents.owner != edge.target or root.owner != rule.subject or measured.source.owner != rule.subject
        or parents.where or set(root.keys) != set(measured.source.keys)
    ):
        raise QuantityGap("wrong_origin")
    if root is not measured.source.original and not _consistent(
        measured.source.records(), {r.key: r.properties for r in root.rows},
    ):
        raise QuantityGap("conflict")
    group = parents.groups[len(root.groups)]
    request = rule.subject, group.select, root.keys, edge
    previous = (*root.groups, measured.source.group, *measured.groups)
    facts = linked(group, request, intent, {}, previous, where=root.conditions or None)
    available = {row.key: row for row in parents.rows}
    for owner, hits in facts.items():
        for pk, props in hits.items():
            row = available.pop(pk, None)
            if row is None or row.origins != (owner,):
                raise QuantityGap("wrong_origin")
            values = row.properties
            if any(not same_record(value, values[name]) for name, value in props.items()):
                raise QuantityGap("conflict")
            hits[pk] = values
    if available:
        raise QuantityGap("wrong_origin")
    return group, facts


def _request(measured: Measured, items, columns) -> tuple:
    """按主量声明取归属外键和资格列，基准及其同行单位来自另一个已签发口径。"""
    binding = measured.binding
    select = tuple({d.ref: d for d in (*binding.parent_select, *columns)}.values())
    return binding.rule.subject, select, tuple(items), binding.rule.parent_owner_link


def _supplement(group, request, intent, previous, original) -> dict:
    """补查只覆盖有差额的主体。新旧命中集合及重合原值必须一致，不以补查覆盖原记录。"""
    facts = linked(group, request, intent, {}, previous)
    if any(not _consistent(original.get(pk, {}), facts.get(pk, {})) for pk in request[2]):
        raise QuantityGap("conflict")
    return facts


def _empty_keys(measured, intent, partition, relation, proofs, previous, items) -> set:
    """历史回查已核实原页，再核对查空的对象、双等值条件、目标水位及原未决键。"""
    if not proofs:
        return set()
    rule = measured.binding.rule
    owner, foreign = rule.parent_owner_link.target, rule.parent_subject_key
    if relation.where or not partition or foreign not in relation.select:
        raise QuantityGap("invalid_source")
    eligible = {key(rule.subject, m["key"]) for p in relation.result.pages
                for m in p.unlinked if m["reason"] == "unresolved"}
    used = {s for g in previous for s in (g.result.receipt, *g.result.request_ids)}
    through = {event_instant(w["coveredThrough"]) for page in relation.result.pages
               for w in page.freshness if w["objectType"] == owner.name}
    empty = set()
    for proof in proofs:
        pk = proof.where[0].value
        where = (Condition(foreign, "eq", pk), Condition(partition, "eq", intent.plant))
        expected = QueryGroup(owner, None, (owner.primary_key, foreign, partition), proof.result, where=where)
        refs = {proof.result.receipt, *proof.result.request_ids}
        if pk not in items or pk not in eligible or pk in empty or used & refs or not same_record(proof, expected):
            raise QuantityGap("invalid_source")
        _original(proof.result, False)
        check_pages(proof, intent, names=True)
        first = relation.result.pages[0]
        for page in proof.result.pages:
            if (
                page.items or (page.release, page.data_snapshot) != (first.release, first.data_snapshot)
                or through != {event_instant(page.freshness[0]["coveredThrough"])}
            ):
                raise QuantityGap("conflict")
        used.update(refs)
        empty.add(pk)
    return empty


def _calculate(items, facts, empty, columns) -> tuple[tuple[Key, GapEvidence], ...]:
    """没有独立空页时保留未决。每笔按原计入决定分组，合计须对回已核主量。"""
    amount, unit = map(column, columns)
    return tuple(
        (pk, verify_gap(item, facts.get(pk, {}), baseline=amount, unit=unit)
         if pk in facts or pk in empty else GapEvidence(gap="unresolved"))
        for pk, item in items.items()
    )


@dataclass(frozen=True, repr=False)
class Breakdown:
    """仅追加实际用到的关联和查空页。上级分区用于查空，不能使用明细分区替代。"""

    groups: tuple[QueryGroup, ...]
    items: tuple[tuple[Key, GapEvidence], ...]
    definition: MeasureItem
    partition: DefinitionDetail | None
    intent: EventIntent

    def review(self, session, issued: MeasureItem, measured: Measured, parents: ObjectSet) -> bool:
        """宿主已重验两侧来源、列权并重读原件。本次基准须为新委托签发的同一声明。"""
        try:
            if not current_measure(session, issued) or not same_record(
                replace(issued, request_id=self.definition.request_id), self.definition,
            ):
                return False
            columns = _columns(issued, parents)
            plant = parents.permits_used[-1].right.plant
            if (
                issued.definition["measure"]["subject"] != parents.owner.name
                or not all(_same_detail(session.details.get(c.ref), c) for c in columns)
                or plant != (DefinitionRef(*self.partition.ref) if self.partition else None)
            ):
                return False
            items = positive(measured.evidence.items)
            relation, facts = _origin(measured, parents, self.intent)
            proofs = self.groups
            previous = (*parents.groups, *measured.groups, measured.source.group)
            if proofs and proofs[0].around:
                relation, *proofs = proofs
                facts = _supplement(relation, _request(measured, items, columns), self.intent, previous, facts)
                previous = (*previous, relation)
            if proofs and not all(
                c and _same_detail(session.details.get(c.ref), c) and filterable(session, session.details[c.ref])
                for c in (self.partition, measured.binding.rule.parent_subject_key)
            ):
                return False
            empty = _empty_keys(measured, self.intent, self.partition, relation, proofs, previous, items)
            return same_record(self.items, _calculate(items, facts, empty, columns))
        except (ReadFailure, AttributeError, KeyError, IndexError, TypeError, ValueError):
            return False


async def breakdown(
    run: Derivations, measured: Measured, parents: ObjectSet, baseline: DefinitionRef,
) -> Breakdown | str:
    """先核实原集合与基准声明。只为正差额主体补齐必要列或独立查空，沿用本轮剩余额度。"""
    try:
        sets, session, rule = run.sets, run.session, measured.binding.rule

        def current() -> bool:
            run.validate(measured.source)
            measured.current(run)
            if stop := sets._source(parents):
                raise QuantityGap(stop)
            if not run.catalog.current(session):
                raise QuantityGap("stale")
            return True

        current()
        relation, facts = _origin(measured, parents, run.intent)
        definition = _declaration(run.catalog, parents, baseline)
        columns = _columns(definition, parents)
        _measure(session, parents.owner, *columns, parents.columns)
        grant = run.rights(parents.owner.detail.ref)
        partition = next((d for d in parents.columns if DefinitionRef(*d.ref) == grant.plant), None)
        items = positive(measured.evidence.items)
        groups, empty = [], set()
        pending = any(pk not in facts for pk in items)
        clean = relation.where is None and rule.parent_subject_key in relation.select
        # 仅为查空而补关联时，至少要同时负担关联组和一份独立空页的读取及回看。
        capacity = min(sets._reads, sets.pages, session.access.remaining, sets.history // 2)
        can_probe = (pending and capacity >= (1 if clean else 2)
                     and filterable(session, partition) and filterable(session, rule.parent_subject_key))
        # 补齐资格与归属，或为未决键取得可查空的无筛选关联。不能改写已签发的 where。
        missing = not items.keys().isdisjoint(facts) and any(
            c not in parents.columns for c in measured.binding.parent_select
        )
        if missing or can_probe and not clean:
            request = _request(measured, items, columns)
            start, select, keys, edge = request
            extra = await sets.query(start, keys=keys, select=select, around=edge)
            current()
            if isinstance(extra, str):
                if missing:
                    return extra
                can_probe = False
            else:
                previous = (*parents.groups, *measured.groups, measured.source.group)
                facts = _supplement(extra, request, run.intent, previous, facts)
                groups.append(extra)
                relation = extra
        if can_probe:
            subject = measured.evidence.items[0].sources[0]
            # 主量留档复制了定义。核对同一主体后，仅还原本次签发身份，键、条件和回执原样沿用。
            if not same_record(subject.start, rule.subject):
                return "wrong_origin"
            subject = replace(subject, start=rule.subject)
            probes = scoped_empty_reads(
                session, subject, relation, foreign_key=rule.parent_subject_key, partition=partition,
                plant_scope=measured.plant, as_of=run.intent.as_of, review_cutoff=run.intent.review_cutoff,
                current=current, others=(*parents.groups, *measured.groups),
            )
            for probe in probes:
                if probe.key not in items:
                    continue
                pages, rows = sets.limits()
                if not pages or not probe.available:
                    break
                result = await probe.read(max_pages=pages, max_rows=rows)
                if not result or not result.pages:
                    sets.charge(pages, rows)
                    break
                sets.charge(len(result.pages), sum(len(page.items) for page in result.pages))
                if proof := probe.confirmed:
                    groups.append(proof)
                    empty.add(probe.key)
        current()
        return Breakdown(tuple(groups), _calculate(items, facts, empty, columns), definition, partition, run.intent)
    except (ReadFailure, AttributeError, KeyError, IndexError, TypeError, ValueError) as error:
        return _stop(error)
