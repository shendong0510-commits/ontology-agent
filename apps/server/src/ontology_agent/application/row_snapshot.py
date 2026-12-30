"""把同一快照上的独立原值所求编译成一次投影。起点、上游和同行单位仍使用原有签发。"""

import re
from dataclasses import replace

from ontology_agent.adapters.models.protocol import ELIGIBLE_VERSIONS, NARROW_VERSIONS, SEMANTIC_VERSIONS, V35
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable, valid_mention
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .fact_paths import directed_steps, hinted_steps, unique_step
from .first_lookup import FirstLookup
from .goal_intake import _IDENTIFIER, _uncovered, _unit_ref, _value_columns, leading_phrase
from .local_goals import ProposedPath
from .measure_goals import MeasureWords
from .measure_plan import _NOW, _literal, _one
from .name_proposal import NameBasis
from .object_plan import ValuePolicy, _ASK, _amount_tail, asked_unit, moment, prepare_values
from .path_plan import PathAccess, _end
from .proposed_scope import _labels
from .published_event import EventIntent
from .row_plan import RowField, RowPlan, _CONNECTOR, _field_goals, _JOIN, _relation_words
from .scoped_value import _focus
from .workspace_scope import ScopeGrant


def _source(basis, support, rows, owner, types):
    """先核提议的真实方向。限定来自另一端时，取证还须能从快照端沿原边查到单值名称。"""
    edges = directed_steps(rows)
    selected = {g.relation for g in basis.goals if g.relation}
    other = set()
    for hop in hinted_steps(basis.paths, edges):
        if owner not in (hop.start, hop.end):
            raise QuantityGap("invalid_link")
        selected.add(hop.relation)
        other.update((hop.start, hop.end))
    for part in support:
        for r in part.candidates:
            if r.kind == "property":
                other.add(types[rows[r]["objectType"]])
            elif r.kind == "objectType":
                other.add(r)
    other.discard(owner)
    if not selected and not other:
        return None
    if not other:
        other = {h.end for h in edges if h.relation in selected and h.start == owner}
    hop = unique_step(owner, _one(list(other)), edges, owner_rows=rows)
    if selected and selected != {hop.relation}:
        raise QuantityGap("invalid_link")
    return ProposedPath(owner, (hop,), inferred=not selected)


def _column_focus(goal, doc):
    """问量后可能接单位和列名简称。只分离与正式列名唯一对齐的后缀，单位仍逐行核对。"""
    word = goal.focus.mention
    tail = _amount_tail(word)
    if not tail or normalized(tail) in _labels(doc) or not (doc.get("unitProperty") or doc.get("unit")):
        return goal
    parts = [i for i in range(len(tail) - 1)
             if any(name.startswith(normalized(tail[i:])) for name in _labels(doc))]
    if not parts:
        return goal
    short = tail[_one(parts):]
    text = word.text[:word.text.rindex(short)].rstrip()
    return replace(goal, focus=replace(goal.focus, mention=replace(word, text=text)))


def _spoken_column(question, goal, spans, rows):
    """所求从问词起引时，前面的短动作仍要随同一列核对。独立限制或另一列不能作动作。"""
    focus = goal.focus.mention
    # 问量和单位有自己的连续边界，前移会让 asked_unit 读不到原本指定的单位。
    if _ASK.match(focus.text):
        return goal
    before = leading_phrase(question, focus, spans, _JOIN)
    if not before:
        return goal
    raw = normalized(before.text)
    short = raw[_JOIN.match(raw).end():]
    if _IDENTIFIER.fullmatch(short) or _CONNECTOR.search(short) or not _literal(short, linked=True, name=False):
        raise QuantityGap("unsupported")
    _relation_words(raw, rows, {})
    word = Mention(before.start, question[before.start:focus.start + len(focus.text)])
    return replace(goal, focus=replace(goal.focus, mention=word))


def unit_roles(version):
    """旧版只认显式量纲，第三十六版起还可把问量单位单列成条件。"""
    return ("quantity", "condition") if version in SEMANTIC_VERSIONS else ("quantity",)


def column_units(question, targets, support, rows, *, version=V35):
    """单位只随声明它的那一列。纠正和读前核验共用原位问量词、单位列与量值列的对应。"""
    units = {}
    for part in support:
        if part.role not in unit_roles(version):
            continue
        word = part.mention
        # 单位列可以与量值分开提议，但不能据此把一笔报数或单位等值条件当成问量。
        before = question[:word.start].rstrip()
        ask = next((m for m in _ASK.finditer(before) if m.end() == len(before)), None)
        if part.role == "condition":
            # 其余条件仍留在范围中。只有指向本组所问量值的单位列，才可脱离共同筛选。
            if not ask or len(part.candidates) != 1:
                continue
            hint, = part.candidates
            if type(hint) is not DefinitionRef or not any(rows[r].get("unitProperty") == hint.ref for r in targets):
                continue
        unit = _one(list(part.candidates))
        if not ask or unit not in rows or unit.kind != "property" or not valid_mention(question, word):
            raise QuantityGap("unsupported")
        target = _one([r for r in targets if rows[r].get("unitProperty") == unit.ref
                       and rows[r]["objectType"] == rows[unit]["objectType"]
                       and rows[r].get("baseType") in ("decimal", "integer")])
        fragment = Mention(ask.start(), question[ask.start():word.start + len(word.text)])
        if asked_unit(fragment, rows[target]) != word.text or target in units:
            raise QuantityGap("unsupported")
        units[target] = part
    return units


