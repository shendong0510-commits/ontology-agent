"""把同一次授权访问签发的定义、实际派发参数和 PA06/07 页组交给明细核验，不发起读取。"""

from copy import deepcopy
from dataclasses import KW_ONLY, dataclass, replace

from ontology_agent.adapters.platform import (
    Condition as Filter, DefinitionDetail, LinkStep, ObjectResult, ObjectType, QueryPage,
)
from ontology_agent.adapters.platform._objects import key_type, key_value, property_name
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _link, _projection, _value
from ontology_agent.adapters.platform.reread import _check_gap_reports
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap, assess_lines, baseline, index_lines
from ontology_agent.domain.anchored_quantity import Calculation, Condition, OneOf, Ordered, ParentCondition, Positive
from ontology_agent.domain.event_window import (
    EventPlantScope, EventReviewCutoff, event_instant, valid_plant_scope, valid_review,
)
from ontology_agent.domain.quantities import AtOrBefore, Equals, QuantityRow

from .definition_checks import consistent_definitions
from .grounding import DefinitionSession, LinkCandidate
from .property_units import matches_unit
from .range_lookup import watermark_gap
from .scoped_event import covers_plant


@dataclass(frozen=True, repr=False)
class QueryGroup:
    """保留 query_objects 实参和相应整份返回。页组不带出站参数，不能事后从命中行推断选列或键。"""

    start: ObjectType
    keys: tuple[str | int, ...] | None
    select: tuple[DefinitionDetail, ...]
    result: ObjectResult
    around: LinkStep | None = None
    where: tuple[Filter, ...] | None = None


@dataclass(frozen=True, repr=False)
class AnchoredRule:
    """来自受信绑定的版本化声明。上级的主体外键必须与主体到上级的直接关系一并核准。"""

    source: str
    version: str
    subject: ObjectType
    detail_link: LinkStep
    amount: DefinitionDetail
    unit: DefinitionDetail | None
    conditions: tuple[Condition, ...]
    empty_means_zero: bool
    _: KW_ONLY
    baseline: DefinitionDetail | None = None
    baseline_unit: DefinitionDetail | None = None
    parent_link: LinkStep | None = None
    parent_owner_link: LinkStep | None = None
    parent_subject_key: DefinitionDetail | None = None
    parent_conditions: tuple[ParentCondition, ...] = ()


@dataclass(frozen=True, repr=False)
class BalanceRule:
    """余量在主量差额上再扣各列小计。主量隐含一次，不能在这里重列。"""

    name: str
    deductions: tuple[DefinitionDetail, ...]


@dataclass(frozen=True, repr=False, kw_only=True)
class BatchRule(AnchoredRule):
    """由受信绑定提供直接外键定义。明细到主体和可选上级均须逐行对照实际关联。"""

    detail_subject_key: DefinitionDetail
    detail_parent_key: DefinitionDetail | None = None
    balance: BalanceRule | None = None


@dataclass(frozen=True, repr=False, kw_only=True)
class AnchoredEvidence(Calculation):
    """服务端留存已核原件的副本，不携带访问权。再次查看要用当前授权重新核实声明及各组来源。"""

    rule: AnchoredRule | None = None
    key: str | int | None = None
    as_of: str | None = None
    review_cutoff: EventReviewCutoff | None = None
    plant_scope: EventPlantScope | None = None
    sources: tuple[QueryGroup, ...] = ()


@dataclass(frozen=True, repr=False)
class BatchEvidence:
    """按请求键交付，缺口汇总包括未决项。未能确认授权或请求键时不返回原件。"""

    items: tuple[AnchoredEvidence, ...] = ()
    gaps: tuple[str, ...] = ()


