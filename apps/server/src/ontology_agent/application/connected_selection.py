"""按本轮选择和可见目录补看定义。保留相关操作的输出、正式输入和可核实的定位条件。"""

import json
from collections import defaultdict
from itertools import combinations

from ontology_agent.adapters.models import available
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .local_names import LocalRef, MeasureResultRef, _Entry, _anchor_groups, _render, source_ref
from .measure_names import _text_column, _upstream


def function_links(rows, entries, edges, *, declared=None):
    """按聚合声明找来源。提供 declared 时，同时登记本地核对用的函数输入列。"""
    starts = defaultdict(list)
    for ref, row in edges.items():
        a, b = entries[ref].parents
        if a == b:
            continue
        # 端名属于出发侧，反向可查时从 to 端查登记名。
        for direction, _ in entries[ref].directions:
            side, owner, end = ("from", a, b) if direction == "forward" else ("to", b, a)
            name = row.get("ends", {}).get(side, {}).get("apiName")
            if isinstance(name, str) and name.strip():
                starts[owner, name].append((ref, end.ref))

    links = defaultdict(set)
    for key, row in rows.items():
        if key.kind != "function" or (ref := DefinitionRef(*key)) not in entries:
            continue
        owner, = entries[ref].parents
        fields = row.get("inputs")
        if not isinstance(fields, dict):
            continue
        for field in fields.values():
            source = field.get("source") if isinstance(field, dict) else None
            via = source.get("aggregate") if isinstance(source, dict) else None
            if declared is not None and isinstance(source, dict):
                # 只用于识别补表中已有的依赖列。不能因内部输入声明额外披露列名或筛选值。
                keys = [source.get("property")]
                if isinstance(via, dict):
                    keys.append(via.get("value"))
                    if isinstance(where := via.get("where"), dict):
                        keys.append(where.get("property"))
                declared.setdefault(ref, set()).update(key for key in keys if isinstance(key, str))
            if not isinstance(via, dict) or not isinstance(via.get("link"), str):
                continue
            # 终点须与声明相符。同一起点和端名还指向其它类型时，带上竞争边，不能靠裁表判唯一。
            candidates = starts.get((owner, via["link"]), ())
            if any(end == via.get("objectType") for _, end in candidates):
                links[ref].update(edge for edge, _ in candidates)
    return dict(links)


def _relations(entries, inputs=None):
    """只在同类、同归属中补同名竞争。关系端名可与类型名相同，按实际端点保留平行边。"""
    peers, related, children = defaultdict(set), defaultdict(set), defaultdict(set)
    for ref, entry in entries.items():
        related[ref].update(entry.parents)
        if entry.kind in ("result", "output"):
            children[entry.parents[0]].add(ref)
            # 只在给出具体判断输出时补来源。概况中的函数名不触发整张关系网。
            if inputs and entry.kind == "output":
                related[ref].update(inputs.get(entry.parents[0], ()))
        if entry.kind == "linkType":
            peers[frozenset(entry.parents)].add(ref)
            continue
        owner = entries[source_ref(ref)].parents
        for text in (entry.name, *entry.aliases):
            if label := normalized(text):
                peers[entry.kind, owner, label].add(ref)
    for group in peers.values():
        for ref in group:
            related[ref].update(group)
    return related, children


def _complete(related, seeds, children=None):
    """先用同一份归属和竞争关系闭合各组。需要输出时，沿父项展开所有兄弟结果。"""
    refs, pending = set(), list(seeds)
    while pending:
        ref = pending.pop()
        if ref not in refs:
            refs.add(ref)
            pending.extend(related[ref] - refs)
            # 多个入口共用这张表。访问空键会把没有输出的类型也登记为操作。
            if children and ref in children:
                pending.extend(children[ref] - refs)
    return refs


def _neighbors(entries, first, requests):
    """每项申请单独核实入口。请求属性不顺带展开关系，点名某个口径也不展开同端全部口径。"""
    selected, subjects, outputs = set(), set(), set()
    properties, links = [], []
    for request in requests:
        ref = first[request["entry"] - 1]
        root = source_ref(ref)
        entry = entries[root]
        owners = set(entry.parents or (root,))
        selected.add(ref)
        subjects.update(owners)
        if request["kind"] == "properties":
            properties.append({
                r for r, e in entries.items() if e.kind == "property" and e.parents[0] in owners
            })
        elif request["kind"] == "links":
            links.append({
                r for r, e in entries.items() if e.kind == "linkType" and owners.intersection(e.parents)
            })
        elif entry.kind in ("measure", "function"):
            outputs.add(root)
        else:
            outputs.update(
                r for r, e in entries.items() if e.kind in ("measure", "function") and e.parents[0] in owners
            )
    return selected, subjects, properties, links, outputs


def _outputs(entries, related, children, outputs):
    """窄申请只计实际所求的口径和可用结果。补齐归属时带出的函数名不算输出。"""
    expanded = _complete(related, outputs, children)
    requested = {r for r in expanded if entries[r].kind in ("result", "output", "linkType")}
    requested.update(r for r in outputs if entries[r].kind == "measure")
    return expanded, requested


