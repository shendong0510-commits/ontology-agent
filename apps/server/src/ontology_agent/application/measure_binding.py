"""将本次发布的核量声明完整交给明细核验器。只绑定定义和读法，不能在这里预筛明细。"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from ontology_agent.adapters.platform import DefinitionDetail, LinkStep, MeasureItem, ObjectType, verify_measure
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import link_ends
from ontology_agent.domain.anchored_quantity import Condition, OneOf, Ordered, ParentCondition, Positive
from ontology_agent.domain.quantities import AtOrBefore, Equals

from .anchored_quantity import AnchoredRule, BalanceRule, BatchRule, _conditions, _deductions, _link_rule, _measure
from .definition_checks import consistent_definitions
from .grounding import DefinitionSession


def current_measure(session: DefinitionSession, item: MeasureItem) -> bool:
    """同一用户可同时提交相同问题。图视图的版本和授权相同也得核对任务号。"""
    now = session.current()
    return (
        now is not None and not session.check(now)
        and type(now.task_id) is str and bool(now.task_id.strip()) and now.task_id == session.view.task_id
        and verify_measure(session.access, item)
    )


@dataclass(frozen=True, repr=False)
class BatchBinding:
    """按本次签发的声明取齐原值。选列用原件，关联键和页预算由执行端逐组提供。"""

    rule: BatchRule
    subject_select: tuple[DefinitionDetail, ...]
    detail_select: tuple[DefinitionDetail, ...]
    parent_select: tuple[DefinitionDetail, ...]
    definitions: tuple[DefinitionDetail, ...]

    def current(self, session: DefinitionSession, item: MeasureItem) -> bool:
        """等待查询期间只复核本口径依赖。另给的分区列失效只会影响使用它的补证。"""
        if not current_measure(session, item) or not session.directory or session.directory.stop:
            return False
        docs = {d.ref: d for d in self.definitions}
        rows = dict(zip(session.directory.refs, session.directory.items, strict=True))
        return (all(session.details.get(ref) is d for ref, d in docs.items())
                and not consistent_definitions(session, rows, docs))


def _local(name: str) -> str:
    return name.partition(".")[2]


def _qualification(node: dict, *, allow_set: bool) -> ParentCondition:
    """保留完整允许值和声明顺序。单笔仅上级可用集合，批量也可用于明细。"""
    if (allow_set and node["op"] == "in" and set(node) == {"op", "property", "values"}
            and type(node["values"]) is list):
        return OneOf(_local(node["property"]), tuple(node["values"]))
    if node["op"] != "eq" or set(node) != {"op", "property", "value"} or type(node["value"]) not in (bool, str):
        raise QuantityGap("invalid_condition")
    return Equals(_local(node["property"]), node["value"])


def _terms(item: MeasureItem, *, allow_set: bool) -> tuple[tuple[Condition, ...], list[str]]:
    """只展开合取。时刻按声明顺序核对相邻项，并逐项核对观察截止和空值政策。"""
    spec = item.definition["measure"]
    stamps = spec.get("timestamps", ())
    if len(set(stamps)) != len(stamps):
        raise QuantityGap("invalid_time")
    terms, columns, required = [], [], set()
    pending = [item.definition["where"]] if "where" in item.definition else []
    while pending:
        node = pending.pop()
        match node:
            case {"op": "and", "conditions": list(parts)} if len(node) == 2 and parts:
                pending.extend(reversed(parts))
            case {"op": "not", "condition": {"op": "isNull", "property": name} as inner} if (
                len(node) == len(inner) == 2 and name in stamps
            ):
                required.add(name)
            case {"op": "gt", "property": name, "value": value} if (
                len(node) == 3 and name == spec["quantity"] and Decimal(value) == 0
            ):
                terms.append(Positive(_local(name)))
            case {"op": "eq" | "in", "property": name}:
                terms.append(_qualification(node, allow_set=allow_set))
                columns.append(name)
            case _:
                raise QuantityGap("invalid_condition")
    # Ordered 的空值政策作用于两端，不能把一端的非空限定扩展到另一端。
    if required and required != set(stamps):
        raise QuantityGap("invalid_condition")
    terms.extend(AtOrBefore(_local(name), bool(required)) for name in stamps)
    terms.extend(Ordered(_local(a), _local(b), bool(required)) for a, b in zip(stamps, stamps[1:]))
    return tuple(terms), [*columns, *stamps]


def step(
    session: DefinitionSession, start: ObjectType, target: ObjectType, edge: DefinitionDetail, direction: str,
) -> LinkStep:
    """按真实起止端取出站名。即使上游只要求一列，也须检查其它终点有没有冲突的同名端。"""
    ends = link_ends(edge.definition, start.name, target.name, None)
    if not ends or len(ends) != 1 or ends[0][0] != direction:
        raise QuantityGap("invalid_link")
    result = LinkStep(target, edge, *ends[0], session.allow_trial)
    _link_rule(session, start, result, direction)
    return result


def _bind(
    session: DefinitionSession, item: MeasureItem, *, batch: bool,
) -> tuple[AnchoredRule, tuple[DefinitionDetail, ...], tuple[DefinitionDetail, ...]]:
    """两种执行器共用关系、上级资格与单位。只有批量入口解释明细集合及附加列。"""
    spec = item.definition["measure"]
    if "baseline" not in spec:
        raise QuantityGap("missing_baseline")
    # 即使没有新的筛选运算，忽略附加扣减也会把差额误当成余量。
    if not batch and "balance" in spec:
        raise QuantityGap("invalid_measure")
    docs = {ref.key: session.details[ref] for ref in item.requires}
    base, parent = spec["baseline"], spec.get("parent")

    def prop(name):
        return docs["property", name]

    def obj(name, key):
        return ObjectType(docs["objectType", name], prop(key))

    subject = obj(spec["subject"], spec["subjectKey"])
    detail = obj(item.definition["objectType"], spec["primaryKey"])
    down = step(session, subject, detail, docs["linkType", spec["subjectLink"]], "forward")
    if down.link.definition["cardinality"] != "one-to-many":
        raise QuantityGap("invalid_link")
    subject_kind = key_type(session.access, subject)
    amount, unit = prop(spec["quantity"]), prop(spec["unit"])
    baseline, scale = prop(base["quantity"]), prop(base["unit"])
    _measure(session, subject, baseline, scale, (baseline, scale))

    # 关联返回的 from 只说明本次从哪个键出发。另取声明的外键供派发端逐笔比对。
    columns = [spec["subjectForeignKey"]]
    parent_fields, parent_terms = (), ()
    upper = owner = fk = None
    if parent:
        target = obj(parent["objectType"], parent["primaryKey"])
        upper = step(session, detail, target, docs["linkType", parent["link"]], "reverse")
        owner = step(session, subject, target, docs["linkType", parent["subjectLink"]], "forward")
        fk = prop(parent["subjectForeignKey"])
        if fk.definition["baseType"] != subject_kind:
            raise QuantityGap("invalid_parent")
        columns.append(parent["foreignKey"])
        parent_terms = (_qualification(parent["where"], allow_set=True),)
        names = (parent["subjectForeignKey"], parent["where"]["property"])
        parent_fields = tuple(prop(n) for n in dict.fromkeys(names))
        _projection(session.access, target, parent_fields)
        _conditions(parent_terms, parent_fields, None, allow_set=True)

    terms, fields = _terms(item, allow_set=batch)
    columns.extend((spec["quantity"], spec["unit"], *fields))
    extra = {}
    if batch:
        foreign = prop(spec["subjectForeignKey"])
        child = prop(parent["foreignKey"]) if parent else None
        if foreign.definition["baseType"] != subject_kind or child and (
            child is foreign or child.definition["baseType"] != key_type(session.access, upper.target)
        ):
            raise QuantityGap("invalid_foreign_key")
        extra.update(detail_subject_key=foreign, detail_parent_key=child)
        if balance := spec.get("balance"):
            columns.extend(balance["deductions"])
            extra["balance"] = BalanceRule(balance["name"], tuple(prop(n) for n in balance["deductions"]))
    selected = tuple(prop(name) for name in dict.fromkeys(columns))
    _projection(session.access, detail, selected)
    name, _, _ = _measure(session, detail, amount, unit, selected)
    _conditions(terms, selected, name, allow_set=batch)
    rule_type = BatchRule if batch else AnchoredRule
    rule = rule_type(
        item.ref.ref, item.ref.version, subject, down, amount, unit, terms, spec["empty"] == "zero",
        baseline=baseline, baseline_unit=scale, parent_link=upper, parent_owner_link=owner,
        parent_subject_key=fk, parent_conditions=parent_terms, **extra,
    )
    return rule, selected, parent_fields


def bind_measure(
    session: DefinitionSession, item: MeasureItem,
) -> tuple[AnchoredRule, tuple[DefinitionDetail, ...], tuple[DefinitionDetail, ...]]:
    """原单笔入口不能忽略新运算。调用者先核准声明及必要依赖。"""
    return _bind(session, item, batch=False)


def bind_batch_measure(session: DefinitionSession, item: MeasureItem) -> BatchBinding:
    """在读取实例前复核声明原件和全部同版依赖。无法绑定时只返回可解释的缺口。"""
    try:
        directory = session.directory
        if (not current_measure(session, item) or not directory or directory.stop
                or "query_objects" not in dict(session.access.catalog)):
            raise QuantityGap("stale")
        rows = dict(zip(directory.refs, directory.items, strict=True))
        # 依赖可能再引用所属对象。保留这次实际核准的完整集合，查看时逐项对照。
        docs, pending = {}, list(item.requires)
        while pending:
            ref = pending.pop()
            doc = session.details.get(ref)
            if not doc or doc.ref is not ref:
                raise QuantityGap("missing_definition")
            if ref not in docs:
                docs[ref] = doc
                pending.extend(doc.requires)
        if stop := consistent_definitions(session, rows, docs):
            raise QuantityGap(stop)
        if rows[item.ref]["request"]["objectSet"].keys() - {"objectType", "where"}:
            raise QuantityGap("invalid_condition")
        rule, details, parents = _bind(session, item, batch=True)
        subject = (rule.baseline, rule.baseline_unit)
        _projection(session.access, rule.subject, subject)
        _deductions(session, rule, details)
        return BatchBinding(rule, subject, details, parents, tuple(docs.values()))
    except QuantityGap:
        raise
    except (ReadFailure, KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        raise QuantityGap("invalid_measure") from None