def _require(condition: bool, gap: str) -> None:
    if not condition:
        raise QuantityGap(gap)


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _link_rule(session: DefinitionSession, start: ObjectType, step: LinkStep, direction: str) -> None:
    """按真实端名、可查方向和基数核定直接关系。一个出站名不能在多个终点间歧义。"""
    key_type(session.access, step.target)
    candidate = LinkCandidate(
        start.detail.ref, step.target.detail.ref, step.link.ref, step.direction, step.api_name, step.link.request_id,
    )
    _require(
        step.direction == direction and start.name != step.target.name
        and _link(session.access, start, step) in ("one-to-one", "one-to-many")
        and not session.check_outgoing(candidate), "invalid_link",
    )


def _measure(
    session: DefinitionSession, owner: ObjectType, amount: DefinitionDetail, unit: DefinitionDetail | None,
    selected: tuple[DefinitionDetail, ...],
) -> tuple[str, str | None, str | None]:
    """同行单位从量值声明或版本化口径核准，固定单位只能来自量值定义。"""
    name = property_name(session.access, owner, amount)
    label = property_name(session.access, owner, unit) if unit else None
    doc = amount.definition
    fixed = doc.get("unit")
    if unit is not None:
        _require(any(item is unit for item in selected) and fixed is None
                 and unit.definition["baseType"] == "string", "invalid_measure")
    else:
        _require(_text(fixed), "missing_unit")
    _require(
        any(item is amount for item in selected) and doc.get("baseType") in ("integer", "decimal")
        and matches_unit(doc, fixed=fixed, column=unit.ref.ref if unit else None),
        "invalid_measure",
    )
    return name, label, fixed


def _conditions(
    terms: tuple[Condition, ...], selected: tuple[DefinitionDetail, ...], amount: str | None,
    *, allow_set: bool = False,
) -> None:
    """集合按本次读法开放。只有明细有量值列，才能核量值和实际时刻。"""
    columns = {item.ref.ref.partition(".")[2]: item.definition for item in selected}
    _require(type(terms) is tuple and (amount is not None or len(terms) == 1), "invalid_condition")
    for term in terms:
        if type(term) is Equals:
            expected = {str: "string", bool: "boolean"}.get(type(term.value))
            _require(expected and columns.get(term.field, {}).get("baseType") == expected, "invalid_condition")
        elif allow_set and type(term) is OneOf:
            column = columns.get(term.field, {})
            _require(
                column.get("baseType") == "string" and (amount is not None or column.get("filterable") is True)
                and type(term.values) is tuple and 1 <= len(term.values) <= 500
                and all(_text(v) and _value("string", v) is not None for v in term.values)
                and len(set(term.values)) == len(term.values), "invalid_condition",
            )
        elif amount and type(term) is Positive:
            _require(term.field == amount, "invalid_condition")
        elif amount and type(term) in (Ordered, AtOrBefore):
            names = (term.field,) if type(term) is AtOrBefore else (term.before, term.after)
            _require(type(term.null_means_unseen) is bool and len(set(names)) == len(names), "invalid_condition")
            for name in names:
                doc = columns.get(name, {})
                _require(doc.get("baseType") == "timestamp" and doc.get("role") == "actualTime", "invalid_time")
        else:
            raise QuantityGap("invalid_condition")


