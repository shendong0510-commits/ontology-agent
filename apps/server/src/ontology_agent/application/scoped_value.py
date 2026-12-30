"""在同一批已核准的原词中，按本端编号声明限定一项属性。取齐范围页后才判断短号是否唯一。"""

import re
from dataclasses import dataclass

from ontology_agent.adapters.models.protocol import DISCOVERY_VERSIONS
from ontology_agent.adapters.platform import Condition, DefinitionDetail, ObjectType
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .event_delivery import DeliveryAccess
from .filtered_goal import _QUALIFIER
from .first_lookup import FirstLookup
from .goal_intake import _IDENTIFIER, _consistent, _primary, _uncovered, _unit_ref, _value_columns
from .local_goals import ProposedGoal
from .meaning_candidates import _overlaps
from .measure_goals import MeasureWords
from .measure_lookup import check_pages, key, rows
from .measure_plan import _NOW, _one
from .name_proposal import NameBasis
from .object_plan import _EXTRA_ACTION, _LINKED_JOIN, _target, asked_unit, check_unit, moment, value_owner
from .path_plan import PathAccess, PathPolicy, _permissions
from .property_evidence import PropertyEvidence, verified_value
from .proposed_scope import _labels, _simple
from .published_event import EventIntent
from .scoped_identifier import identifier_range
from .successor_plan import _time_role
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class ScopedValue:
    """编号与所问列必须属于同一类型。定义、范围和题面一起重签，保留原提议供按原位置复核。"""

    owner: ObjectType
    where: tuple[Condition, ...]
    select: tuple[DefinitionDetail, ...]
    reference: str
    separator: str
    attribute: DefinitionDetail
    unit_property: DefinitionDetail | None
    requested_unit: str | None
    permissions: tuple[tuple[DefinitionRef, PathAccess], ...]
    display: tuple[DefinitionRef, ...]
    label: str
    question: str
    proposal: NameBasis


def scoped_owner(words: MeasureWords, basis: NameBasis) -> DefinitionRef | None:
    """只按单项读值提议判断是否涉及短号声明。正式主键已有标记时仍沿原按键入口。"""
    owner = value_owner(words, basis)
    if not owner or basis.version not in DISCOVERY_VERSIONS or basis.paths:
        return None
    goal, = basis.goals
    if goal.gap not in ("none", "ambiguous") or goal.relation or not any(p.role == "reference" for p in goal.support):
        return None
    return next((owner for r, doc in words.rows.items() if DefinitionRef(*r) == owner and "scopedIdentifier" in doc), None)


def _reference(question: str, goal: ProposedGoal, owner: DefinitionRef, rows: dict):
    """完整核对类型词和编号。只有简短指代能留待用户确认，不接纳第二个条件或另一处所求。"""
    ref = _one([p for p in goal.support if p.role == "reference"])
    if not _IDENTIFIER.fullmatch(ref.mention.text) or goal.focus.candidates != {goal.target}:
        raise QuantityGap("clarify")
    # 观察用语不替换原时点。业务列、另一个日期或第二个时间条件都不能并入指代。
    times = [p for p in goal.support if p.role == "time"]
    if times and (len(times) != 1 or times[0].candidates or not re.fullmatch(_NOW, times[0].mention.text)):
        raise QuantityGap("unsupported")
    spans = [p.mention for p in (*goal.support, goal.focus)]
    # 只标出列名时，前后的疑问词按普通原值核对。其余连接成分与关联读值共用判据。
    end = len(question.rstrip().rstrip("？?。"))
    gaps = [g for g in _uncovered(question, 0, end, spans) if not _LINKED_JOIN.fullmatch(g.text)]
    types = {r: d for r, d in rows.items() if r.kind == "objectType"}
    scoped = {r for r, row in types.items() if "scopedIdentifier" in row}
    subjects = [p for p in goal.support if p is not ref and p.role != "time"]
    if subjects:
        subject = _one(subjects)
        if gaps or subject.role != "subject" or not subject.candidates <= {owner}:
            raise QuantityGap("unsupported")
        mention = subject.mention
    else:
        if scoped != {owner}:
            raise QuantityGap("clarify")
        if not gaps:
            return ref
        # 模型可能只把类型标在编号上。原文剩余部分仍须是同一类型的短指代，不补写提议。
        mention = _one(gaps)
    word = normalized(mention.text)
    if not subjects:
        word = word.removesuffix("的").rstrip()
        if not word.startswith(("这", "那", "该")):
            raise QuantityGap("unsupported")
    exact = {r for r in types if word in _labels(rows[r])}
    if exact:
        if exact != {owner}:
            raise QuantityGap("clarify")
    else:
        hits = _overlaps(mention, types)
        if (
            isinstance(hits, str) or hits.keys() - {owner} or not _simple(word)
            # 泛称不一定有类型提示。没有独立名称依据时，必须只有一个可供确认的编号声明。
            or not hits and not (word.startswith(("这", "那", "该")) and scoped == {owner})
            or any(name in word for r, row in rows.items() if r.kind != "objectType" for name in _labels(row))
        ):
            raise QuantityGap("clarify")
    return ref


