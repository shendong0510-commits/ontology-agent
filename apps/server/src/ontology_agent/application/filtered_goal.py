"""从一批原词核准定位条件和所求原值。若原值属于另一对象，先核清所指方向和两端投影。"""

import re
from dataclasses import dataclass, replace
from datetime import date

from ontology_agent.adapters.platform import CatalogRef, Condition, DefinitionDetail, LinkStep, ObjectType
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _link, _projection, _value
from ontology_agent.agent.grounding import link_ends
from ontology_agent.agent.grounding.ontology_retrieval import normalized, usable
from ontology_agent.agent.grounding.semantic_binding import _clock, local_instant
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.temporal import ClockProposal

from .filtered_property import FilterScope
from .goal_intake import (
    GoalIntake, _CheckedWords, _consistent, _matches, _primary, _property_details, _uncovered,
    _unit_ref, _value_columns,
)
from .grounding import DefinitionSession
from .value_mentions import ValueMention


@dataclass(frozen=True, repr=False)
class FilterTerm:
    """保留原文中列名和值的不同位置。单位只来自原话，定义决定怎样核对。"""

    word: ValueMention
    label: Mention
    attribute: DefinitionDetail
    value: str | int
    unit_property: DefinitionDetail | None = None
    unit: str | None = None


@dataclass(frozen=True, repr=False)
class FilteredGoal:
    """按条件寻找一笔记录。where 仅含可安全下推的部分，读后仍须核对所有 conditions。"""

    subject: ValueMention
    focus: ValueMention
    scope: FilterScope
    owner: ObjectType
    attribute: DefinitionDetail
    unit_property: DefinitionDetail | None
    columns: tuple[DefinitionDetail, ...]
    where: tuple[Condition, ...]
    conditions: tuple[FilterTerm, ...]
    # 只在属性属于终点时填入。此处没有实例键，不能凭关系定义提前查询。
    link: LinkStep | None = None
    target_columns: tuple[DefinitionDetail, ...] = ()
    related: Mention | None = None


# 只消费明确的连接语。逗号可分开条件与所求列，句号、或、否定与比较均不可跨越。
_CONNECTORS = re.compile(
    r"(?:\s|请问|请|帮我|查询|查下|查|看|一下|原值|多少|什么|谁|的|是|呢|呀|啊|并且|且|和|[，,、])*+"
)
_EQUAL = re.compile(r"(?:等于|[为是=＝：:])\s*$")
# 只在已定位的两个对象之间识别所属关系，不能把它当作任意位置的填充词。
_ASSOCIATION = re.compile(r"\s*(?:[，,]\s*)?(?:的|(?:所?对应|关联|所指)的?)\s*")
_QUANTITY = re.compile(r"(-?[0-9]+(?:\.[0-9]+)?)\s*([^\W\d_][\w./²³-]*|[%％])")
_TEXT = re.compile(r"-?\w+(?:[./ -]\w+)*")
# 提议可能把另一个条件或比较词吞入“值”。不能把这种复合片段原样签发为一个等值条件。
_QUALIFIER = re.compile(r"[不未非没或且为]|等于|以上|以下|以外|以内|大于|小于|多于|少于|至少|至多|左右|之前|之后")


def _label(prefix: str, start: int, names: set[str]) -> Mention | None:
    """只认紧邻等值词的已发布名称或别名。不能让模型从值猜属性或越过其他原词。"""
    equal = _EQUAL.search(prefix)
    if not equal:
        return None
    left = prefix[:equal.start()].rstrip()
    size = max((
        len(name) for name in names if len(name) <= len(left)
        and normalized(left[-len(name):]) == normalized(name)
    ), default=0)
    return Mention(start + len(left) - size, left[-size:]) if size else None


def _term(
    session: DefinitionSession, scope: FilterScope, word: ValueMention, label: Mention,
    attribute: DefinitionDetail, unit: DefinitionDetail | None,
) -> FilterTerm | str:
    """按发布类型复核角色与原值，钟点只使用另行批准的业务日，不从水位补日期。"""
    doc, raw = attribute.definition, word.mention.text
    kind = doc.get("baseType")
    if word.role == "time" and kind == "timestamp":
        zone = session.directory_zone(scope.task.zone)
        day = scope.business_date(zone.key) if zone else None
        proposal = ClockProposal(word.mention.start, raw, attribute.ref.ref.partition(".")[2])
        clock = _clock(scope.task.question, proposal)
        instant = local_instant(date.fromisoformat(day), clock, zone) if clock and day else None
        if instant is None or _value(kind, instant.isoformat()) is None:
            return "invalid_clock"
        return FilterTerm(word, label, attribute, instant.isoformat())

    if word.role == "quantity" and kind in ("integer", "decimal"):
        match = _QUANTITY.fullmatch(raw)
        if not match or _QUALIFIER.search(match[2]):
            return "unsupported"
        if unit is None and doc.get("unit") != match[2]:
            return "missing_unit"
        value = match[1] if kind == "decimal" else key_value(kind, match[1])
        if value is not None:
            return FilterTerm(word, label, attribute, value, unit, match[2])

    # 原话有列名和等值符号，独立的单位名称可以是字符串原值。不能把带数值的量改判成文字。
    literal = word.role == "reference" or (
        word.role == "quantity" and kind == "string" and not _QUANTITY.fullmatch(raw)
    )
    if (
        literal and kind in ("string", "integer")
        and unit is None and "unit" not in doc and _TEXT.fullmatch(raw) and not _QUALIFIER.search(raw)
    ):
        value = key_value(kind, raw)
        if value is not None:
            return FilterTerm(word, label, attribute, value)
    return "unsupported"


