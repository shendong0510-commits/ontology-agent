"""按可复核的范围与条件筛选对象，只有合格集合能够证明唯一时才绑定。"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from unicodedata import normalize

from ontology_agent.domain.entities import EntityCandidate, EntityLookup, MeasuredValue, RangeCandidate, RangeMatch, RowMatch
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.reading import Scope, Target

from .ontology_retrieval import valid_mention


def bind(candidates: tuple[Target, ...], explicit: str | None, inherited: str | None) -> Target | None:
    """兼容旧样例的预绑定目标。显式选择失效时不得退回旧对象或同名候选。"""
    wanted = explicit if explicit is not None else inherited
    matches = [item for item in candidates if wanted is None or item.ref == wanted]
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class EntityLink:
    """仅 bound 返回对象。澄清引用和核查出处限服务端使用，不能直接对外展示。"""

    reason: Literal[
        "bound", "ambiguous", "invalid_ref", "no_match", "no_index", "similar",
        "incomplete", "unverified", "conflict",
    ]
    candidate: EntityCandidate | None = None
    sources: tuple[str, ...] = ()
    choices: tuple[str, ...] = ()


def _present(*values: str | None) -> bool:
    """空白不能证明标识、出处或条件存在，也不能当成可据以排除候选的值。"""
    return all(isinstance(value, str) and value.strip() for value in values)


def _valid_day(value: str) -> bool:
    """业务日须由受信字段或已核范围提供，不能从编码或别的时间属性推算。"""
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def valid_segment(question: str, word: Mention, separator: str | None) -> bool:
    """只核实提议位置。另一处独立的同词不能证明这里没有截取完整编号。"""
    if not _present(separator) or not valid_mention(question, word):
        return False
    text = word.text
    left = normalize("NFKC", question[:word.start])
    right = normalize("NFKC", question[word.start + len(text):])
    marker = normalize("NFKC", separator)
    return (
        text == text.strip() and marker not in normalize("NFKC", text)
        and not left.endswith(marker) and not right.startswith(marker)
        and not re.search(r"[a-zA-Z\d]\Z", left) and not re.match(r"[a-zA-Z\d]", right)
    )


def _supports(lookup: EntityLookup, question: str, has_predicate: bool, as_of: str | None) -> bool:
    """核对查找前提与检索方式，防止把精确结果当作可枚举的范围。"""
    rule, text = lookup.rule, lookup.text
    proof = lookup.evidence
    if proof is not None or rule.by in ("lookup", "range_segment", "attributes"):
        # 回执只证明本次查找的整组原件，不能改词、换前提或截取一条后再判断唯一。
        if (
            proof is None or proof.rule is not rule or proof.scope != lookup.scope or proof.receipt != lookup.source
            or proof.question != question or (proof.word.text if proof.word else "") != text
            or proof.constraints is not lookup.constraints or proof.candidates is not lookup.candidates
        ):
            return False
        if proof.basis is not None:
            if (
                lookup.kind != "range" or proof.basis.as_of != as_of
                or has_predicate != (proof.basis.time is not None)
            ):
                return False
            if rule.by == "attributes":
                return proof.word is None and proof.basis.identifier is None
            return rule.by == "range_segment" and proof.word is not None and valid_segment(
                question, proof.word, rule.separator,
            )
        return rule.by == "lookup" and lookup.kind == "exact" and proof.word is not None and valid_mention(
            question, proof.word,
        )
    if set(rule.required) != lookup.constraints.keys():
        return False
    if any(not _present(role, value) for role, value in lookup.constraints.items()):
        return False
    if rule.by == "conditions":
        return lookup.kind == "range" and (bool(rule.required) or has_predicate) and not text

    if not _present(text):
        return False
    # 中文可紧邻编号，但不能把原文中的 117 截成 17。
    token = rf"(?<![a-zA-Z\d]){re.escape(text)}(?![a-zA-Z\d])"
    if rule.by == "segment":
        if lookup.kind != "range" or not rule.separator or rule.day_field not in rule.required:
            return False
        if not _valid_day(lookup.constraints[rule.day_field]):
            return False
        # 原话已经给出完整编码时，不允许从中截取末段去绑定另一个同尾对象。
        separator = re.escape(rule.separator)
        token = rf"(?<!{separator}){token}(?!{separator})"
    elif lookup.kind != "exact" or rule.by not in {"name", "code", "alias"}:
        return False
    return re.search(token, question) is not None


def _matches(
    lookup: EntityLookup, item: EntityCandidate,
    predicate: Callable[[EntityCandidate], bool | None] | None,
) -> bool | None:
    """可证伪的条件优先排除。其余记录若仍缺事实，就可能改变唯一性。"""
    rule = lookup.rule
    if rule.by == "lookup":
        # 此组的前提和名称、编码回显已由查找适配器逐项核实。别名只凭该行的精确命中。
        hit = item.match
        if (
            not isinstance(hit, RowMatch) or hit.by not in ("name", "code", "alias")
            or lookup.evidence.by not in (None, hit.by)
        ):
            return None
        return predicate(item) if predicate else True
    if isinstance(item, RangeCandidate):
        if rule.by not in ("range_segment", "attributes") or not isinstance(item.match, RangeMatch):
            return None
        # 每行都须出自整组的原始范围，防止仅从整组依据剥去回看条件后改作计数。
        if item.basis is not lookup.evidence.basis:
            return None
    elif rule.by in ("range_segment", "attributes") or item.match is not None:
        return None
    checks: list[bool | None] = []
    for role, expected in lookup.constraints.items():
        value = item.attributes.get(role)
        if not _present(value) or (role == rule.day_field and not _valid_day(value)):
            checks.append(None)
        elif isinstance(expected, MeasuredValue):
            # 量值和单位是同一项。单位未核实或不同且没有换算依据时，数值不同也不能排除此行。
            unit = expected.fixed_unit
            if expected.unit_field:
                unit = item.match.properties.get(expected.unit_field.partition(".")[2])
            checks.append(Decimal(value) == expected.amount if unit == expected.unit else None)
        else:
            checks.append(value == expected)
    if rule.by not in ("conditions", "attributes"):
        if not _present(item.value):
            checks.append(None)
        elif rule.by in ("segment", "range_segment"):
            _, separator, last = item.value.rpartition(rule.separator)
            checks.append(bool(separator) and last == lookup.text)
        else:
            checks.append(item.value == lookup.text)
    if predicate is not None and False not in checks:
        checks.append(predicate(item))
    if False in checks:
        return False
    return None if None in checks else True


def link_entity(
    lookup: EntityLookup, *, scope: Scope, question: str, explicit: str | None = None,
    inherited: str | None = None, predicate: Callable[[EntityCandidate], bool | None] | None = None,
    as_of: str | None = None,
) -> EntityLink:
    """先验证来源并叠加筛选，再核对当前选择或已复核指代。额外条件缺值时须返回 None。"""
    rule = lookup.rule
    if lookup.scope != scope or not _present(
        scope.access, scope.release, scope.snapshot, rule.object_type, rule.source, lookup.source,
    ):
        return EntityLink("unverified")
    sources = (rule.source, lookup.source)
    if lookup.kind in {"similar", "no_index"}:
        return EntityLink(lookup.kind, sources=sources)
    if lookup.coverage != "complete":
        return EntityLink("incomplete", sources=sources)
    if not _supports(lookup, question, predicate is not None, as_of):
        return EntityLink("unverified", sources=sources)

    seen: dict[str, EntityCandidate] = {}
    matches: dict[str, EntityCandidate] = {}
    for item in lookup.candidates:
        if not _present(item.object_type, item.source, item.ref):
            return EntityLink("unverified", sources=sources)
        if item.object_type != rule.object_type:
            continue
        # 同一身份的两个版本可能恰好只剩一个通过筛选，必须先查冲突。
        if item.ref in seen:
            if seen[item.ref] != item:
                return EntityLink("conflict", sources=sources)
            continue
        seen[item.ref] = item
        eligible = _matches(lookup, item, predicate)
        if eligible is None:
            return EntityLink("unverified", sources=sources)
        if eligible:
            matches[item.ref] = item

    wanted = explicit if explicit is not None else inherited
    if wanted is not None and wanted not in matches:
        return EntityLink("invalid_ref", sources=sources)
    if not matches:
        return EntityLink("no_match", sources=sources)
    # 仅凭属性定位时，外部带入的引用不能替代本次完整条件的唯一性证明。
    if len(matches) > 1 and (wanted is None or rule.by == "attributes"):
        return EntityLink("ambiguous", sources=sources, choices=tuple(matches))
    selected = matches[wanted] if wanted is not None else next(iter(matches.values()))
    return EntityLink("bound", selected, sources + (selected.source,))