def _focus(words: MeasureWords, goal: ProposedGoal, owner: DefinitionRef, rows: dict, refs: dict, right: PathAccess):
    """核准已提议列的归属、用途和竞争含义。多个时间列可共用一种用途，用户确认具体字段。"""
    field, word = goal.target, goal.focus.mention
    doc = rows[field]
    raw = normalized(word.text).removesuffix("?")
    unit = asked_unit(word, doc)
    check_unit(doc, unit)
    if doc.get("baseType") == "timestamp" and (doc.get("role") or field in dict(right.time_roles)):
        _time_role(field, right, rows)
    if raw not in _labels(doc) and (
        _QUALIFIER.search(raw) or _EXTRA_ACTION.search(raw)
        or re.search(r"\d|[零〇一二三四五六七八九十百千万两]+\s*[年月日号天周时点分秒次个]", raw)
        or re.search(r"[无勿否除比仅限与和另再]|[昨今明后前]天|[上下]周|合计|累计|平均|求和|早于|晚于", raw)
    ):
        raise QuantityGap("unsupported")
    # 用户已说出另一列的完整名称时，不允许靠一次确认改查模型指定的列。
    for candidate, row in rows.items():
        if candidate.kind == "property" and candidate != field and row.get("objectType") == owner.ref:
            if any(len(n) >= 2 and n in raw and not any(n in name for name in _labels(doc)) for n in _labels(row)):
                raise QuantityGap("clarify")
    catalog = {ref: words.rows[ref] for ref in refs.values()}
    _target(words, goal, catalog, refs[owner], refs[field], {owner.ref}, None, unit=unit, confirm_name=True)
    return unit