def _named(row: dict, mention: Mention) -> bool:
    """引用必须明确命中当前发布的名称或别名，说明片段和内部标识不能纠正用户的指代。"""
    return any(
        normalized(name) == normalized(mention.text)
        for name in (row.get("name"), *row.get("aliases", ())) if name
    )


def _destination(
    session: DefinitionSession, words: _CheckedWords, owner: CatalogRef, mention: Mention,
) -> tuple[CatalogRef, CatalogRef] | GoalIntake:
    """核对明示的终点类型或关系。先保留所有同端点解释，不能按可查方向排除竞争。"""
    rows, stop = words.rows, words.stopped
    if "linkType" not in words.kinds:
        return stop("not_authorized")
    matches = _matches(session, rows, mention)
    if matches.reason not in ("bound", "no_match"):
        return stop(matches.reason, mention)
    targets = {ref.ref for ref in matches.refs if _named(rows[ref], mention)}
    for ref, row in rows.items():
        if ref.kind != "linkType" or not usable(row.get("status"), session.allow_trial):
            continue
        for side, peer in (("from", "to"), ("to", "from")):
            if row.get(side) == owner.ref and (
                _named(row, mention) or _named(row.get("ends", {}).get(side, {}), mention)
            ):
                targets.add(row.get(peer))
    if len(targets) != 1:
        return stop("clarify" if targets else "no_match", mention)
    target = next((ref for ref in rows if ref.kind == "objectType" and ref.ref in targets), None)
    if not target or target == owner:
        return stop("unsupported", mention)
    links = session._link_rows(owner, target)
    if isinstance(links, str):
        return stop(links, mention)
    if len(links.items) != 1:
        return stop("clarify" if links.items else "no_match", mention)
    (link, _), = links.items
    return target, link