def _named(question, entries):
    """端名若与对象同名，提到已选对象并不等于点名它的每条关系。"""
    text = normalized(question)
    named = set()
    for ref, entry in entries.items():
        labels = {normalized(t) for t in (entry.name, *entry.aliases, *(n for _, n in entry.directions))}
        if entry.kind == "linkType":
            for owner in entry.parents:
                labels.difference_update(normalized(t) for t in (entries[owner].name, *entries[owner].aliases))
        if any(label and label in text for label in labels):
            named.add(ref)
    return named


def expansion_index(question, entries, inputs):
    """同一授权目录上的本地试装共用归属、竞争关系和原问命中，不跨次保留。"""
    return *_relations(entries, inputs), _named(question, entries)


def _amount(row):
    return row.get("role") in ("amount", "quantity") or "unitProperty" in row or "unit" in row


def filterable_time(row):
    """时刻的用途留给提议与取证核对，不在名称表里代选其中一列。"""
    return row.get("baseType") in ("date", "timestamp") and row.get("filterable") is True


def _business_column(row):
    """量值与可检索限定成组保留。单位、内部键和程序核实的时点只有被明确提及时才必需。"""
    return (
        _amount(row)
        or row.get("role") == "deadline" and row.get("filterable") is True
        or row.get("role") not in ("identifier", "unit")
        and (_text_column(row, upstream=False) or _text_column(row, upstream=True))
    )


def _connections(entries, edges, allowed, subjects, named):
    """只从获准边中找所指两端及共同的单值上游。换向后重新核实可查方向和基数。"""
    routes = defaultdict(set)
    keep, scoped = set(), set()
    for ref in allowed:
        ends = set(entries[ref].parents)
        if ref in named or (ends - subjects) & named or ends <= subjects:
            keep.add(ref)
        for owner in subjects & ends:
            if upper := _upstream(edges[ref], owner.ref):
                routes[upper].add(owner)
                if any(end.ref == upper and entries[end].scoped for end in ends):
                    scoped.add(ref)
    for ref in allowed:
        if any(len(routes[end.ref]) > 1 for end in entries[ref].parents):
            keep.add(ref)
    return keep or scoped


def _prior_context(entries, columns, edges, groups, children, seen, selected, current, *, fields=()):
    """沿已见关系保留操作。传入可用列时，另按直连或共同单值上游找回相关范围。"""
    subjects = {owner for r in selected for owner in entries[source_ref(r)].parents or (r,)}
    visible = {r: edges[r] for r in edges.keys() & (seen | current)}
    prior = {
        r for r in (children.keys() | groups.keys()) & seen
        if children.get(r, set()) & seen or groups.get(r, set()) & seen
    }
    keep, extras, operations = set(), set(), set()
    for operation in prior:
        owner, = entries[operation].parents
        # 复用整体点选的连接规则。只靠同名、同一张旧表或不可查询的桥接，不能带出另一端。
        paths = _detail_links(entries, columns, visible, subjects | {owner}, set())
        if owner in subjects or any(owner in entries[r].parents for r in paths):
            keep.update(paths)
            operations.update(r for r in seen if source_ref(r) == operation)
            if owner not in subjects:
                operations.update(paths)
            extras.update(groups.get(operation, set()) & seen)

    # 操作、对应结果及必要路径先单列。可检索的附带说明太多时，仍能整组保留先前的判断。
    keep.update(operations)
    # 单独查列也能给出完整的量及限定。只从本次所选端检查一次连接，不从被动入表的端点继续扩展。
    by_owner = defaultdict(set)
    for ref in seen.intersection(fields):
        by_owner[entries[ref].parents[0]].add(ref)
    for owner, prior_fields in by_owner.items():
        if owner in subjects:
            keep.update(prior_fields)
            continue
        paths = _detail_links(entries, columns, edges, subjects | {owner}, set(), common_only=True)
        if any(owner in entries[r].parents for r in paths):
            keep.update(paths, prior_fields)

    # 先前只查过关系，随后点邻居的属性时，有余量就一起给出原来的一跳和相关列。
    extras.update(r for r in seen & edges.keys() if subjects.intersection(entries[r].parents))
    extras.update(r for r in seen if entries[r].kind == "property" and entries[r].parents[0] in subjects)
    return keep, extras - keep, operations


