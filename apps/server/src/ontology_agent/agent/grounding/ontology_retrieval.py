"""在获准定义内独立找回同名竞争项，区分确切的原词依据和仅用于召回的线索。"""

from collections.abc import Iterable
from dataclasses import dataclass
from unicodedata import normalize

from ontology_agent.domain.grounding import Mention, TermHit


def normalized(text: str) -> str:
    """与平台目录使用同一规范化顺序，原始文本与位置仍用于复核。"""
    return normalize("NFKC", text).strip().casefold()


def valid_mention(question: str, mention: Mention) -> bool:
    """先在未经规范化的原话上验位置，避免把扩展词或错位的片段当成用户原词。"""
    return (
        type(mention.start) is int and mention.start >= 0
        and isinstance(mention.text, str) and question.startswith(mention.text, mention.start)
        and isinstance(mention.expansions, tuple)
        and all(isinstance(term, str) and normalized(term) for term in mention.terms)
    )


def usable(status: str, allow_trial: bool) -> bool:
    """停用项只可供追查，试用许可来自本轮用途。"""
    return status in {"recommended", "active"} or status == "trial" and allow_trial is True


def match_terms(mention: Mention, definition: dict) -> tuple[TermHit, ...]:
    """按平台的名称、别名、API 名优先序匹配，关联两端也各有名称和 API 名。"""
    ends = definition.get("ends", {}).values()
    fields = (
        ("name", (definition["name"], *(end.get("name") for end in ends))),
        ("alias", definition.get("aliases", ())),
        ("apiName", (definition["id"], *(end.get("apiName") for end in ends))),
    )
    names = {}
    for via, values in fields:
        for value in values:
            if value:
                names.setdefault(normalized(value), via)

    description = normalized(definition.get("description", ""))
    hits = []
    for index, term in enumerate(mention.terms):
        word = normalized(term)
        if via := names.get(word):
            hits.append(TermHit(index, via, True))
        elif any(word in name and via != "apiName" for name, via in names.items()):
            hits.append(TermHit(index, "partial", False))
        elif word in description:
            hits.append(TermHit(index, "description", False))
    return tuple(hits)


@dataclass(frozen=True, repr=False)
class Overlap:
    """原话中的绝对位置。保留实际名称或别名，不能用别名在目录中的序号代替出处。"""

    start: int
    length: int
    via: str
    source: str


def focus_overlaps[T](
    focus: Mention, types: Iterable[tuple[T, dict]],
) -> dict[T, frozenset[Overlap]] | str:
    """只用于整词未命中的关联记录类别。按类型和名称出处分别保留极大连续重合。"""
    if focus.expansions:
        return "invalid_mention"
    text = focus.text
    if len(text) > 32:
        return "limit"
    spans = []
    for start in range(len(text)):
        for end in range(len(text), start + 1, -1):
            part = text[start:end]
            if part == text or part[0].isspace() or part[-1].isspace():
                continue
            word = normalized(part)
            if sum(c.isalnum() for c in word) >= 2:
                spans.append((start, end, word))

    found = {}
    for ref, row in types:
        hits = set()
        for via, names in (("name", (row["name"],)), ("alias", row.get("aliases", ()))):
            for source in names:
                name = normalized(source)
                # 起点递增，同起点长段在先。右端未超过此前命中的段必被完整包含。
                right = 0
                for start, end, word in spans:
                    if end > right and word in name:
                        hits.add(Overlap(focus.start + start, end - start, via, source))
                        right = end
        if hits:
            found[ref] = frozenset(hits)
    return found


def interpretation(matches: tuple[tuple[TermHit, ...], ...], *, complete: bool) -> str:
    """只有完整目录能排除其他同名解释。模型、部分命中和扩展词都不证明唯一。"""
    if not complete:
        return "candidates"
    if len(matches) > 1:
        return "ambiguous"
    if any(hit.index == 0 and hit.exact for hit in matches[0]):
        return "bound"
    return "candidates"
