"""让原值、口径和可用于定位主体的列一起入表。只在本地判断归属，不投影资格或计算定义。"""

from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import CatalogRef, MeasureItem
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .local_names import LocalRef, OutputRef, _Entry, _anchors, _entries, _select
from .path_names import directed_edges, path_anchors, path_context, single_valued

if TYPE_CHECKING:
    from .local_goals import ProposedGoal
    from .proposed_scope import ProposedPhrase


def _upstream(edge: dict, subject: str) -> str | None:
    """沿主体可查方向到达单值一端。不能根据样例行数把向下的一对多当作单值。"""
    directions = edge.get("queryable")
    if not isinstance(directions, list) or not set(directions) <= {"forward", "reverse"}:
        return None
    source, target = edge["from"], edge["to"]
    if source == target:
        return None
    if target == subject and "reverse" in directions and single_valued(edge, "reverse"):
        return source
    if source == subject and "forward" in directions and single_valued(edge, "forward"):
        return target
    return None


def _column_role(row: dict, measure: dict, upstream: str | None) -> str | None:
    """只用已声明的基准、可筛时间和能辅助定位的列。基准与单位可以都不可筛。"""
    owner = row["objectType"]
    if owner == upstream:
        if row.get("role") == "name" and (row.get("searchable") is True or row.get("filterable") is True):
            return "reference"
    elif owner == measure["subject"]:
        baseline = measure.get("baseline", {})
        if row["id"] in (baseline.get("quantity"), baseline.get("unit")):
            return "quantity"
        if row.get("baseType") in ("timestamp", "date") and row.get("filterable") is True:
            return "time"
        if row.get("searchable") is True:
            return "reference"
    return None


def _text_column(row: dict, *, upstream: bool) -> bool:
    """本端按可检索文本查分类，上游只用声明为名称的列。展示列不能自动成为筛选依据。"""
    return row.get("baseType") == "string" and (
        row.get("role") == "name" and (row.get("searchable") is True or row.get("filterable") is True)
        if upstream else row.get("searchable") is True
    )


def _value_group(
    question, entries, columns, edges, amounts, terminals, requested,
) -> tuple[set[DefinitionRef], set[DefinitionRef]]:
    """在类型名之间独立核对命中。长口径名不能挤掉局部命中的类型，也不能从隐含单位反向扩展。"""
    labels = defaultdict(set)
    for ref, entry in entries.items():
        if entry.kind == "objectType":
            for text in (entry.name, *entry.aliases):
                if term := normalized(text):
                    labels[term].add(ref)
    # 仅由比较路径点名的终点不展开整批属性。显式提到的量仍须和它的单位一起保留。
    named = _anchors(question, labels, require_word=True, prefer_exact=bool(terminals)) - terminals
    # v7 只提到量值而没有说出主体时，也要让两处简称能分别落到本端和上游。
    # 仅由量值补入的主体不再展开它名下的所有其它量值。
    group, optional = set(), set()
    for owner in named | {entries[r].parents[0] for r in requested}:
        scope = group if owner in named else optional
        scope.add(owner)
        own = columns[owner.ref]
        for ref, row in own:
            if _text_column(row, upstream=False):
                scope.add(ref)
            if ref in requested or owner in named and ref in amounts:
                group.add(ref)
                group.update(r for r, _ in own if r.ref == row.get("unitProperty"))
        for ref, edge in edges.items():
            if target := _upstream(edge, owner.ref):
                names = {r for r, row in columns[target] if _text_column(row, upstream=True)}
                if names:
                    scope.update(names)
                    scope.add(ref)
    return group, optional


def _projections(
    question, entries, columns, edges, paths,
) -> Iterator[tuple[set[LocalRef] | None, set[DefinitionRef]]]:
    """在本次目录里试装。每组依据各自重算路径，最后才整体略去仅因量值补入的定位列。"""
    amounts = {
        ref for own in columns.values() for ref, row in own
        if row.get("role") in ("quantity", "amount") or "unitProperty" in row or "unit" in row
    }
    choices = path_anchors(question, entries, amounts) if paths else (None,)
    fallback = None
    for anchors in choices:
        if anchors is not None and not anchors:
            yield anchors, set()
            return
        extra, terminals = path_context(anchors, entries, edges, columns) if anchors else (set(), set())
        requested = amounts.intersection(anchors or ())
        values, optional = _value_group(question, entries, columns, edges, amounts, terminals, requested)
        required = values | extra
        fallback = (anchors, required) if optional - required else None
        yield anchors, required | optional
    if fallback:
        yield fallback