def project_expansion(
    question: str, entries: dict[LocalRef, _Entry], columns: dict[str, list[tuple[DefinitionRef, dict]]],
    edges: dict[DefinitionRef, dict], groups: dict[DefinitionRef, set[DefinitionRef]],
    first: tuple[LocalRef, ...], requests: list[dict], partial: bool, max_names: int, max_bytes: int,
    *, keep_neighbors: bool = False, inputs=None, usable: bool = False,
) -> tuple[str, tuple[LocalRef, ...]] | str:
    """按已核准的首表编号和补看类别重新编号。只增加归属、依赖或改动编号均不算新增。"""
    selected, subjects, properties, links, outputs = _neighbors(entries, first, requests)
    related, children = _relations(entries, inputs)
    expanded, requested = _outputs(entries, related, children, outputs)
    fresh = requested.union(*properties, *links).difference(first)
    if not fresh:
        return "no_new_names"

    # 点查具体操作的关系或列时，输出和来源必须仍能选用，但它们不算此次申请的新增。
    if usable:
        roots = {source_ref(first[q["entry"] - 1]) for q in requests if q["kind"] in ("links", "properties")}
        operations = {r for r in roots if entries[r].kind in ("measure", "function")}
        retained_outputs = _complete(related, operations, children)
        expanded.update(retained_outputs)
        for r in retained_outputs & groups.keys():
            expanded.update(groups[r])

    # 概况上的裸口径没有展开过。首表确实提供过结果或依赖时，不能因只补看关系丢掉它。
    seen = set(first)
    results = {r.query for r in first if isinstance(r, MeasureResultRef)}
    retained = {
        r for r in groups.keys() & seen if entries[r].parents[0] in subjects
        and (r in results or groups[r] & seen)
    }
    selected.update(r for r in first if source_ref(r) in retained)
    base = selected | expanded
    extras = set()
    if keep_neighbors or usable:
        # 点查某端的关系就是查该端全部可见邻居。超限可收缩附带列，不能拿一列新属性代替漏掉的边。
        base.update(*links)
        keep, extras, _ = _prior_context(entries, columns, edges, groups, children, seen, selected, base)
        base.update(keep)
        retained.update(groups.keys() & keep)
        subjects.update(entries[r].parents[0] for r in retained)
    dependencies = set().union(*(groups[r] for r in expanded & groups.keys()))
    for ref in retained:
        dependencies.update(groups[ref] & seen)

    def render(refs):
        refs = _complete(related, refs)
        if usable and any(not refs.intersection(group - seen) for group in (*properties, *links)):
            return None
        if refs & fresh:
            if extras - refs and (table := _render(
                question, entries, _complete(related, refs | extras), partial, max_names, max_bytes,
            )):
                return table
            return _render(question, entries, refs, partial, max_names, max_bytes)
        return None

    if full := render(base.union(dependencies, *properties, *links)):
        return full

    named = _named(question, entries)
    values = {ref: row for own in columns.values() for ref, row in own if ref in named or _business_column(row)}
    connected = _connections(entries, edges, (dependencies & edges.keys()).union(*links), subjects, named)
    # 不在同组里按登记顺序择一。没有可靠依据缩小一项申请时保留整组，装不下就停止。
    for refs in properties:
        base.update((refs & values.keys()) or refs)
    if not keep_neighbors:
        for refs in links:
            base.update((refs & connected) or refs)
    if table := render(base | dependencies):
        return table
    # 核量主体需要基准、可筛截止与本端限定。明细的内部核算列不能挤掉另一项所求或点名的一跳。
    # 属性本身不授权模型沿关系补列，签发口径已给出的上游名称仍须连同方向保留。
    required = {
        r for r in dependencies & values.keys()
        if (not properties and not keep_neighbors) or r in named
        or entries[r].parents[0] in subjects or values[r].get("role") == "name"
    }
    endpoints = subjects | {entries[r].parents[0] for r in required}
    base.update(r for r in dependencies & edges.keys() if r in connected or set(entries[r].parents) <= endpoints)
    return render(base | required) or "limit"


def _detail_links(entries, columns, edges, subjects, named, *, common_only=False):
    """优先用所选端点间的直边。只为尚未接通的端点找完整的有向两步路径或共同单值上游。"""
    neighbors, pairs = defaultdict(set), defaultdict(set)
    routes, upstream, links = set(), set(), set()
    for ref, row in edges.items():
        entry = entries[ref]
        a, b = entry.parents
        if a == b or not subjects.intersection(entry.parents):
            continue
        for direction, _ in entry.directions:
            routes.add((a, b) if direction == "forward" else (b, a))
        for owner, other in ((a, b), (b, a)):
            if owner not in subjects:
                continue
            neighbors[owner].add(other)
            pairs[owner, other].add(ref)
            if other in subjects or ref in named or other in named:
                links.add(ref)
            if _upstream(row, owner.ref) == other.ref:
                upstream.add((owner, other))
                # 单端限定可借助上游名称或范围编号。多端不能因此引入各自无关的邻居。
                if len(subjects) == 1 and (
                    entries[other].scoped
                    or any(_text_column(col, upstream=True) for _, col in columns.get(other.ref, ()))
                ):
                    links.add(ref)

    for left, right in combinations(subjects, 2):
        bridges = neighbors[left] & neighbors[right]
        if right in neighbors[left] or bridges & subjects:
            continue
        for via in bridges:
            # 两条边都可见不代表可以依次遍历。共同限定还必须能从两端分别单值到达。
            common = (left, via) in upstream and (right, via) in upstream
            if common or not common_only and (
                (left, via) in routes and (via, right) in routes
                or (right, via) in routes and (via, left) in routes
            ):
                links.update(pairs[left, via], pairs[right, via])
    return links


