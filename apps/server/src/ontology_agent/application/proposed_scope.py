"""在完整可见目录里复核名称提议。只交回可继续核实的关联问题，不给候选签发读数资格。"""

import re
from dataclasses import dataclass

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import link_ends, usable
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.window_rule import applies_at, window_inputs
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .first_lookup import FirstLookup
from .goal_intake import GoalIntake, _CheckedWords, _IDENTIFIER, _uncovered
from .local_names import LocalRef
from .meaning_candidates import QUESTION, _overlaps


@dataclass(frozen=True, repr=False)
class ProposedPhrase:
    """原词用原文位置，候选用发布引用。重开访问时两者都还须复核。"""

    mention: Mention
    role: str
    candidates: frozenset[LocalRef]


@dataclass(frozen=True, repr=False)
class Proposal:
    """定义来自本次目录。subject 和 focus 只表示提议出处，不能作为类型或规则全名的证据。"""

    start: CatalogRef
    target: CatalogRef
    rule: CatalogRef
    subject: Mention
    reference: Mention
    focus: Mention


def _labels(row: dict) -> set[str]:
    return {normalized(s) for s in (row.get("name"), *row.get("aliases", ())) if s}


# 只有短泛称和状态词可保留为尚待确认的口语。时间、比较、否定、并列和独立取值不能并入其中。
_MODIFIER = re.compile(
    r"[未没否不无非别勿只限每各几多全共总且或和与昨今明前后日天周月年午晨夜点分秒比第最哪谁]|"
    r"超过|至少|至多|[早晚大小高低等]于|以[内外上下]|[上下]次|刚才|现在|[早晚]上|何时|时间|时刻|原值|什么"
)


def _simple(quote: str) -> bool:
    text = quote.removeprefix("是否")
    return (
        re.fullmatch(r"[\u4e00-\u9fff]{1,4}了?[吗呢呀啊]?", text) is not None
        and not _MODIFIER.search(text) and not any(c.isnumeric() for c in text)
    )


def _anchors(
    support: dict[ProposedPhrase, set[CatalogRef]], names: dict[CatalogRef, set[str]],
    start: CatalogRef, target: CatalogRef, rule: CatalogRef,
) -> tuple[Mention, Mention] | None:
    """一条建议可以有多处原词依据。另一项没有名称依据的状态不能混进同一判断。"""
    anchors, generic = {}, set()
    for phrase, refs in support.items():
        word = phrase.mention
        if start in refs:
            if refs != {start} or phrase.role == "condition":
                return None
            anchor = start
        elif rule in refs:
            if phrase.role == "subject":
                return None
            anchor = rule
        else:
            # 其他片段须定位活动本身。仅列出同一条规则的某个输入，不足以解释独立条件或原值问题。
            if phrase.role == "condition" or target not in refs:
                return None
            anchor = target
        text = normalized(word.text)
        # 实际输入可与规则共同支持判断，但认出完整列名时须保留独立查值的可能。
        if any(text in labels for r, labels in names.items() if r != anchor):
            return None
        if text not in names[anchor]:
            if anchor in generic or not _simple(text):
                return None
            generic.add(anchor)
        anchors.setdefault(anchor, word)
    if not {start, rule} <= anchors.keys() or not any(refs - {start, rule} for refs in support.values()):
        return None
    return anchors[start], anchors[rule]


