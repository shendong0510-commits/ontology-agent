"""核实未解次问能否随主结果确认。不能补写模型依赖、角色、路径或读取权限。"""

import re
from typing import TYPE_CHECKING

from ontology_agent.adapters.models.available import OPEN_VERSIONS
from ontology_agent.adapters.platform import CatalogRef, MeasureItem
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .goal_intake import _uncovered
from .local_goals import ProposedGoal
from .local_names import MeasureResultRef
from .measure_plan import _NOW
from .name_proposal import NameBasis

if TYPE_CHECKING:
    from .bounded_discovery import CheckedChoice


# 只识别询问动作和疑问指代。保留其他实词，避免把否定、另一个范围或点名的角色当成泛问。
_AUXILIARY = re.compile(rf"(?:{_NOW}|请问|应该|该|需要|可以|要|能|去|先|一下|[吗呢呀啊?\s])")
_CONTACT = re.compile(r"(?:联系|对接|跟进|咨询|核对|核实|沟通|询问|找|问)")
_STEP = re.compile(r"(?:进度|进展|状态|(?:到)?哪(?:一?个|一)?(?:步|环节)|下一步)")
_CHECK = re.compile(r"(?:查询?|看看?|检查|核实|核对|跟进|追查|催促?|进行|怎么样|如何|怎样|怎么|到?哪[里儿]|了|的)")


def _purpose(raw: str) -> str | None:
    """只有问联系对象或可查的进展才有解释。孤立的“谁”也可能问的是主项本身。"""
    text = _AUXILIARY.sub("", normalized(raw))
    if text.count("谁") == 1 and _CONTACT.search(text):
        # “我们找谁”里的主语不改变范围。“谁联系我”或“我的进度”则另有对象，不能删去。
        rest = _CONTACT.sub("", re.sub(r"^我们?", "", text))
        if rest in ("谁", "跟谁", "向谁", "由谁", "和谁", "与谁"):
            return "related"
    if _STEP.search(text) and not _CHECK.sub("", _STEP.sub("", text)):
        return "detail"
    return None


def inferred_purpose(basis: NameBasis, goal: ProposedGoal, primary: tuple[ProposedGoal, ...]) -> str | None:
    """调用方先核实唯一主旨。允许次问沿用相同原词的范围，不能接受新增条件或第二个所求的归属。"""
    if (
        basis.version not in OPEN_VERSIONS or basis.combine != "separate" or not primary
        or goal.operation != "unknown" or goal.gap != "missing" or goal.target or goal.intent or goal.depends_on
        or goal.relation or goal.paths or goal.claims or goal.focus.candidates or goal.focus.mention.expansions
        or any(g.gap != "none" or g.focus.mention == goal.focus.mention for g in primary)
        or any(g.operation != "unknown" and g not in primary for g in basis.goals)
    ):
        return None
    shared = {p for g in primary for p in g.support}
    for phrase in goal.support:
        if not any(phrase.mention == p.mention and phrase.role == p.role and phrase.candidates <= p.candidates
                   for p in shared):
            return None
    purpose = _purpose(goal.focus.mention.text)
    if not purpose or any(g.intent == purpose for g in basis.goals):
        return None
    return purpose


def follows_result(
    choice: CheckedChoice, version: str, question: str, visible: dict[CatalogRef, dict], items: tuple[MeasureItem, ...],
) -> bool:
    """只读本次绑定结果。若执行端已有唯一的解释，把原提议交给它核查，不能用此处的副本签发请求。"""
    pending = [g for g in choice.goals if g.operation == "unknown" and not g.intent]
    if len(pending) != 1:
        return False
    follow, = pending
    primary = tuple(g for g in choice.goals if g.operation != "unknown")
    basis = NameBasis(choice.phrases, frozenset(), choice.goals, version, combine=choice.combine)
    if any(g.operation == "judge" for g in primary):
        # 判据与命中集合能否共用一个主旨，沿用后继对正式输入和原文覆盖的核验。此时尚无业务日证明。
        from .successor_goals import directed_steps, successor_goals

        rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
        try:
            return follow in successor_goals(basis, question, rows, directed_steps(rows), today=False).purposes
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
    if len(primary) != 1:
        return False
    target = primary[0].target
    if not isinstance(target, MeasureResultRef) or target.part != "difference":
        return False
    # 差额由本次发布的基准声明核准。进度还需要可跟进的上级，未覆盖的否定和限定不能随问词丢掉。
    from .gap_plan import _JOIN

    purpose = inferred_purpose(basis, follow, primary)
    if not purpose or _uncovered(question, 0, len(question), [p.mention for p in choice.phrases], _JOIN):
        return False
    return purpose == "related" or any(
        DefinitionRef(*item.ref) == target.query and item.definition["measure"].get("parent") for item in items
    )
