"""用原问与完整目录核对指向同一判断的备选起点。能按短号查询不代表用户已选定该类型。"""

from dataclasses import dataclass, replace

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import link_ends
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .first_lookup import FirstLookup
from .goal_intake import _primary
from .local_goals import ProposedGoal
from .meaning_candidates import _overlaps
from .name_proposal import NameBasis
from .proposed_scope import ProposedPhrase, _labels, _simple
from .shared_scope import oriented_path


@dataclass(frozen=True, repr=False)
class OriginChoice:
    """保留整份提议及竞争起点、关系和主键。只用于本轮核准题干，不能直接授权读取。"""

    proposal: NameBasis
    alternatives: tuple[tuple[CatalogRef, CatalogRef, CatalogRef], ...]


def _candidates(
    goal: ProposedGoal, owner: CatalogRef, rows: dict[CatalogRef, dict], keys: dict[str, CatalogRef],
) -> tuple[set[CatalogRef], bool] | str:
    """返回备选起点及泛称是否待确认。模型省略提示时仍要核对完整目录的编号声明。"""
    subjects = [p for p in goal.support if p.role == "subject"]
    if len(subjects) > 1 or len(goal.support) != 1 + len(subjects):
        return "verdict_conditions"
    types = {r: row for r, row in rows.items() if r.kind == "objectType" and r != owner}
    proposed = {p.start for p in goal.paths}
    identifiers = {}
    for r in types:
        for declaration, field in (("primaryKey", "property"), ("scopedIdentifier", "code")):
            doc = rows[r].get(declaration)
            name = doc.get(field) if isinstance(doc, dict) else None
            column = keys.get(name) if isinstance(name, str) else None
            if column and rows[column].get("objectType") == r.ref:
                identifiers[DefinitionRef(*column)] = DefinitionRef(*r)
    supported = proposed
    for phrase in goal.support:
        refs = phrase.candidates
        if phrase.role == "reference":
            # 编号既可以提议所属类型，也可以直接提议本次声明的编号列。
            refs = frozenset(identifiers.get(r, r) for r in refs)
        if not refs <= proposed:
            return "verdict_conditions"
        if refs:
            supported = supported & refs
    if not supported:
        return "verdict_conditions"
    candidates = {r for r in types if DefinitionRef(*r) in proposed}
    scoped = {r for r in types if "scopedIdentifier" in rows[r]}
    if not subjects:
        # 只给编号时，另一项独立声明的同类短号也可能符合。普通可达类型没有这份依据。
        return candidates | scoped, False
    mention = subjects[0].mention
    word = normalized(mention.text)
    exact = {r for r in types if word in _labels(rows[r])}
    if exact:
        # 明确的正式名称或别名能排除不符的提议，不能排除另一项同名定义。
        return (exact, False) if any(DefinitionRef(*r) in supported for r in exact) else "verdict_conditions"
    if not _simple(word):
        return "verdict_conditions"
    # 指代中夹着的类型词也可能命中未装进模型小表的类型。无原词或提议依据的旁路不参与。
    hits = _overlaps(mention, types)
    if isinstance(hits, str):
        return hits
    confirm = not subjects[0].candidates
    if confirm and not candidates.intersection(hits):
        # 短指代没有独立类型依据时，只能请用户核对。不能把另一类型或判断主体解释为起点。
        if hits or not word.startswith(("这", "那", "该")) or any(n in word for n in _labels(rows[owner])):
            return "verdict_conditions"
    if confirm:
        candidates |= scoped
    # 列名中包含同一段类型名很常见。只有完整同名或另有一段独立含义，才不能当作单纯泛称。
    outside = {
        r: row for r, row in rows.items() if r.kind in ("property", "function", "query")
        and DefinitionRef(*r) != goal.target.function
    }
    other = _overlaps(mention, outside)
    if isinstance(other, str):
        return other
    covered = {h for r in candidates for h in hits.get(r, ())}
    if any(word in _labels(row) for row in outside.values()) or any(
        not any(t.start <= h.start and h.start + h.length <= t.start + t.length for t in covered)
        for group in other.values() for h in group
    ):
        return "verdict_conditions"
    return candidates | hits.keys(), confirm


def origin_paths(
    session: FirstLookup, basis: NameBasis, owner: CatalogRef, rows: dict[CatalogRef, dict],
    *, pronoun: Mention | None = None,
) -> tuple[CatalogRef, CatalogRef, OriginChoice | None] | str:
    """仅一个编号和至多一处类型词可把多条路径解释为备选。逐对核实方向，不能任选同级关系。"""
    goal, = basis.goals
    if pronoun:
        # 漏标和显式无候选指代共用同一排歧逻辑。确认和回查继续持有未改动的提议。
        goal = replace(goal, support=(*goal.support, ProposedPhrase(pronoun, "subject", frozenset())))
    if len(goal.paths) == 1:
        # 编号定位后沿同一关系查判断记录。多条不同角色的路不能各自翻转成备选起点。
        stable = {DefinitionRef(*r): row for r, row in rows.items()}
        path = oriented_path(goal.paths[0], owner.ref, stable, to_owner=True)
        if not path:
            return "origin_relation"
        goal = replace(goal, paths=(path,))
    if any(len(path.steps) != 1 or path.end != DefinitionRef(*owner) for path in goal.paths):
        return "origin_relation"
    steps = {path.start: path.steps[0] for path in goal.paths}
    if len(steps) != len(goal.paths):
        return "origin_relation"
    keys = {r.ref: r for r in rows if r.kind == "property"}
    origins = _candidates(goal, owner, rows, keys)
    if isinstance(origins, str):
        return origins
    candidates, confirm = origins
    paths = {}
    for start in candidates:
        links = session._link_rows(start, owner)
        if isinstance(links, str):
            return links
        step = steps.get(DefinitionRef(*start))
        if not links.items and not step:
            continue
        if len(links.items) != 1:
            return "origin_relation"
        (edge, row), = links.items
        ends = link_ends(row, start.ref, owner.ref, None)
        if not ends:
            return "origin_relation"
        direction, _ = ends[0]
        if step and (step.direction, step.relation) != (direction, DefinitionRef(*edge)):
            return "origin_relation"
        paths[start] = edge

    if len(paths) > session.max_candidates:
        return "limit"
    scoped = [r for r in paths if "scopedIdentifier" in rows[r]]
    if len(scoped) != 1 or DefinitionRef(*scoped[0]) not in steps:
        return "origin_ambiguous" if scoped else "origin_identifier"
    start, = scoped
    edge = paths.pop(start)
    if not paths and not confirm:
        return start, edge, None
    alternatives = []
    for other, link in sorted(paths.items()):
        key = _primary(rows[other], keys)
        if not key or rows[key].get("objectType") != other.ref or rows[key].get("baseType") not in ("string", "integer"):
            return "workspace_definitions"
        alternatives.append((other, link, key))
    return start, edge, OriginChoice(basis, tuple(alternatives))