def _rows(
    session: DefinitionSession, evidence: AnchoredEvidence, group: QueryGroup,
    start: ObjectType, keys: set[str | int], step: LinkStep | None,
) -> tuple[tuple[QuantityRow, ...], dict[str | int, str]]:
    """独立核实每组实际请求与完整响应。不同表的数据版本可不同，发布和数据清单必须相同。"""
    access = session.access
    _require(type(group) is QueryGroup and group.start == start and group.around == step
             and type(group.keys) is tuple and type(group.select) is tuple and group.where is None, "invalid_request")
    # 两次访问可给出完全相同的定义值。实际请求和声明各自都须来自本次签发。
    start_kind = key_type(access, group.start)
    if group.around:
        _link(access, group.start, group.around)
    target = group.around.target if group.around else group.start
    target_kind = key_type(access, target)
    requested = tuple(key_value(start_kind, k) for k in group.keys)
    _require(None not in requested and set(requested) == keys and len(requested) == len(keys) <= 500, "wrong_keys")
    columns = _projection(access, target, group.select)
    result = group.result
    _require(type(result) is ObjectResult and result.stop is None and result.stopped_page is None
             and result.retryable is None and type(result.pages) is tuple and result.pages
             and type(result.request_ids) is tuple and len(result.pages) == len(result.request_ids)
             and _text(result.receipt) and result.receipt in access._directory.receipts
             and all(map(_text, result.request_ids))
             and len(set(result.request_ids)) == len(result.pages), "incomplete")
    for old in evidence.sources:
        _require(result.receipt != old.result.receipt and set(result.request_ids).isdisjoint(old.result.request_ids),
                 "conflict")
    names = (start.name, target.name) if step else (start.name,)
    batch = type(evidence.rule) is BatchRule
    rows, missing = [], {}
    pk = target.primary_key.ref.ref.partition(".")[2]
    for number, page in enumerate(result.pages, 1):
        _require(type(page) is QueryPage and type(page.page) is int and page.page == number
                 and page.request_id == result.request_ids[number - 1] and page.receipt == result.receipt
                 and page.release == access.release and page.data_snapshot == access.data_snapshot
                 and _text(page.data_version) and page.data_version == result.pages[0].data_version, "invalid_page")
        _require(page.issues == page.withheld == () and type(page.missing_keys) is tuple
                 and type(page.unlinked) is tuple and type(page.items) is tuple, "incomplete")
        if evidence.plant_scope:
            _require(covers_plant(page, evidence.plant_scope, *names), "restricted")
        else:
            _require(len(page.row_scope) == len(names) and {r["objectType"] for r in page.row_scope} == set(names)
                     and all(r["rows"] == "all" and "plants" not in r for r in page.row_scope), "restricted")
        _require(len(page.freshness) == len(names) and {w["objectType"] for w in page.freshness} == set(names),
                 "unknown_watermark")
        for water in page.freshness:
            if gap := watermark_gap(water, event_instant(evidence.as_of), evidence.review_cutoff):
                raise QuantityGap(gap)
        if not batch:
            # 单笔入口保持保守边界，缺主体或上级不能作为真实空集。
            _require(not page.missing_keys, "incomplete")
            for item in page.unlinked:
                _require(step is evidence.rule.detail_link and not evidence.plant_scope
                         and item["reason"] == "empty", "unlinked")
        for item in (*page.missing_keys, *page.unlinked):
            missing[key_value(start_kind, item["key"])] = item["reason"]
        for row in page.items:
            _require(("from" in row) == (step is not None) and row["objectType"] == target.name, "wrong_origin")
            origin = key_value(start_kind, row["from"] if step else row["key"])
            key = key_value(target_kind, row["key"])
            _require(origin in keys and key is not None, "wrong_origin")
            props = row["properties"]
            _require(props.keys() == columns.keys(), "missing_column")
            for field, kind in columns.items():
                _require(props[field] is None or _value(kind, props[field]) is not None, "wrong_type")
            _require(pk not in props or key_value(target_kind, props[pk]) == key, "wrong_origin")
            properties = tuple((name, props[name]) for name in columns)
            rows.append(QuantityRow(origin, key, target.name, properties, number, page.request_id, page.receipt))
    if batch or any(page.gap_report is not None for page in result.pages):
        # PA15 从逐页原报告重放去重，另核原报告确实对应当前起点、终点和方向。
        _check_gap_reports(result.pages, step is not None)
        report = result.pages[0].gap_report
        if report is not None:
            _require(report.key_type == start_kind and report.source == start.name and report.target == target.name
                     and report.foreign is (step is not None and step.direction == "reverse"), "invalid_report")
    hits = {row.origin for row in rows}
    _require(hits.isdisjoint(missing) and hits | missing.keys() == keys, "incomplete")
    return tuple(rows), missing