def _detail_refs(
    entries, columns, edges, groups, seen, named, related, children, selected, *, all_times=False, keep_locators=False,
):
    """先算整体补看的必要组和可选的单端明细组。是否装得下由实际补看时的渲染决定。"""
    roots = {source_ref(r) for r in selected}
    subjects = {owner for r in roots for owner in entries[r].parents or (r,)}
    # 选中具体操作时只展开该声明及真实竞争。点选主体时保留同端各口径和有可用输出的判断。
    operations = {r for r in groups.keys() | children.keys() if entries[r].parents[0] in subjects}
    explicit = operations & (roots | {source_ref(r) for r in named})
    focused = {entries[r].parents[0] for r in explicit}
    keep = selected | explicit
    for ref in operations:
        expanded = ref in seen and (children.get(ref, set()) & seen or groups.get(ref, set()) & seen)
        if entries[ref].parents[0] not in focused or expanded:
            keep.add(ref)
    keep = _complete(related, keep, children)
    # 从本轮真正展开的输出取来源。只选函数时，来源的另一端原本不在 subjects 内。
    inputs = {edge for r in keep if entries[r].kind == "output" for edge in related[r] if edge in edges}
    measures = groups.keys() & keep
    dependencies = set().union(*(groups[r] for r in measures))
    keep.update(dependencies & named)
    links = _detail_links(entries, columns, edges, subjects, named | {
        entries[r].parents[0] for r in dependencies & named if entries[r].kind == "property"
    })
    keep.update(links)

    # 桥接类型用于解释路径，只补名称。两端的量值、可筛截止和可检索限定必须一起留下。
    for owner in {end for r in links | inputs for end in entries[r].parents} - subjects:
        keep.update(r for r, row in columns.get(owner.ref, ()) if r in named or _text_column(row, upstream=True))
    # 单独点名判断时，未提及的量不是布尔输出的竞争项。显式提到的量和已展开的口径照常保留。
    judgments = focused - {entries[r].parents[0] for r in measures}
    for owner in subjects:
        own = columns.get(owner.ref, ())
        fields = {
            r for r, row in own if r in named or all_times and filterable_time(row)
            or _business_column(row) and not (owner in judgments and _amount(row))
        }
        if not fields and not any(entries[r].parents[0] == owner for r in operations):
            # 只有普通属性、没有角色或操作可供区分时，不能按顺序替用户挑列。
            fields = {r for r, _ in own}
        keep.update(fields)

    full = None
    if len(subjects) == 1 and (declared := dependencies & edges.keys()):
        # 单端还有余量时，成组补上声明中可查的明细关系与相关列。只发名称，不挤占已点选的结果。
        detail = {
            r for link in declared for owner in entries[link].parents if owner not in subjects
            for r, row in columns.get(owner.ref, ()) if r in dependencies and _business_column(row)
        }
        if (declared | detail) - keep:
            full = _complete(related, keep | declared | detail, children)
    if keep_locators and len(subjects) > 1:
        # 两个主体直连时，定位其中一个的名称仍可能属于第三方。按每个口径自己的声明带齐
        # 可检索的单值上游和关联，不要求该上游碰巧也能连接另一个主体。
        locators = set()
        for query in measures:
            subject, = entries[query].parents
            for edge in groups[query] & edges.keys():
                if upper := _upstream(edges[edge], subject.ref):
                    names = {r for r, row in columns[upper] if _text_column(row, upstream=True)}
                    if names:
                        locators.update({edge}, names)
        if locators - keep:
            full = _complete(related, keep | locators, children)
    if inputs:
        # 输入端附带的检索列可整组省略。明确选择、原话命中、核量所需的组和所有竞争边仍须保留。
        owners = {end for r in inputs for end in entries[r].parents} - {entries[r].parents[0] for r in measures}
        peripheral = {
            r for r in keep - selected - named - dependencies
            if entries[r].kind == "property" and entries[r].parents[0] in owners
        }
        if peripheral:
            full = full or _complete(related, keep, children)
            keep -= peripheral
    return _complete(related, keep, children), full


def _unseen_details(entries, seen):
    """仅增加归属或操作入口不足以补看，必须还有属性、可查关系或实际输出。"""
    return {r for r, e in entries.items() if e.kind in ("property", "linkType", "result", "output")} - seen


def _detail_columns(entries, columns, groups, declared, related, refs, selected, named):
    """仅给已入表的列分组。保留函数输入、口径定位和扣减列，先收起仅供内部执行的量。"""
    required = selected | named
    for operation in refs & groups.keys():
        required.update(groups[operation])
    sources, execution = set(), set()
    for op in refs & declared.keys():
        (execution if entries[op].kind == "measure" else sources).update(declared[op])
    protected, amounts, internal = set(), set(), set()
    for own in columns.values():
        for r, row in own:
            if r not in refs:
                continue
            if (
                r in required or r.ref in sources or filterable_time(row)
                or any(entries[p].kind == "property" for p in related[r] - {r})
            ):
                protected.add(r)
            elif _amount(row):
                (internal if r.ref in execution else amounts).add(r)
    return protected, (internal, amounts)


def scoped_columns(entries, edges, codes, subjects):
    """补上所选端及可达起点的声明编号。查询方向和相关列归属均来自本轮许可。"""
    refs = {codes[owner] for owner in subjects & codes.keys()}
    for link, row in edges.items():
        a, b = entries[link].parents
        for owner, origin, direction in ((a, b, "reverse"), (b, a, "forward")):
            if owner in subjects and origin in codes and (
                _upstream(row, owner.ref) == origin.ref or direction in row["queryable"]
            ):
                refs.update((link, codes[origin]))
    return refs


def _expanded(entries, groups, history, *, recover=False):
    """概况可能附带全部结果和布尔输出。只有部分入口的纯输出表仍是明确补看的内容。"""
    overview = {r for r, e in entries.items() if e.kind in ("objectType", "measure", "function", "output")}
    headers = {r for r in overview if entries[r].kind != "output"}
    if recover:
        overview.update(r for r in entries if isinstance(r, MeasureResultRef))
    seen = set()
    for table in history:
        visible = entries.keys() & table
        if visible == overview or recover and headers <= visible <= overview:
            continue
        for r in visible:
            if entries[r].kind in ("property", "linkType", "result", "output"):
                seen.update((r, source_ref(r)))
            # 不产出额外结果名的口径也可直接核量。必须在同一张局部表见过其依赖。
            elif r in groups and groups[r] & visible:
                seen.add(r)
    return seen