def proposed_plan(
    session: FirstLookup, words: _CheckedWords, phrases: tuple[ProposedPhrase, ...],
) -> Proposal | GoalIntake:
    """整组引文须指向同一条可核实的判断路径。先排除独立解释，再由发布核验检查详情和正文。"""
    stop, question = words.stopped, words.intake.question
    if reason := words.check():
        return stop(reason)
    spans = [p.mention for p in phrases]
    end = len(question.rstrip().rstrip("？?！!。"))
    if gaps := _uncovered(question, 0, end, spans, QUESTION):
        return stop("unsupported", *gaps)

    # 只有独立的编号原词可以没有定义候选。不能把第二个编号或限制解释成填充词。
    identifiers = [p for p in phrases if p.role == "reference"]
    if len(identifiers) != 1 or identifiers[0].candidates or not _IDENTIFIER.fullmatch(identifiers[0].mention.text):
        return stop("unsupported", *(p.mention for p in identifiers))
    reference, = identifiers
    rows = {ref: row for ref, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
    current = {DefinitionRef(*ref): ref for ref in rows}
    names = {ref: _labels(row) for ref, row in rows.items()}
    support = {}
    for phrase in phrases:
        if phrase is reference:
            continue
        word, candidates = phrase.mention, phrase.candidates
        if not candidates or phrase.role not in ("subject", "focus", "condition"):
            return stop("unsupported", word)
        if not candidates <= current.keys():
            return stop("stale", word)
        refs = {current[c] for c in candidates}
        if len(refs) > session.max_candidates:
            return stop("limit", word)
        support[phrase] = refs

    proposed = set().union(*support.values())
    rules = [ref for ref in proposed if ref.kind == "function"]
    if len(rules) != 1:
        return stop("clarify" if rules else "no_match", *spans)
    rule, = rules
    doc, observed = rows[rule], words.intake.observed_at
    if doc.get("category") != "rule" or not doc.get("objectType") or not applies_at(doc, observed):
        return stop("incomplete")
    inputs = window_inputs(doc)
    if not inputs:
        return stop("incomplete")
    targets = [r for r in rows if r.kind == "objectType" and r.ref == doc["objectType"]]
    if len(targets) != 1:
        return stop("incomplete")
    target, = targets
    starts = [r for r in proposed if r.kind == "objectType" and r != target]
    if len(starts) != 1:
        return stop("clarify" if starts else "no_match", *spans)
    start, = starts
    if not rows[start].get("scopedIdentifier") or not all(rows[r].get("name") for r in (start, target, rule)):
        return stop("incomplete")

    # 反向可查的另一条关系也会改变解释，不能按工具可用性缩减为唯一。
    links = session._link_rows(start, target)
    if isinstance(links, str):
        return stop(links)
    if len(links.items) > 1:
        return stop("limit" if len(links.items) > session.max_candidates else "clarify", *spans)
    if not links.items:
        return stop("invalid_link")
    (link, row), = links.items
    if not row or not link_ends(row, start.ref, target.ref, None):
        return stop("invalid_link")

    fields = {
        ref for ref, row in rows.items() if ref.kind == "property" and ref.ref in inputs.values()
        and row.get("objectType") == target.ref and row.get("baseType") == "timestamp"
    }
    if len(fields) != len(inputs):
        return stop("incomplete")
    family = {start, target, rule, *fields}
    if not proposed <= family:
        return stop("clarify", *(p.mention for p, refs in support.items() if refs - family))

    # 未被提议的同名项、原话有依据的独立口径，以及同一主体下仍可能适用的其他判断都参与竞争。
    others = {ref: row for ref, row in rows.items() if ref not in family and ref != link}
    labels = set().union(*(names[r] for r in proposed | {target}))
    for ref, row in others.items():
        if labels & names[ref] or (
            ref.kind == "function" and row.get("category") == "rule" and row.get("objectType") == target.ref
            and applies_at(row, observed) is not False
        ):
            return stop("clarify", *spans)
    for phrase in support:
        word = phrase.mention
        overlaps = _overlaps(word, others)
        if isinstance(overlaps, str):
            return stop(overlaps, word)
        if overlaps or any(normalized(word.text) in names[r] for r in others):
            return stop("clarify", word)

    anchors = _anchors(support, {r: names[r] for r in family}, start, target, rule)
    if not anchors:
        return stop("unsupported", *(p.mention for p in support))
    subject, focus = anchors
    return Proposal(start, target, rule, subject, reference.mention, focus)