def _foreign_key(
    session: DefinitionSession, owner: ObjectType, field: DefinitionDetail,
    selected: tuple[DefinitionDetail, ...], kind: str,
) -> str:
    """确认外键与被引用主键同型，而且确实以本次签发的列取回。"""
    _require(type(field) is DefinitionDetail and any(item is field for item in selected)
             and field.definition["baseType"] == kind, "invalid_foreign_key")
    return property_name(session.access, owner, field)


def _deductions(
    session: DefinitionSession, rule: BatchRule, selected: tuple[DefinitionDetail, ...],
) -> tuple[str, ...]:
    """余量声明要求基准、主量和每个扣减列都显式使用各自行的单位。"""
    balance = rule.balance
    if balance is None:
        return ()
    _require(type(balance) is BalanceRule and _text(balance.name) and type(balance.deductions) is tuple
             and balance.deductions and rule.baseline is not None, "invalid_balance")

    def quantity(prop: DefinitionDetail, unit: DefinitionDetail | None) -> None:
        doc = prop.definition
        _require(unit is not None and doc.get("baseType") == "decimal" and doc.get("role") == "quantity"
                 and doc.get("unitProperty") == unit.ref.ref, "invalid_balance")

    quantity(rule.baseline, rule.baseline_unit)
    quantity(rule.amount, rule.unit)
    for prop in balance.deductions:
        _measure(session, rule.detail_link.target, prop, rule.unit, selected)
        quantity(prop, rule.unit)
    names = tuple(prop.ref.ref for prop in balance.deductions)
    _require(rule.amount.ref.ref not in names and len(set(names)) == len(names), "invalid_balance")
    return names


def _parent_columns(
    session: DefinitionSession, rule: AnchoredRule, details: QueryGroup, subject_kind: str,
) -> tuple[str | None, str | None]:
    """核准明细到上级、主体到上级的两条关系。明细为空时也须能核实条件所指的同版定义。"""
    upper, owner = rule.parent_link, rule.parent_owner_link
    child_key = rule.detail_parent_key if type(rule) is BatchRule else None
    if upper is None:
        _require(owner is None and rule.parent_subject_key is None
                 and not rule.parent_conditions and child_key is None, "invalid_parent")
        return None, None
    _require(owner is not None and rule.parent_subject_key is not None
             and owner.target == upper.target, "invalid_parent")
    _link_rule(session, rule.detail_link.target, upper, "reverse")
    _link_rule(session, rule.subject, owner, "forward")
    fk = rule.parent_subject_key
    field = property_name(session.access, upper.target, fk)
    _require(fk.definition["baseType"] == subject_kind, "invalid_parent")
    names = {f"{upper.target.name}.{term.field}" for term in rule.parent_conditions}
    fields = tuple(doc for ref, doc in session.details.items() if ref.kind == "property" and ref.ref in names)
    for doc in fields:
        property_name(session.access, upper.target, doc)
    _conditions(rule.parent_conditions, fields, None, allow_set=True)
    if type(rule) is not BatchRule:
        return field, None
    child = _foreign_key(session, rule.detail_link.target, child_key, details.select,
                         key_type(session.access, upper.target))
    _require(child_key.ref != rule.detail_subject_key.ref, "invalid_foreign_key")
    return field, child


def _gap(item: AnchoredEvidence, reason: str) -> AnchoredEvidence:
    return replace(item, gaps=(*item.gaps, reason))


