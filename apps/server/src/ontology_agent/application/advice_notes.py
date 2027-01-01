"""给实际待办补充已披露的定义摘录和获准的时序列。原文不参与业务判断或建议排序。"""

from dataclasses import replace
from typing import NamedTuple

from ontology_agent.domain.selection import DefinitionRef

from .interactive_outcomes import linked_outcomes
from .interactive_values import AdviceSource, Record


class AdviceNote(NamedTuple):
    """按判断、主体、选中分笔、原件实键及定义版本绑定一处摘录。"""

    source: AdviceSource
    text: str


def disclosed_notes(book, view):
    """只取已送达模型的目录原件。末包刚请求补看的说明尚未披露。"""
    if view is None or not book._notes:
        return {}
    return {book.refs[row["id"]]: row["note"] for row in view.checked()["entries"]
            if row.get("note") and row["note"] == book._notes.get(row["id"])}


def permits_time(report, pair, allow_column) -> bool:
    """核算资格本身不授予明细列的展示权。只接受该对象的附带列或逐列核准。"""
    owner, column = (DefinitionRef(*ref) for ref in pair)
    grant = dict(report.rights).get(owner)
    return bool(grant and column != grant.plant
                and (column in grant.display or allow_column and allow_column(report.access, column) is True))


def bind_advice(report, disclosed, details, *, allow_column=None):
    """签发和回看都从实际建议重建归属。回看只复核原选择，不因后来增加的列权扩大展示。"""
    notes, times = {}, {}
    if not (report.follow_ups or "follow_up" in report.focus) or not (
        disclosed or any(f.breakdown for f in report.facts)
    ):
        return (), ()
    for line in linked_outcomes(report):
        for pair in line.time_fields:
            if pair not in times:
                times[pair] = pair in report.time_fields or permits_time(report, pair, allow_column)
        if not line.note_source:
            continue
        owner, ref = line.note_source.origin[0], line.note_source.definition
        detail = details.get(ref)
        excerpt = disclosed.get(ref)
        if not detail or detail.ref != ref or not excerpt or not excerpt.strip():
            continue
        doc = detail.definition
        original = doc.get("description")
        if ref != owner and (ref.kind != "property" or owner not in detail.requires or doc.get("objectType") != owner.ref):
            continue
        if not isinstance(original, str) or excerpt not in original or excerpt.strip() == original.strip():
            continue
        notes[line.note_source] = excerpt
    return tuple(AdviceNote(*item) for item in notes.items()), tuple(pair for pair, allowed in times.items() if allowed)


def explain_advice(report, lines):
    """同一摘录优先写在首个真实预警旁。每笔建议的首条依据都能核对原文。"""
    definitions = {d.ref: d.definition for d in report.definitions}
    notes = dict(report.notes)
    urgent = {source.definition for source in notes if source.late}
    shown = set()
    for line in lines:
        if not (excerpt := notes.get(line.note_source)):
            yield line
            continue
        owner, ref = line.note_source.origin[0], line.note_source.definition
        label = definitions[ref]["name"]
        title = f"{label} · 类型说明" if ref == owner else f"{definitions[owner]['name']} · {label}"
        note = Record(title, (("业务说明", excerpt),), "摘自本次使用的业务定义。", ("note", ref))
        text = line.text
        if ref not in shown and (ref not in urgent or line.note_source.late):
            text += f"「{label}」的业务说明为“{excerpt}”。"
            shown.add(ref)
        yield replace(line, text=text, evidence=(note, *line.evidence))
