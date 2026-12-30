"""为同一会话的追问选择本次可用的主体。只接收复核过的实键、条件和定义引用。"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace

from ontology_agent.domain.selection import DefinitionRef


@dataclass(frozen=True, slots=True, repr=False)
class SessionAnchor[Filter, Output]:
    """实键只供本轮固定成员，条件按原路径排列。repeat 为假时不能据此重新筛选。"""

    owner: DefinitionRef
    keys: tuple[str | int, ...]
    start: DefinitionRef
    via: tuple[DefinitionRef, ...]
    fields: tuple[DefinitionRef, ...]
    where: tuple[Filter, ...]
    definition: DefinitionRef | None
    focus: tuple[DefinitionRef | Output | str, ...]
    repeat: bool


def unambiguous[Filter, Output](
    candidates: Iterable[SessionAnchor[Filter, Output]],
) -> tuple[SessionAnchor[Filter, Output], ...]:
    """同类两批不能靠顺序辨认。只合并路径、条件和实键均相同且口径没有竞争的主事实。"""
    groups = defaultdict(list)
    for item in candidates:
        groups[item.owner].append(item)
    accepted = []
    for group in groups.values():
        paths = {(a.start, a.via, frozenset(a.where), frozenset(a.keys)) for a in group}
        definitions = {a.definition for a in group if a.definition}
        if len(paths) != 1 or len(definitions) > 1:
            continue
        accepted.append(replace(
            group[0], definition=next(iter(definitions), None), repeat=all(a.repeat for a in group),
            fields=tuple(dict.fromkeys(col for a in group for col in a.fields)),
            focus=tuple(dict.fromkeys(ref for a in group for ref in a.focus)),
        ))
    return tuple(accepted)