def _subjects(
    session: DefinitionSession, common: AnchoredEvidence, subject: QueryGroup, keys: tuple[str | int, ...],
) -> tuple[dict[str | int, AnchoredEvidence], set[str | int]]:
    """先确认主体是否存在。基准只取一次，单独的基准缺口不抹去明细本身能证明的量。"""
    rule = common.rule
    rows, absent = _rows(session, common, subject, rule.subject, set(keys), None)
    _require(type(rule) is BatchRule or len(rows) == 1, "ambiguous_subject")
    anchors = index_lines(rows, by_origin=False)
    if rule.baseline is not None:
        name, unit, fixed = _measure(session, rule.subject, rule.baseline, rule.baseline_unit, subject.select)
    else:
        _require(rule.baseline_unit is None, "invalid_measure")
    items = {}
    for key in keys:
        item = replace(common, key=key, sources=(subject,))
        if key in absent:
            item = _gap(item, "subject_" + absent[key])
        elif rule.baseline is not None:
            values = dict(anchors[key].properties)
            try:
                base = baseline(values[name], values[unit] if unit else fixed)
                item = replace(item, baseline=base.baseline, baseline_unit=base.baseline_unit, gaps=base.gaps)
            except QuantityGap as exc:
                if type(rule) is not BatchRule:
                    raise
                item = _gap(item, "baseline_" + str(exc))
        items[key] = item
    return items, set(anchors)


def _verify(
    session: DefinitionSession, rule: AnchoredRule, keys: tuple[str | int, ...], *, as_of: str,
    subject: QueryGroup, details: QueryGroup, parents: QueryGroup | None, review_cutoff: EventReviewCutoff | None,
    plant_scope: EventPlantScope | None, batch: bool,
) -> BatchEvidence:
    """一次核准共享的请求与整组原件。分组前先按全批核重，避免同一笔明细在两个主体各计一次。"""
    observed = event_instant(as_of)
    access = session.access
    if (
        session.check() or not session.directory or session.directory.stop or not access.data_snapshot
        or observed is None or not valid_review(review_cutoff, observed) or not valid_plant_scope(plant_scope)
    ):
        return BatchEvidence(gaps=("stale",))
    headers = dict(zip(session.directory.refs, session.directory.items, strict=True))
    if stop := consistent_definitions(session, headers, session.details):
        return BatchEvidence(gaps=(stop,))
    items, pending = {}, set()
    try:
        _require(type(rule) is (BatchRule if batch else AnchoredRule) and _text(rule.source) and _text(rule.version)
                 and type(rule.empty_means_zero) is bool, "invalid_rule")
        start = rule.subject
        kind = key_type(access, start)
        _require(type(keys) is tuple and 0 < len(keys) <= 500, "invalid_key")
        requested = tuple(key_value(kind, key) for key in keys)
        wanted = set(requested)
        _require(None not in wanted and len(wanted) == len(keys)
                 and (not batch or kind != "string" or all(map(_text, requested))), "invalid_key")
        common = AnchoredEvidence(rule=rule, as_of=as_of, review_cutoff=review_cutoff, plant_scope=plant_scope)
        pending = wanted
        items = {key: replace(common, key=key) for key in requested}
        items, pending = _subjects(session, common, subject, requested)
        common = replace(common, sources=(subject,))

        step = rule.detail_link
        _link_rule(session, start, step, "forward")
        _require(step.link.definition["cardinality"] == "one-to-many", "invalid_link")
        lines, missing = _rows(session, common, details, start, wanted, step)
        name, unit, fixed = _measure(session, step.target, rule.amount, rule.unit, details.select)
        _conditions(rule.conditions, details.select, name, allow_set=batch)
        common = replace(common, sources=(*common.sources, details))
        deductions = ()
        if batch:
            foreign = _foreign_key(session, step.target, rule.detail_subject_key, details.select, kind)
            deductions = _deductions(session, rule, details.select)
        entries = index_lines(lines, by_origin=False)
        grouped = {key: [] for key in requested}
        for row in entries.values():
            if batch:
                _require(key_value(kind, dict(row.properties)[foreign]) == row.origin, "wrong_subject")
            grouped[row.origin].append(row)
        field, child_key = _parent_columns(session, rule, details, kind)
        if rule.parent_link is None or not entries:
            _require(parents is None, "invalid_parent")
        unknown = tuple((column, None) for column in deductions)
        for key in pending:
            items[key] = replace(items[key], sources=common.sources, deductions=unknown)
        owners, unlinked = {}, {}

        def assess(key: str | int) -> AnchoredEvidence:
            """只从同一批已核原件中取当前键的事实。局部缺证留在该项。"""
            item = items[key]
            lines = grouped[key]
            if key in missing and missing[key] != "empty":
                return _gap(item, "detail_" + missing[key])
            for row in lines:
                if row.key in unlinked:
                    return _gap(item, "parent_" + unlinked[row.key])
            try:
                return assess_lines(
                    item, tuple(lines), owners, amount=name, unit=unit, fixed_unit=fixed,
                    conditions=rule.conditions, parent_subject_key=field, parent_conditions=rule.parent_conditions,
                    observed=observed, empty_means_zero=rule.empty_means_zero, detail_parent_key=child_key,
                    deductions=deductions,
                )
            except QuantityGap as exc:
                return _gap(item, str(exc))
            except OverflowError:
                return _gap(item, "precision_exceeded")

        # 已证空与明细未决都不依赖别的主体的上级原件。后续缺页只影响仍需上级的项。
        for key in pending & missing.keys():
            items[key] = assess(key)
        pending -= missing.keys()
        if rule.parent_link is not None and entries:
            _require(parents is not None and any(item is rule.parent_subject_key for item in parents.select),
                     "missing_parent")
            _conditions(rule.parent_conditions, parents.select, None, allow_set=True)
            upper, unlinked = _rows(session, common, parents, step.target, set(entries), rule.parent_link)
            owners = index_lines(upper, by_origin=True)
            common = replace(common, sources=(*common.sources, parents))
        for key in pending:
            if parents is not None:
                items[key] = replace(items[key], sources=common.sources)
            items[key] = assess(key)
    except (ReadFailure, KeyError, AttributeError, ValueError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, QuantityGap) else "invalid_source"
        if not items:
            return BatchEvidence(gaps=(reason,))
        for key in pending:
            items[key] = _gap(items[key], reason)
    if session.check():
        return BatchEvidence(gaps=("stale",))
    gaps = tuple(dict.fromkeys(gap for item in items.values() for gap in item.gaps))
    # 在同一个副本里保留共享引用。页数和行数不随主体数再次成倍增长。
    return deepcopy(BatchEvidence(tuple(items.values()), gaps))


