"""在未改写的原话中按出现序号核实整批字符位置。"""

from collections.abc import Iterable

from ontology_agent.domain.grounding import Mention

from .ontology_retrieval import valid_mention


def resolve_mentions(
    question: str, fragments: Iterable[tuple[str, int | None]],
) -> tuple[Mention, ...] | str:
    """按已核实格式的原词和正整数序号整批回查。缺省序号时必须能唯一定位。"""
    positions = {}
    for text, occurrence in fragments:
        start = -1
        for _ in range(1 if occurrence is None else occurrence):
            # 只推进一个字符，才能找出“甲甲甲”里从第二个字开始的“甲甲”。
            start = question.find(text, start + 1)
            if start < 0:
                return "invalid_mention"
        mention = Mention(start, text)
        if not valid_mention(question, mention) or mention in positions:
            return "invalid_mention"
        if occurrence is None and question.find(text, start + 1) >= 0:
            return "ambiguous_mention"
        positions[mention] = None
    return tuple(positions)