async def prepare_row_snapshot(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, scope: ScopeGrant,
    access: DeliveryAccess, policy: ValuePolicy,
) -> RowPlan | str:
    """按完整声明核准各列。只在范围相同或一项明确沿用另一项范围时，共用一次原值定位。"""
    if stop := words.check():
        return stop
    if not scope or not scope.same_terms(intent) or not policy:
        return "not_authorized"
    rows = {DefinitionRef(*r): d for r, d in words.rows.items() if usable(d.get("status"), session.allow_trial)}
    refs = {DefinitionRef(*r): r for r in words.rows if DefinitionRef(*r) in rows}
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    props = {r.ref: r for r in rows if r.kind == "property"}
    question = session.view.question
    try:
        goals = _field_goals(basis, rows)
        owner = _one(list({types[rows[g.target]["objectType"]] for g in goals}))
        if len({g.target for g in goals}) != len(goals) or any(
            g.gap != "none" or g.target not in g.focus.candidates for g in goals
        ):
            return "invalid_proposal"
        supports = tuple(dict.fromkeys(p for g in goals for p in g.support))
        phrases = {*supports, *(g.focus for g in basis.goals)}
        if (set(basis.phrases) != phrases
                or any(not valid_mention(question, p.mention) or p.mention.expansions for p in phrases)):
            return "invalid_proposal"
        times = [p for p in supports if p.role == "time"]
        if times and (len(times) != 1 or times[0].candidates or not re.fullmatch(_NOW, times[0].mention.text)):
            return "invalid_time"
        units = (column_units(question, {g.target for g in goals}, supports, rows, version=basis.version)
                 if basis.version in ELIGIBLE_VERSIONS else {})
        support = tuple(p for p in supports if p.role != "time" and p not in units.values())
        # 同一个范围可以只说明一次。各自给出范围时，不能把一列独有的筛选套到另一列。
        for goal in goals:
            if goal.target in units and units[goal.target] not in goal.support:
                return "clarify"
            limits = set(goal.support).intersection(support)
            if limits and limits != set(support):
                return "clarify"
        path = _source(basis, support, rows, owner, types)

        # 各列都按完整目录排除竞争。共用原值核验器确定范围，口语所求在同一次确认中列出正式字段。
        parts = []
        covered = [p.mention for p in (*times, *units.values())]
        spans = [p.mention for p in phrases]
        for g in goals:
            unit = _unit_ref(session, rows, props, owner, g.target)
            column = _spoken_column(question, g, spans, rows) if basis.version in NARROW_VERSIONS else g
            asked = _focus(words, _column_focus(column, rows[g.target]), owner, rows, refs, PathAccess())
            if column is not g:
                covered.append(column.focus.mention)
            if hint := units.get(g.target):
                if unit not in hint.candidates or asked and asked != hint.mention.text:
                    return "unit_conflict"
                asked = hint.mention.text
            parts.append((g.target, unit, asked))
        selected = tuple(dict.fromkeys(refs[r] for target, unit, _ in parts for r in (target, unit) if r))
        source = replace(goals[0], support=support, paths=(path,) if path else (),
                         relation=path.steps[0].relation if path else None)
        covered.extend(g.focus.mention for g in basis.goals if g.target != source.target)
        base = await prepare_values(
            session, words, replace(basis, goals=(source,)), scope, access, policy, coverage=covered, co_required=selected,
            confirm_name=True,
        )
        if isinstance(base, str):
            return base
        if _uncovered(question, 0, len(question), covered, _JOIN):
            return "unsupported"
        docs = session.details
        fields = tuple(RowField(docs[refs[r]], docs[refs[u]] if u else None, asked) for r, u, asked in parts)
        if not all(_value_columns(base.owner, f.attribute, f.unit_property) for f in fields):
            return "missing_unit"
        # 展示许可不是投影清单。只查所求、同行单位、实际筛选列和快照时刻。
        selection = dict.fromkeys(selected)
        if base.local:
            selection[base.local.column.ref] = None
        columns = tuple(docs[r] for r in selection)
        _projection(session.access, base.owner, columns)
        zone = session.directory_zone(session.view.zone)
        stamp = scope.context[scope.snapshot_for(owner.ref).field]
        label = base.owner.detail.definition["name"]
        names = "、".join(f.attribute.definition["name"] + (f"（{f.requested_unit}）" if f.requested_unit else "")
                         for f in fields)
        terms = [f"{base.plant.definition['name']} {intent.plant}"]
        for limit in (base.local, base.upstream):
            if limit:
                name = limit.column.definition["name"]
                if limit is base.upstream:
                    name = f"{_end(base.link.link.definition, base.link.direction)}的{name}"
                terms.append(f"{name}{'包含' if limit.contains else '等于'}“{limit.value}”")
        clock = f"快照 {moment(stamp, zone)}"
        if base.link:
            clock += f"，关联名称按 {moment(intent.as_of, zone)} 核实"
        prompt = f"逐笔查{label}的{names}吗？\n{'，'.join(terms)}。{clock}。"
        display = tuple(dict.fromkeys((*base.display, *(DefinitionRef(*r) for r in selected))))
        return RowPlan(base.owner, (), columns, "", "", (), {owner.ref: columns}, fields, (),
                       display, label, prompt, basis, base)
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError):
        return "incomplete"