def _measure_entries(
    rows: dict[CatalogRef, dict], kinds: tuple[str, ...], items: tuple[MeasureItem, ...], *, paths: bool,
):
    """复用已签发的口径及其定位列。旧版不派生新结果名，方向按本次所选协议处理。"""
    entries = _entries(rows, tuple(k for k in kinds if k != "query"))
    by_key = {ref.key: DefinitionRef(*ref) for ref in rows}
    edges, columns = {}, defaultdict(list)
    for ref, row in rows.items():
        stable = by_key[ref.key]
        if stable not in entries:
            continue
        if ref.kind == "linkType":
            edges[stable] = row
        if ref.kind == "property":
            columns[row["objectType"]].append((stable, row))
    if paths:
        edges = directed_edges(entries, edges)
    groups = {}
    for item in items:
        ref, measure = DefinitionRef(*item.ref), item.definition["measure"]
        subject = measure["subject"]
        owner = by_key["objectType", subject]
        if owner not in entries or any(d not in rows for d in item.requires):
            raise ValueError("incomplete")
        entries[ref] = _Entry(ref, "measure", measure["name"], tuple(measure.get("aliases", ())), (owner,))
        group = groups[ref] = {r for r, row in columns[subject] if _column_role(row, measure, None)}
        if baseline := measure.get("baseline"):
            # 基准有声明却缺一列时不能把缺列伪装成未声明基准。
            if any(by_key["property", baseline[k]] not in group for k in ("quantity", "unit")):
                raise ValueError("incomplete")
        for edge, row in edges.items():
            if upstream := _upstream(row, subject):
                names = {r for r, col in columns[upstream] if _column_role(col, measure, upstream)}
                if names:
                    group.update(names)
                    group.add(edge)
    if not entries:
        raise ValueError("incomplete")
    omitted = any(DefinitionRef(*r) not in entries for r in rows) or (
        sum(len(row.get("outputs", {})) for r, row in rows.items() if r.kind == "function")
        != sum(isinstance(r, OutputRef) for r in entries)
    )
    return entries, columns, edges, groups, omitted


def project_measures(
    question: str, rows: dict[CatalogRef, dict], kinds: tuple[str, ...], items: tuple[MeasureItem, ...],
    max_names: int, max_bytes: int, *, partial: bool, paths: bool = False,
) -> tuple[str, tuple[LocalRef, ...]] | str:
    """一项口径占一个临时号，本地对应带版本的原查询。没有口径的查询不能借名称成为核量目标。"""
    if any(type(n) is not int or n < 1 for n in (max_names, max_bytes)):
        return "limit"
    try:
        if paths:
            max_names, max_bytes = min(max_names, 16), min(max_bytes, 4096)
            if len(question.encode()) > max_bytes:
                return "limit"
        entries, columns, edges, groups, omitted = _measure_entries(rows, kinds, items, paths=paths)
        for anchors, values in _projections(question, entries, columns, edges, paths):
            result = _select(
                question, entries, partial or omitted, max_names, max_bytes,
                groups=groups, values=values, anchors=anchors,
            )
            if result != "limit":
                return result
        return "limit"
    except (AttributeError, KeyError, TypeError, ValueError):
        return "incomplete"


def _relation_condition(phrase: ProposedPhrase, relation: DefinitionRef | None) -> bool:
    """只接收单独指向本目标关系的条件。混有其他候选时不能擅自略去列限定。"""
    return relation is not None and phrase.role == "condition" and phrase.candidates == {relation}


def consistent_measure(goal: ProposedGoal, item: MeasureItem, rows: dict[DefinitionRef, dict]) -> bool:
    """关系在核量时解释限定。上游列必须通过目标明确引用的单值关系到达，不能暗补一条边。"""
    measure = item.definition["measure"]
    subject = measure["subject"]
    upstream = None
    if goal.relation:
        edge = rows.get(goal.relation)
        if not edge or goal.relation.kind != "linkType" or not (upstream := _upstream(edge, subject)):
            return False
    for phrase in goal.support:
        if _relation_condition(phrase, goal.relation):
            # 此处只核关系归属。是否确为连接语留给定位时结合整段原话判断。
            continue
        for ref in phrase.candidates:
            if not isinstance(ref, DefinitionRef) or ref not in rows:
                return False
            if ref.kind == "objectType" and phrase.role in ("subject", "reference"):
                if ref.ref not in (subject, upstream):
                    return False
            elif ref.kind == "property" and (role := _column_role(rows[ref], measure, upstream)):
                if phrase.role != role and not (role == "reference" and phrase.role == "condition"):
                    return False
            elif ref != goal.relation or phrase.role != "subject":
                return False
    return True