def _property_group(refs, fields, seen, rows):
    """已见的量和定位列继续保留。若本次仍没有新列，按声明的完整类别补入，另记可退让的普通筛选列。"""
    core = refs & fields
    if not rows or core - seen:
        return core or refs, set()
    fresh = refs - seen
    filters = {r for r in fresh if rows[r].get("filterable") is True or rows[r].get("searchable") is True}
    roles = {r for r in fresh if rows[r].get("role")}
    return core | (filters or roles or fresh), filters - roles if filters & roles else set()


def _neighbor_quantities(entries, columns, edges, groups, subjects, links, fields):
    """沿本次新查到的关系补对端的量。只看一跳，其他端也要能按声明单值指回当前上游。"""
    owners = {
        end for link in links for end in entries[link].parents
        if end not in subjects and _upstream(edges[link], end.ref)
    }
    measures = {r for r in groups if entries[r].parents[0] in owners}
    owners = {entries[r].parents[0] for r in measures} | {
        owner for owner in owners if any(_amount(row) for _, row in columns.get(owner.ref, ()))
    }
    return measures | {r for owner in owners for r, _ in columns.get(owner.ref, ()) if r in fields}


def _comparison_groups(entries, columns, edges, groups, children, fields, selected, links, other_amounts, declared):
    """按已点的口径、两端主体或所查关系找可对照的量。只补同一个上游可定位的两侧，不递归找邻居。"""
    roots = {source_ref(r) for r in selected}
    requested = roots.union(*links)
    primary, extra = set(), set()
    for query, deps in groups.items():
        if not any(isinstance(r, MeasureResultRef) and r.part == "difference" for r in children.get(query, ())):
            continue
        subject, = entries[query].parents
        # 对端的原量都要列出，但该端另有的发布口径及其明细只在有余量时展开。
        keep = primary if roots & {query, subject} else extra
        owners = set()
        for amount, upper, left, right in other_amounts(subject.ref):
            owner, = entries[amount].parents
            if not (roots & {query, subject, owner} or requested & (left | right)):
                continue
            # 量对资格并不授予关系或名称的可见性。只从本次允许的两端、方向和列中装配。
            names = {r for r, row in columns.get(upper.ref, ()) if _text_column(row, upstream=True)}
            if not names or not left & edges.keys() or not right & edges.keys():
                continue
            keep.update({query, amount}, names, (left | right) & edges.keys())
            owners.update((subject, owner))
        if query in keep:
            keep.update(r for owner in owners for r, _ in columns[owner.ref] if r in fields)
            # 非主体的依赖列只有定位上游的名称和本口径的明细扣减。只补当前桥接，不能拉入其他上游。
            detail = {r for r in deps & fields if entries[r].parents[0] != subject and r.ref in declared[query]}
            detail_owners = {entries[r].parents[0] for r in detail}
            keep.update(detail)
            keep.update(r for r in deps & edges.keys() if detail_owners.intersection(entries[r].parents))
    return primary, extra - primary


def _extra_uppers(entries, edges, subject, refs, required):
    """单端明细附带的其他上游可整体退让。点名、已用于对照或带范围编号的端点及其竞争关系不拆。"""
    scopes = {
        owner: {owner} for r in edges.keys() & refs for owner in entries[r].parents
        if _upstream(edges[r], subject.ref) == owner.ref and not entries[owner].scoped
    }
    for r in refs:
        for owner in entries[r].parents:
            if owner in scopes:
                scopes[owner].add(r)
    return set().union(*(group for group in scopes.values() if group.isdisjoint(required)))


def _comparison_context(entries, columns, subjects, named, seen, comparisons):
    """优先保留原问或本轮点选的比较终点。仅与其共用桥接的其他终点可整组退出。"""
    primary, extra = set(), set()
    for target, paths in comparisons:
        ends = {owner for r in paths for owner in entries[r].parents}
        if subjects & ends:
            keep = primary if target in subjects or target in named else extra
            keep.update(paths)
            keep.update(r for owner in ends for r, row in columns.get(owner.ref, ()) if r in seen and filterable_time(row))
    return primary or extra, extra


def _previous_choices(question, entries, columns, edges, subjects, visible, named):
    """按原话找回前表曾展示的其他主体。片段只帮助召回，不能据此绑定对象或裁掉同组口径。"""
    labels = defaultdict(set)
    for ref in visible:
        entry = entries[ref]
        if entry.kind in ("objectType", "measure", "function", "output", "result"):
            for text in (entry.name, *entry.aliases):
                if key := normalized(text):
                    labels[key].add(ref)
    exact, fragments = _anchor_groups(question, labels, require_word=True, prefer_exact=True)
    exact.update(named & visible)
    strong, weak = set(), set()
    for hits, owners in ((exact, strong), (set().union(*fragments), weak)):
        for ref in hits:
            owners.update(entries[source_ref(ref)].parents or (ref,))
        owners.difference_update(subjects)
    # 空间不足时先退弱命中，不按目录顺序选取其中某一个主体或角色。
    for owners in (strong | weak, strong) if weak - strong else (strong,):
        if not owners:
            continue
        headers = owners | {
            r for r in visible if entries[r].kind in ("measure", "function") and entries[r].parents[0] in owners
        }
        links = _detail_links(entries, columns, edges, subjects | owners, set())
        fields = {
            r for owner in owners for r, row in columns.get(owner.ref, ())
            if r in named or _business_column(row) or filterable_time(row)
        }
        yield headers | links | fields
        yield headers | links | (fields & named)