async def issue_filtered(
    session: DefinitionSession, words: _CheckedWords, scope: FilterScope | None,
) -> GoalIntake | None:
    """目录先核清一组等值条件。仅辨认结构时不提供筛选许可，不能据此签发读取。"""
    intake, rows, stopped = words.intake, words.rows, words.stopped
    question, terms = intake.question, intake.mentions
    focuses = [t for t in terms if t.role == "focus"]
    if len(focuses) != 1 or len(terms) < 3:
        return None
    focus, = focuses
    if scope is not None and (type(scope) is not FilterScope or not scope.valid(session.view, intake.observed_at)):
        return stopped("invalid_scope")

    # 先按邻接等值表达式找出值。其余指代只有在类型、条件归属及目标均核清时才可作对象。
    properties = {ref.ref: ref for ref in rows if ref.kind == "property"}
    names = {
        name for ref in properties.values()
        for name in (rows[ref].get("name"), *rows[ref].get("aliases", ())) if name
    }
    objects, values = [], []
    covered = [focus.mention]
    for i, word in enumerate(terms):
        if word is focus:
            continue
        before = terms[i - 1].end if i else 0
        label = _label(question[before:word.mention.start], before, names)
        if label is not None:
            values.append((word, label))
            covered.append(Mention(label.start, question[label.start:word.end]))
        elif word.role in ("subject", "reference"):
            objects.append(word)
            covered.append(word.mention)
        else:
            return stopped("unsupported", word.mention)
    if not values or not 1 <= len(objects) <= 2:
        return stopped("unsupported")
    subject = objects[0]
    matches = _matches(session, rows, subject.mention)
    if matches.reason != "bound":
        return stopped(matches.reason, subject.mention)
    owner, = matches.refs
    if subject.role != "subject" and not _named(rows[owner], subject.mention):
        return stopped("unsupported", subject.mention)
    destination, relation, other = owner, None, None
    if len(objects) == 2:
        # 不能把终点限定误施加到起点。两端之间只允许明确所指，所有筛选都须落在起点一侧。
        other = objects[1].mention
        gap = question[subject.end:other.start]
        if not _ASSOCIATION.fullmatch(gap) or any(word.end > subject.mention.start for word, _ in values):
            return stopped("unsupported", other)
        covered.append(Mention(subject.end, gap))
        pair = _destination(session, words, owner, other)
        if isinstance(pair, GoalIntake):
            return pair
        destination, relation = pair
        labels = (rows[owner].get("name"), rows[destination].get("name"))
        if not all(isinstance(name, str) and name.strip() for name in labels):
            return stopped("incomplete")
    primary = _primary(rows[owner], properties)
    target_key = _primary(rows[destination], properties)
    if not primary or not target_key:
        return stopped("missing_key", subject.mention)
    matches = _matches(session, rows, focus.mention, destination)
    if matches.reason != "bound":
        return stopped(matches.reason, focus.mention)
    target, = matches.refs
    if any(
        ref.kind == "function" and row.get("category") == "rule" and _named(row, focus.mention)
        and usable(row.get("status"), session.allow_trial) for ref, row in rows.items()
    ):
        return stopped("clarify", focus.mention)
    used = {target}
    conditions = []
    for word, label in values:
        matches = _matches(session, rows, label, owner)
        if matches.reason != "bound":
            return stopped(matches.reason, label)
        ref, = matches.refs
        if ref == primary or ref in used:
            return stopped("unsupported", label)
        used.add(ref)
        conditions.append((word, label, ref))
    end = len(question.rstrip().rstrip("？?！!。"))
    if gaps := _uncovered(question, 0, end, covered, _CONNECTORS):
        return stopped("unsupported", *gaps)
    if scope is None:
        # 已明确要按条件查值，但这种读法不能把应用的完整范围交给平台。不得改写后换路。
        return stopped("unscoped")

    # 同一单位列可能同时支持所求值和条件量值。按目录序取一次详情，按原话顺序合并选列。
    units = {
        ref: unit for ref in used
        if (unit := _unit_ref(session, rows, properties, destination if ref == target else owner, ref))
    }
    # 条件量值已经限定了它的单位。显式再筛这一列，或把这一列当作所求，都会重复使用已知条件。
    if any(units.get(ref) in used for _, _, ref in conditions):
        return stopped("unsupported", focus.mention)
    needed = used | {owner, primary, destination, target_key, *units.values()}
    if relation:
        needed.add(relation)
    originals = await _property_details(session, words, tuple(r for r in rows if r in needed), units)
    if isinstance(originals, GoalIntake):
        return originals
    obj = ObjectType(originals[owner], originals[primary])
    end_obj = ObjectType(originals[destination], originals[target_key])
    selected = _value_columns(end_obj, originals[target], originals.get(units.get(target)))
    if not selected:
        return stopped("missing_unit")
    # 直接可取的属性与条件共用一次查询，关联属性必须等完整定位之后再取。
    target_columns = selected if relation else ()
    columns = {} if relation else {item.ref: item for item in selected}
    for _, _, ref in conditions:
        selected = _value_columns(obj, originals[ref], originals.get(units.get(ref)))
        if not selected:
            return stopped("missing_unit")
        columns.update((item.ref, item) for item in selected)
    checked, where = [], []
    for word, label, ref in conditions:
        field = originals[ref]
        term = _term(session, scope, word, label, field, originals.get(units.get(ref)))
        if isinstance(term, str):
            return stopped(term, word.mention)
        checked.append(term)
        # 同行单位不明的行也可能符合，单独按数字筛会漏掉它。时间还需要等值精度保证。
        if (
            field.definition.get("filterable") is True and term.unit_property is None
            and (word.role != "time" or scope.timestamp_eq)
        ):
            where.append(Condition(field, "eq", term.value))
    if not where:
        return stopped("no_filter")
    step = None
    try:
        key_type(session.access, obj)
        _projection(session.access, obj, tuple(columns.values()))
        _filters(session.access, obj, where)
        if relation:
            link = originals[relation]
            ends = link_ends(link.definition, owner.ref, destination.ref, None)
            if not ends or len(ends) != 1:
                return stopped("invalid_link")
            grains = (rows[owner].get("grain"), rows[destination].get("grain"))
            if not all(isinstance(grain, str) and grain.strip() for grain in grains):
                return stopped("missing_grain")
            step = LinkStep(end_obj, link, *ends[0], session.allow_trial)
            key_type(session.access, end_obj)
            _projection(session.access, end_obj, target_columns)
            # 一对多只能从多端沿外键指向一端。不得因一次响应恰有一行就赋予单值语义。
            cardinality = _link(session.access, obj, step)
            if cardinality != "one-to-one" and not (cardinality == "one-to-many" and step.direction == "reverse"):
                return stopped("unsupported")
    except ReadFailure as error:
        return stopped(error.stop)

    def current(item: GoalIntake) -> bool:
        return (
            item is issued and not words.check() and scope.valid(session.view, intake.observed_at)
            and not _consistent(session, rows, originals)
        )

    goal = FilteredGoal(
        subject, focus, scope, obj, originals[target], originals.get(units.get(target)),
        tuple(columns.values()), tuple(where), tuple(checked), step, target_columns, other,
    )
    issued = replace(intake, reason="bound", _goals=(goal,), _check=current)
    return issued