def verify_anchored_quantities(
    session: DefinitionSession, rule: BatchRule, keys: tuple[str | int, ...], *, as_of: str, subject: QueryGroup,
    details: QueryGroup, parents: QueryGroup | None = None, review_cutoff: EventReviewCutoff | None = None,
    plant_scope: EventPlantScope | None = None,
) -> BatchEvidence:
    """按互异主体键核实已读取的原件。只接收受信端绑定的声明，不能代替平台发布核权。"""
    return _verify(
        session, rule, keys, as_of=as_of, subject=subject, details=details, parents=parents,
        review_cutoff=review_cutoff, plant_scope=plant_scope, batch=True,
    )


def verify_anchored_quantity(
    session: DefinitionSession, rule: AnchoredRule, key: str | int, *, as_of: str, subject: QueryGroup,
    details: QueryGroup, parents: QueryGroup | None = None, review_cutoff: EventReviewCutoff | None = None,
    plant_scope: EventPlantScope | None = None,
) -> AnchoredEvidence:
    """单笔与批量共用上级资格。单笔仍不接收明细集合与附加扣减。"""
    result = _verify(
        session, rule, (key,), as_of=as_of, subject=subject, details=details, parents=parents,
        review_cutoff=review_cutoff, plant_scope=plant_scope, batch=False,
    )
    return result.items[0] if result.items else AnchoredEvidence(gaps=result.gaps)