def _linked_judgments(entries, children, first, requests):
    """只取主动查看关系的主体所拥有的判断。另一端的操作不因出现在关系中自动展开。"""
    owners = set()
    for request in requests:
        if request["kind"] == "links":
            root = source_ref(first[request["entry"] - 1])
            owners.update(entries[root].parents or (root,))
    return {r for r in children if entries[r].kind == "function" and entries[r].parents[0] in owners}


def project_connected(
    question, entries, columns, edges, groups, first, requests, partial, max_names, max_bytes,
    *, inputs, declared, history, codes, recover=False, other_amounts=None, comparisons=(), index=None, merge_covered=False,
    by_owner=False,
):
    """先按完整点选装配，再按每项的实质增量和预算试装。合并重复要求不会移除被点选的定义。"""
    selected, subjects, properties, links, outputs = _neighbors(entries, first, requests)
    related, children, named = index or expansion_index(question, entries, inputs)
    prior = _expanded(entries, groups, (*history, first), recover=recover)
    fields = {
        r for own in columns.values() for r, row in own
        if r in named or _business_column(row) or filterable_time(row)
    }
    selected_codes = scoped_columns(entries, edges, codes, subjects) if codes else set()
    fields.update(codes.values())
    seen = set(first)
    optional = set()
    covered = set()
    details = requests[0]["kind"] == "details"
    linked = _linked_judgments(entries, children, first, requests) if by_owner and links else set()
    focused = set()
    if details:
        def detail_for(subset, previous=prior, operations=children):
            return _detail_refs(entries, columns, edges, groups, previous, named, related, operations, subset,
                                all_times=other_amounts is not None, keep_locators=by_owner)

        def essential(previous):
            # 未指定的函数及其来源只能用剩余容量。当前点选和同名竞争仍须成组保留。
            explicit = {source_ref(r) for r in selected | named | previous}
            required = {r: values for r, values in children.items() if r in groups or r in explicit}
            return detail_for(selected, previous, required)[0]

        base, full = detail_for(selected)
        full = full or base
        if by_owner and any(entries[r].kind == "function" for r in full):
            # 只把未点名的附带口径及其派生结果整组收起。保留原表的关联、定位和时间，
            # 同名竞争和正式输入仍由 render 从完整目录闭合，不能用截去某个输出换取空间。
            stated = {source_ref(r) for r in selected | named}
            incidental = (full & groups.keys()) - stated
            if incidental:
                focused = {r for r in full if source_ref(r) not in incidental}
        if children.keys() - groups.keys():
            base = essential(prior)
        fresh = full & _unseen_details(entries, seen)
        wanted = [fresh]
        if recover and len(selected) > 1:
            # 单点可见的内容，或联合点选才出现且离不开该端的桥接，才是这一项的进展。
            def closure(subset):
                own, more = detail_for(subset)
                return more or own

            for ref in selected:
                own, others = closure({ref}), closure(selected - {ref})
                gain = (fresh & own) | (fresh - others)
                if merge_covered and not gain and own <= others:
                    # 例如两端展开已完整包括中间对象。它不必再有独占增量，但收窄后仍须在表内。
                    covered.update(own)
                else:
                    wanted.append(gain)
    else:
        # 属性和关系列出的增量各自核对。补入的口径、历史列或归属都不能顶替申请的新内容。
        expanded, requested = _outputs(entries, related, children, outputs)
        wanted = [refs - seen for refs in (*properties, *links)]
        if outputs:
            wanted.append(requested - seen)
        props = set().union(*properties)
        owners = {entries[r].parents[0] for r in props}
        measures = {r for r in groups if entries[r].parents[0] in owners}
        base = _complete(related, selected.union(expanded, measures, *links), children)
        deps = set().union(*(groups[r] for r in base & groups.keys()))
        full = base | props | deps
        # 基准、可筛时刻和可检索名称连同必要的关系入表。口径内部明细列只在有余量时展开。
        base.update(r for r in deps & fields if r in named or entries[r].parents[0] in subjects)
        # 明细扣减量也是合法目标，但只因参与核算而附带时不能挤掉另一端的原值。
        upstream = {
            p for own in columns.values() for p, row in own
            if p in deps and _text_column(row, upstream=True)
        }
        base.update(upstream)
        endpoints = subjects | {entries[p].parents[0] for p in base & deps if entries[p].kind == "property"}
        base.update(r for r in deps & edges.keys() if r in named or set(entries[r].parents) <= endpoints)
        rows = {r: row for own in columns.values() for r, row in own} if recover and properties else None
        for refs in properties:
            included, spare = _property_group(refs, fields, seen, rows)
            base.update(included)
            optional.update(spare)
    if not all(wanted):
        return "no_new_names"

    keep, extras, operations = _prior_context(
        entries, columns, edges, groups, children, prior, selected, full, fields=fields,
    )
    # 没有原问依据或可用事实的附带列优先退让，留出空间给实际点选的内容。
    if not (
        keep & (named | groups.keys() | children.keys() | set(codes.values()))
        or any(r in keep and _amount(row) for own in columns.values() for r, row in own)
    ):
        extras.update(keep)
        keep.clear()
    compared, adjacent = _comparison_context(entries, columns, subjects, named, seen, comparisons)
    if compared:
        # 同端新增列过多时，优先保留名称组或有角色的整组。原问命中、已有操作的输入与竞争列不能退让。
        for owner in subjects:
            text = {r: row for r, row in columns.get(owner.ref, ()) if r in base and row.get("baseType") == "string"}
            fresh = text.keys() - seen
            chosen = {r for r in fresh if text[r].get("role") == "name"} or {r for r in fresh if text[r].get("role")}
            if chosen:
                optional.update(fresh - chosen)
    if optional:
        protected, _ = _detail_columns(entries, columns, groups, declared, related, base | keep, selected | keep, named)
        optional -= protected
    # 名称数和编码长度通过后再按正式菜单试算路线。过宽只退外围组，不能截取某条竞争边。
    tried = set()

    def render(refs):
        refs = _complete(related, refs | selected_codes, children)
        key = frozenset(refs)
        if key in tried or not covered <= refs or not all(group & refs for group in wanted):
            return None
        tried.add(key)
        table = _render(question, entries, refs, partial, max_names, max_bytes, by_owner=by_owner)
        if table:
            try:
                available.candidate_pairs(json.loads(table[0])["names"])
            except available.RouteLimit:
                return None
        return table

    def with_choices(table, neighbors=frozenset()):
        """原申请已经独立满足时，再用余量保留可改选的入口。旧表只给稳定引用，所有边和编号重新生成。"""
        # 每组按由全到简的顺序试装。只有补相邻数量时可以沿用原来收起普通筛选列的余地。
        additions = []
        if linked:
            additions.append(((linked,), set()))
        if neighbors:
            additions.append(((neighbors,), optional))
        if by_owner and len(table[1]) < max_names:
            visible = entries.keys() & seen.union(*history)
            choices = tuple(_previous_choices(question, entries, columns, edges, subjects, visible, named))
            if choices:
                additions.append((choices, set()))
        # 用户点名的口径及其定位列优先。仅因邻近或片段相似附加的组则排在当前判断之后。
        if linked:
            pending = {source_ref(r) for r in named.difference(table[1])}
            additions.sort(key=lambda item: pending.isdisjoint(item[0][0]))
        for variants, removable in additions:
            refs = set(table[1])
            for group in variants:
                if group <= refs:
                    continue
                extra = refs | group
                if expanded := render(extra) or removable and render(extra - removable):
                    table = expanded
                    break
        return table

    def compact(core, retained):
        """先退没有角色的附带筛选列，再收起内部执行量。明确查属性时不能把另一端的量也收掉。"""
        yield core | retained
        if optional:
            core = core - optional
            yield core | retained
        if details or recover:
            _, parts = _detail_columns(entries, columns, groups, declared, related, core, selected | retained, named)
            for removable in parts if details else parts[:1]:
                if removable:
                    core = core - removable
                    yield core | retained

    def with_history(context, required):
        """先退附带列，再退内部执行量。保留已展开的操作时，输出会再次带回必要来源与可筛时刻。"""
        yield full | context | extras
        yield full | context
        if by_owner and details and (full != base or focused):
            # 先收起参与内部核算的明细量，尽量不丢失用来定位主体的关联和名称。
            yield from compact(full, context)
            if focused:
                yield from compact(focused, context)
                # 旧表上附带的口径也可能挤掉本次相关的判断。原问明确的限定仍然保留。
                if context - named:
                    yield from compact(focused, context & named)
        yield base | context | extras
        yield from compact(base, context)
        if other_amounts and (required != context or peripheral):
            yield (full - peripheral) | required
            yield from compact(base - peripheral, required)

    def retained():
        """比较路径放不下时，仍可按原顺序保住已展开的判断、数量与其他必要关系。"""
        if compared:
            yield from with_history(keep | compared | adjacent, operations | compared)
        yield from with_history(keep, operations)

    comparable, additional = _comparison_groups(
        entries, columns, edges, groups, children, fields, selected, links, other_amounts, declared,
    ) if other_amounts else (set(), set())
    peripheral = set()
    if other_amounts and len(subjects) == 1 and not links:
        subject, = subjects
        peripheral = _extra_uppers(
            entries, edges, subject, full | base, selected | named | comparable | operations,
        )
    for group in (comparable | additional, comparable) if additional else (comparable,):
        if not group:
            continue
        for refs in retained():
            # 附加的另一侧不能替代当前申请的增量，也不能只给出放得下的某一个竞争者。
            if all(w & refs for w in wanted) and (table := render(refs | group)):
                return with_choices(table)

    def trials():
        """整组对照装不下时仍给出原申请。第三十五版起允许未点选的历史组退出。"""
        yield from retained()
        if recover and (keep or details and prior):
            yield full
            yield from compact(essential(set()) if details else base, set())

    for refs in trials():
        if table := render(refs):
            # 原申请先独立满足增量和预算。只补本轮主动点选的两端，关系附带的端点不算点选。
            if links and len(subjects) == 2 and selected.isdisjoint(edges):
                bridges = _detail_links(entries, columns, edges, subjects, set(), common_only=True)
                if bridges - refs:
                    table = render(refs | bridges) or table
            neighbors = set()
            if recover and links and not (comparable or additional):
                neighbors = _neighbor_quantities(
                    entries, columns, edges, groups, subjects, set().union(*links) - seen, fields,
                )
            return with_choices(table, neighbors)
    return "limit"