async def prepare_scoped(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, owner: DefinitionRef, intent: EventIntent,
    scope: ScopeGrant | None, access: DeliveryAccess, policy: PathPolicy | None,
) -> ScopedValue | str:
    """按当前目录和独立授权一次取齐定义。任何许可、范围或原件冲突均停止，不能改查全局主键。"""
    if stop := words.check():
        return stop
    task, sdk = session.view, session.access
    zone = session.directory_zone(task.zone)
    if not policy or not {"objectType", "property"} <= set(words.kinds):
        return "not_authorized"
    if (
        not zone or event_instant(intent.as_of) != words.intake.observed_at
        or (task.task_id, task.authorization) != (access.owner.run_id, access.authorization)
        or (sdk._application, sdk._ontology) != (access.owner.application, access.owner.ontology)
        or scope is not None and (not scope.same_terms(intent) or not scope.ordinary(owner.ref))
    ):
        return "invalid_scope"
    try:
        refs = {DefinitionRef(*r): r for r, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
        visible = {r: words.rows[src] for r, src in refs.items()}
        goal, = basis.goals
        ref = _reference(task.question, goal, owner, visible)
        spec = identifier_range(session, words.rows, refs[owner], ref.mention, intent.terms())
        if isinstance(spec, str):
            return spec
        identifier = DefinitionRef(*spec.identifier)
        props = {r.ref: r for r in visible if r.kind == "property"}
        primary = _primary(visible[owner], props)
        if not primary:
            return "missing_key"
        # 同端标识列只提供归属线索。只有声明的范围编号可用于末段匹配，不能改查其他键。
        other = ref.candidates - {owner, identifier}
        if other and (identifier not in ref.candidates or any(
            r not in visible or r.kind != "property" or visible[r].get("objectType") != owner.ref
            or visible[r].get("baseType") not in ("string", "integer")
            or r != primary and visible[r].get("role") not in ("identifier", "code")
            for r in other
        )):
            return "invalid_proposal"
        permissions = _permissions(policy, access, (owner,), visible)
        right = permissions[0][1]
        requested = _focus(words, goal, owner, visible, refs, right)
        unit = _unit_ref(session, visible, props, owner, goal.target)
        selected = tuple(dict.fromkeys((identifier, goal.target, *((unit,) if unit else ()))))
        if right.plant != DefinitionRef(*spec.conditions[0].field) or not set(selected) <= set(right.display):
            return "not_authorized"
        display = tuple(dict.fromkeys((owner, *selected, *(DefinitionRef(*c.field) for c in spec.terms))))
        if any(not (visible[r].get("name") or "").strip() for r in display):
            return "incomplete"
        required = {refs[r] for r in (*display, primary)}
        if stop := await session.verify(tuple(r for r in words.rows if r in required)):
            return stop
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        if _permissions(policy, access, (owner,), visible) != permissions:
            return "not_authorized"
        docs = {r: session.details[refs[r]] for r in (*display, primary)}
        obj = ObjectType(docs[owner], docs[primary])
        key_type(sdk, obj)
        attribute = docs[goal.target]
        if not _value_columns(obj, attribute, docs.get(unit)):
            return "missing_unit"
        where = tuple(Condition(session.details[t.field], "eq", t.value) for t in spec.terms)
        select = tuple(docs[r] for r in selected)
        _filters(sdk, obj, where)
        _projection(sdk, obj, select)
        label, name = attribute.definition["name"], obj.detail.definition["name"]
        focus = goal.focus.mention.text.rstrip("？?")
        observed = moment(intent.as_of, zone).removeprefix(f"{spec.day.value} ")
        prompt = (
            f"查{name}的“{label}”来回答“{focus}”吗？"
            f"用“{docs[identifier].definition['name']}”末段匹配短号 {ref.mention.text}。"
            f"业务日 {spec.day.value}，{visible[right.plant]['name']} {intent.plant}，观察时点 {observed}。"
        )
        return ScopedValue(obj, where, select, ref.mention.text, spec.separator, attribute, docs.get(unit),
                           requested, permissions, display, label, prompt, basis)
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError):
        return "incomplete"


def scoped_fact(plan: ScopedValue, intent: EventIntent, group: QueryGroup) -> tuple[str, PropertyEvidence] | None:
    """按同一组全页判断唯一。返回空只表示完整范围内没有匹配，缺编号和缺页都不能据此排除。"""
    if not same_record(group, QueryGroup(plan.owner, (), plan.select, group.result, None, plan.where)):
        raise QuantityGap("wrong_origin")
    check_pages(group, intent)
    code = plan.select[0].ref.ref.partition(".")[2]
    found, seen = None, set()
    for row in rows(group):
        pk = key(plan.owner, row["key"])
        raw = row["properties"][code]
        if pk in seen or not isinstance(raw, str) or not raw.strip():
            raise QuantityGap("incomplete")
        seen.add(pk)
        _, sep, last = raw.rpartition(plan.separator)
        if sep and last == plan.reference:
            if found:
                raise QuantityGap("batch_identifier")
            found = raw, row["properties"]
    if not found:
        return None
    raw, properties = found
    proof = verified_value(plan, properties, ())
    if proof.reason not in ("verified", "null"):
        raise QuantityGap(proof.reason)
    return raw, proof
