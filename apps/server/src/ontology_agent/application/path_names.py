"""只用可见类型和可查关系补足两步内的连接。比较对象可能被点名，起点和桥接类型却没有原词。"""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace

from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .local_names import LocalRef, _Entry, _anchor_groups, source_ref


def single_valued(row: dict, direction: str) -> bool:
    """只按声明判定单值。可查方向由调用方核实，一对多的反向才指向单个对象。"""
    cardinality = row.get("cardinality")
    return cardinality == "one-to-one" or direction == "reverse" and cardinality == "one-to-many"


def directions(row: dict) -> tuple[tuple[str, str], ...]:
    """只发可查方向对应的显示端名。缺显示名仍能核对方向，不能用 API 名或长说明补上。"""
    allowed = row.get("queryable")
    if type(allowed) is not list or not set(allowed) <= {"forward", "reverse"}:
        return ()
    result = []
    for direction, side in (("forward", "from"), ("reverse", "to")):
        if direction not in allowed:
            continue
        end = row.get("ends", {}).get(side, {})
        name = end.get("name", "")
        if (
            type(name) is not str or not name.isprintable() or len(name) > 64 or name != name.strip()
            or name == end.get("apiName") or name == row.get("id")
        ):
            name = ""
        result.append((direction, name))
    return tuple(result)


def directed_edges(entries: dict[LocalRef, _Entry], edges: dict[DefinitionRef, dict]) -> dict[DefinitionRef, dict]:
    """在为口径和普通读法选组之前去掉不可查关系，免得隐含依赖重新带入它。"""
    available = {}
    for ref, row in edges.items():
        labels = directions(row)
        if not labels:
            del entries[ref]
        else:
            entries[ref] = replace(entries[ref], directions=labels)
            available[ref] = row
    return available


def path_anchors(
    question: str, entries: dict[LocalRef, _Entry], amounts: set[DefinitionRef],
) -> Iterator[set[LocalRef]]:
    """先尝试保留全部命中。超限才按共有片段的归属收缩，不按列数、内码或目录顺序选赢家。"""
    labels = defaultdict(set)
    for ref, entry in entries.items():
        for value in (entry.name, *entry.aliases, *(name for _, name in entry.directions)):
            if label := normalized(value):
                labels[label].add(ref)
    # 逐字说出对象，不等于也说出了所有带该名称的主外键列。真实同名和完整列名照常参与。
    exact, overlaps = _anchor_groups(question, labels, require_word=True, prefer_exact=True)
    full = exact.union(*overlaps)
    yield full
    required, judgments = exact.copy(), set()
    for refs in overlaps:
        owners = set()
        for ref in refs:
            entry = entries[source_ref(ref)]
            owners.update(entry.parents or (entry.ref,))
        if len(owners) < 2:
            required.update(refs)
            continue
        # 共有片段落在可核量的目标或类型上时，先保住这些目标。重复的键、时刻和关系
        # 不再分别作为展开起点。只有判断有依据时，函数和输出同样是必要目标。
        targets = {r for r in refs if entries[r].kind in ("objectType", "measure", "result") or r in amounts}
        outputs = {r for r in refs if entries[r].kind in ("function", "output")}
        required.update(targets or outputs or refs)
        judgments.update(outputs)
    if required == full:
        return
    # 命中主体的简称时，所求可能是该主体上的口径。相关口径同时成组，判断也只整组补入。
    measures = {r for r, e in entries.items() if e.kind == "measure" and e.parents[0] in required}
    previous = full
    for optional in (measures | judgments, measures, set()):
        selection = required | optional
        if selection != previous:
            yield selection
            previous = selection


def path_context(
    hits: set[LocalRef], entries: dict[LocalRef, _Entry], edges: dict[DefinitionRef, dict],
    columns: dict[str, list[tuple[DefinitionRef, dict]]],
) -> tuple[set[DefinitionRef], set[DefinitionRef]]:
    """按本组实际依据重算同源的替代路径。只因起点或桥接需要入表的类型不展开整批属性。"""
    named = {r for r in hits if entries[r].kind == "objectType"}
    targets = set(named)
    for ref in hits:
        if entries[ref].kind in ("property", "function"):
            targets.update(entries[ref].parents)
        elif entries[ref].kind == "output":
            targets.update(entries[entries[ref].parents[0]].parents)

    # 沿可查方向反向索引，先从有词面依据的末端找来源。多值边可以解释明确的关联，
    # 但不能仅凭它推断未在问题中出现的单值比较起点。
    incoming = defaultdict(list)
    for ref, row in edges.items():
        entry = entries[ref]
        for direction, _ in entry.directions:
            a, b = entry.parents if direction == "forward" else entry.parents[::-1]
            if a != b:
                incoming[b].append((a, ref, single_valued(row, direction)))
    extra, roots, endpoints = set(), set(), set()
    for end in targets:
        routes = defaultdict(list)
        for middle, last, single in incoming[end]:
            routes[middle].append(((last,), single))
            for start, first, unique in incoming[middle]:
                if start != end:
                    routes[start].append(((first, last), single and unique))
        for start, choices in routes.items():
            alternatives = sum(unique for _, unique in choices) >= 2
            if start not in named and not alternatives:
                continue
            if alternatives:
                roots.add(start)
                endpoints.add(end)
            for path, unique in choices:
                if unique or start in named:
                    extra.update(path)

    # 只补起点实际发生的可筛时刻。相同端点的其他关系由统一的闭合步骤整组补齐。
    for root in roots:
        extra.update(
            ref for ref, row in columns[root.ref] if row.get("role") == "actualTime"
            and row.get("baseType") in ("date", "timestamp") and row.get("filterable") is True
        )
    return extra, endpoints - roots