def project_details(
    question: str, entries: dict[LocalRef, _Entry], columns: dict[str, list[tuple[DefinitionRef, dict]]],
    edges: dict[DefinitionRef, dict], groups: dict[DefinitionRef, set[DefinitionRef]],
    first: tuple[LocalRef, ...], requests: list[dict], partial: bool, max_names: int, max_bytes: int,
    *, keep_neighbors: bool = False, distinguish_limit: bool = False, inputs=None, declared=None,
) -> tuple[str, tuple[LocalRef, ...]] | str:
    """按已核准的 v9 整体申请重组一张自足表。操作、业务列和必要路径共同占用同一份限额。"""
    selected = {first[request["entry"] - 1] for request in requests}
    seen = set(first)
    fresh = _unseen_details(entries, seen)
    related, children = _relations(entries, inputs)
    named = _named(question, entries)
    refs, full = _detail_refs(
        entries, columns, edges, groups, seen, named, related, children, selected,
    )
    if keep_neighbors:
        keep, extras, _ = _prior_context(entries, columns, edges, groups, children, seen, selected, refs)
        refs = _complete(related, refs | keep)
        if full:
            full.update(refs)
        elif extras - refs:
            full = _complete(related, refs | extras)
    optional = ()
    if declared is not None and len(selected) > 1:
        protected, optional = _detail_columns(
            entries, columns, groups, declared, related, full or refs, selected, named,
        )
        # 备用组会略去输入端的附加列。定位、函数输入、可筛时间和竞争列必须保留。
        if full:
            refs = _complete(related, refs | protected)

    def render(group):
        if table := _render(question, entries, group, partial, max_names, max_bytes):
            return table
        # 完整组超限时先收起内部执行量，让其他端的原值仍可选。收起后还须有实质新增。
        for amounts in optional:
            if group & amounts:
                group = group - amounts
                if fresh & group and (table := _render(question, entries, group, True, max_names, max_bytes)):
                    return table
        return None

    if full and fresh & full:
        if table := render(full):
            return table
        # 只有明细组提供了新关系或列，缩回必要组就会变回已见内容。旧版仍按原停因回放。
        if distinguish_limit and not fresh & refs:
            return "limit"
    if not fresh & refs:
        return "no_new_names"
    return render(refs) or "limit"


