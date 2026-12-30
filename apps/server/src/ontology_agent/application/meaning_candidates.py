"""在完整目录中比较口语焦点的全部词面依据。候选只供确认，不能替用户选定规则。"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.ontology_retrieval import Overlap, focus_overlaps, normalized
from ontology_agent.agent.grounding.window_rule import applies_at, window_inputs
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .first_lookup import FirstLookup
from .goal_intake import GoalIntake, _CheckedWords
from .semantic_roles import RuleFocus, SemanticValue
from .value_mentions import ValueMention

if TYPE_CHECKING:
    from .name_proposal import NameBasis


type Sources = frozenset[tuple[DefinitionRef, frozenset[Overlap]]]


@dataclass(frozen=True, repr=False)
class MeaningCandidate:
    """跨访问只保留原话、名称依据和已核实的方向。实际规则与范围由运行端另行复核。"""

    subject: str
    reference: str
    target: str
    rule: str
    focus: str
    task_id: str
    revision: str
    authorization: str
    application: str
    ontology: str
    release: int
    zone: str
    trial: bool
    question: str
    observed_at: datetime
    confirmed: tuple[ValueMention, ...]
    terms: tuple[ValueMention, ...]
    sources: Sources
    path: SemanticValue
    names: NameBasis | None = None

    @classmethod
    def capture(
        cls, session: FirstLookup, words: _CheckedWords, focus: RuleFocus, reference: Mention,
        sources: Sources, path: SemanticValue, names: NameBasis | None = None,
    ) -> MeaningCandidate:
        """显示名来自发布定义。原编号及提议焦点须保留用户的写法和位置。"""
        task, access, rows = session.view, session.access, words.rows
        return cls(
            rows[focus.start]["name"], reference.text, rows[focus.target]["name"], rows[focus.rule]["name"],
            focus.mention.text, task.task_id, task.revision, task.authorization, access._application,
            access._ontology, access.release, access.time_zone, session.allow_trial, task.question,
            words.intake.observed_at, words.intake.confirmed, words.intake.mentions, sources, path, names,
        )


# 判断可用普通疑问词，但原值、数量、否定和时间都不能当成无关修饰。
QUESTION = re.compile(r"(?:\s|请问|请|帮我|查询|查下|查|看|一下|的|是否|是|吗|呢|呀|啊|[：:])*+")


def _simple_focus(focus: Mention, hit: Overlap) -> bool:
    """整段原词都将出现在确认中。仅容许短状态，拒绝把附加条件和多项要求藏进焦点。"""
    start = hit.start - focus.start
    if not QUESTION.fullmatch(focus.text[:start]):
        return False
    rest = focus.text[start + hit.length:].strip().removesuffix("了")
    if not rest:
        return True
    # 只保留单字口语状态，不推断其含义。时间、否定、数量或范围标记不能当作状态。
    return (
        len(rest) == 1 and "\u4e00" <= rest <= "\u9fff" and not rest.isnumeric()
        and rest not in "未没否不无非别勿只限每各几多全共总且或和与昨今明前后日天周月年时点分秒"
    )


def _overlaps(focus: Mention, rows: dict[CatalogRef, dict]) -> dict[CatalogRef, frozenset[Overlap]] | str:
    """G19 比较原词的真子段。原词整体包含在更长名称时也只作弱线索，优先保留极大段。"""
    labels = {ref: dict(name=row.get("name") or "", aliases=row.get("aliases", ())) for ref, row in rows.items()}
    matches = focus_overlaps(focus, labels.items())
    if isinstance(matches, str):
        return matches
    word = normalized(focus.text)
    if sum(c.isalnum() for c in word) >= 2:
        for ref, row in labels.items():
            full = {
                Overlap(focus.start, len(focus.text), via, name)
                for via, names in (("name", (row["name"],)), ("alias", row["aliases"]))
                for name in names if word in normalized(name)
            }
            if full:
                origins = {(hit.via, hit.source) for hit in full}
                partial = (hit for hit in matches.get(ref, ()) if (hit.via, hit.source) not in origins)
                matches[ref] = frozenset(full.union(partial))
    return matches


def suggested_rule(
    session: FirstLookup, words: _CheckedWords, focus: Mention,
) -> tuple[CatalogRef, Sources] | GoalIntake | None:
    """先比较全目录，再看一跳路径。不可执行的解释也参与竞争，不能因工具受限而胜出。"""
    rows = {
        ref: row for ref, row in words.rows.items()
        if ref.kind in ("objectType", "property", "function") and usable(row["status"], session.allow_trial)
    }
    matches = _overlaps(focus, rows)
    if isinstance(matches, str):
        return words.stopped(matches, focus)
    if len(matches) > session.max_candidates:
        return words.stopped("limit", focus)
    rules = [ref for ref in matches if ref.kind == "function" and rows[ref].get("category") == "rule"]
    if not rules:
        return None
    if len(rules) != 1 or any(
        normalized(focus.text) == normalized(hit.source) for hits in matches.values() for hit in hits
    ):
        # 完整命中其他口径时，即使是同一条规则的输入，也不能擅自换成判断。
        return words.stopped("clarify", focus)
    rule, = rules
    row = rows[rule]
    if not any(_simple_focus(focus, hit) for hit in matches[rule]):
        return words.stopped("unsupported", focus)
    owner = row.get("objectType")
    if not row.get("name") or not owner or not applies_at(row, words.intake.observed_at):
        return words.stopped("incomplete", focus)
    inputs = window_inputs(row)
    if not inputs:
        return words.stopped("unsupported", focus)
    for ref in matches:
        if ref == rule or ref.kind == "objectType" and ref.ref == owner:
            continue
        if ref.kind == "property" and rows[ref].get("objectType") == owner and ref.ref in inputs.values():
            continue
        return words.stopped("clarify", focus)
    return rule, frozenset((DefinitionRef(*ref), hits) for ref, hits in matches.items())