def expansion_options(
    question: str, entries: dict[LocalRef, _Entry], columns: dict[str, list[tuple[DefinitionRef, dict]]],
    edges: dict[DefinitionRef, dict], groups: dict[DefinitionRef, set[DefinitionRef]], first: tuple[LocalRef, ...],
    *, seen_before: frozenset[LocalRef] = frozenset(), inputs=None, all_times=False, index=None,
    history=None, max_names=None,
) -> tuple[tuple[int, str], ...]:
    """按当前临时号列出仍有增量的申请。旧表仅用于判重，不能作为本次点选或引用的依据。"""
    seen = set(first)
    visited = seen | seen_before
    fresh = _unseen_details(entries, visited)
    related, children, named = index or expansion_index(question, entries, inputs)
    # 概览里的口径和结果仅供点选。用整表当成已展开过，会给另一项口径签发实际没有增量的补看。
    prior = _expanded(entries, groups, (*history, first), recover=True) if history is not None else seen

    def details(selected):
        return _detail_refs(entries, columns, edges, groups, prior, named, related, children, selected,
                            all_times=all_times, keep_locators=history is not None)

    def possible(selected, additions):
        """只排除连一项新增及其归属或竞争组都容不下的申请。合看产生的桥接另按两端检查。"""
        if history is None or not additions:
            return bool(additions)
        if len(selected) > max_names:
            return False
        return any(len(_complete(related, selected | {r}, children)) <= max_names for r in additions)

    kinds = ("properties", "links", "outputs")
    options, required, owners = {}, {}, {}
    for n, ref in enumerate(first, 1):
        requests = [dict(entry=n, kind=kind) for kind in kinds]
        _, owners[ref], (props,), (links,), outputs = _neighbors(entries, first, requests)
        expanded, results = _outputs(entries, related, children, outputs)
        options[ref] = set()
        # 明示查关系或输出时，整组都要进入。普通列则可按本次申请收窄。
        for kind, refs, required_group in zip(kinds, (props, links, results), (set(), links, expanded)):
            if possible({ref} | required_group, refs - visited):
                options[ref].add(kind)
        base, full = details({ref})
        required[ref] = base & fresh
        if possible({ref}, required[ref] | (full & fresh if full else set())):
            options[ref].add("details")

    # 整体申请中，单端没有的新关系或桥接列可能要两端一起点选。第三端只会再引入另一对，
    # 各自的列和结果已按单端核过。不能拿另一端独有的新增列给无关入口开放补看。
    if edges and fresh:
        for left, right in combinations(first, 2):
            if owners[left] == owners[right] or "details" in options[left] and "details" in options[right]:
                continue
            pair, _ = details({left, right})
            if possible({left, right}, (pair & fresh) - required[left] - required[right]):
                options[left].add("details")
                options[right].add("details")
    return tuple((n, kind) for n, ref in enumerate(first, 1) for kind in ("details", *kinds) if kind in options[ref])
