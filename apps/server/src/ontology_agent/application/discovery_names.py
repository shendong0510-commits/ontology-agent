"""按本轮授权构造独立小表。补看只从模型点名的可见入口出发，稳定引用保留在本机。"""

import json
import re
from collections import defaultdict
from functools import cache
from string import punctuation
from unicodedata import normalize

from ontology_agent.adapters.models import available
from ontology_agent.adapters.models.protocol import (
    ACTION_VERSIONS, BOUNDED_VERSIONS, COMPARISON_VERSIONS, CONNECTED_VERSIONS, DISCOVERY_VERSIONS,
    ELIGIBLE_VERSIONS, EXECUTABLE_VERSIONS, FINISH_VERSIONS, OBJECT_VERSIONS, RELATED_VERSIONS, SCOPED_VERSIONS,
    SEMANTIC_VERSIONS, TOOL_FEEDBACK_VERSIONS, UNIFIED_VERSIONS, V8, V13, V35, V38, NARROW_VERSIONS,
    discovery_name_limit, expansion_pairs, valid_expansion,
)
from ontology_agent.adapters.platform import CatalogRef, MeasureItem
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.window_rule import time_inputs
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from . import connected_selection
from .comparison_routes import eligible_pairs
from .fact_paths import directed_steps
from .local_names import LocalRef, MeasureResultRef, OutputRef, _Entry, _anchor_groups, _render, _select, source_ref
from .measure_names import _measure_entries, _projections, _upstream
from .path_names import path_context
from .shared_scope import amount_columns


type _Table = tuple[str, tuple[LocalRef, ...]]
type _Options = tuple[*_Table, tuple[str, ...]]
type _Compared = tuple[*_Options, tuple[str, ...]]
type _Matched = tuple[*_Compared, tuple[int, ...]]


def _previous_comparisons(entries, refs, rows):
    """按前表的原编号重核比较资格。只能带回已核准的两路关系，新表还要独立签发。"""
    if sum(entries[r].kind == "linkType" for r in refs) < 2:
        return ()
    numbers = {r: i for i, r in enumerate(refs, 1)}
    names = [entries[r].project(numbers) for r in refs]
    approved = eligible_pairs(names, refs, rows)
    if not approved:
        return ()
    candidates = available.candidate_pairs(names)
    paths = defaultdict(set)
    for code in approved:
        # 已核准的比较码以共同终点的本表号开头。按终点整组保留，不在同一终点截掉竞争路线。
        target = refs[int(code.partition(":")[0]) - 1]
        paths[target].update(refs[step["relation"] - 1] for path in candidates[code] for step in available._steps(path))
    return paths.items()


def _other_amounts(refs, rows):
    """补看和签发共用同一单值上游索引。不同角色的平行边全部保留，不按排列选路径。"""
    uppers = defaultdict(lambda: defaultdict(set))
    for step in directed_steps(rows):
        if step.single_valued:
            uppers[step.start.ref][step.end].add(step.relation)
    amounts = defaultdict(set)
    offered = set(refs)
    for ref in amount_columns(rows, uppers):
        if ref in offered:
            for upper in uppers[rows[ref]["objectType"]]:
                amounts[upper].add(ref)

    def connected(subject):
        for upper, links in uppers.get(subject, {}).items():
            for ref in amounts[upper]:
                owner = rows[ref]["objectType"]
                if owner != subject:
                    yield ref, upper, links, uppers[owner][upper]

    return connected


def quantity_sources(
    refs: tuple[LocalRef, ...], rows: dict[DefinitionRef, dict], items: tuple[MeasureItem, ...], *, version: str,
) -> set[tuple[LocalRef, LocalRef]]:
    """签发与绑定共用同一份声明和两端的稳定引用。单位与范围留给取证核对。"""
    if not items:
        return set()
    # 核量模块也依赖提议入口。到签发时再复用同一份列与结果归属，避免循环导入。
    from .batch_terms import _parts

    other_amounts = _other_amounts(refs, rows)
    offered = set(refs)
    pairs = set()
    for item in items:
        spec = item.definition["measure"]
        if not spec.get("baseline"):
            continue
        # 与核量共用原始声明。计入列的单笔原值不能代替合计，基准和扣减则有独立含义。
        parts = _parts(item)
        shown = parts.keys() & offered
        results = {r for r in shown if source_ref(r).kind == "query"}
        components = {r for r in shown - results if parts[r] != "quantity"
                      and rows[r].get("baseType") in ("decimal", "integer")}
        # 同一口径的计算方向由声明确定。优先让差额承接追查，口径与基准表达状态时由口径领起。
        # 只消除镜像，不把另一个结果当作等价数值。换表重编号也不能换主项。
        ordered = sorted(results, key=lambda r: ("difference", "quantity", "balance").index(parts[r]))
        for i, left in enumerate(ordered):
            pairs.update((left, right) for right in (*ordered[i + 1:], *components))

        # 另一端的量可经共同单值上游与差额核对。两个原值中也可以用已登记的基准指明差额。
        subject = spec["subject"]
        for ref in results | components:
            if parts[ref] not in ("difference", "baseline"):
                continue
            for other, _, _, _ in other_amounts(subject):
                # 跨对象时两端可各有追问，不能合并方向。
                pairs.update(((ref, other), (other, ref)))
    if version not in SEMANTIC_VERSIONS:
        pairs |= {(right, left) for left, right in pairs}
    return pairs


def quantity_pairs(
    refs: tuple[LocalRef, ...], rows: dict[DefinitionRef, dict], items: tuple[MeasureItem, ...], *, version: str = V35,
) -> tuple[str, ...]:
    """只把本表的有序临时号交给操作声明，定义、角色与计算过程留在本地。"""
    numbers = {ref: n for n, ref in enumerate(refs, 1)}
    pairs = quantity_sources(refs, rows, items, version=version)
    codes = sorted((numbers[left], numbers[right]) for left, right in pairs)
    return tuple(f"{a}:{b}" for a, b in codes)


def match_output(ref: OutputRef, header: dict) -> bool:
    """仅从公开声明核对同主体时间筛选。实际适用期、规则正文和取证权限仍由执行端核实。"""
    inputs, name = header.get("inputs"), header.get("appliesAt")
    if (
        header.get("category") != "rule" or header.get("implementation") != {"kind": "expression"}
        or not isinstance(name, str) or not name.strip() or not isinstance(inputs, dict)
    ):
        return False
    parameter = inputs.get(name)
    output = header.get("outputs", {}).get(ref.key, {})
    return (
        isinstance(parameter, dict) and not parameter.keys() - {"type", "label", "source"}
        and parameter.get("type") == "timestamp" and isinstance(source := parameter.get("source"), dict)
        and len(source) == 1 and source.get("parameter") is True
        and output.get("type") == "boolean" and output.get("label") == ref.label
        and time_inputs(header) is not None
    )


def _result_names(entries, groups, items):
    """只用已签发的可见结果名。扣减列仍是明细属性，不能借口径权限发送公式或伪造输出。"""
    by_key = {(ref.kind, ref.ref): ref for ref in entries if isinstance(ref, DefinitionRef)}
    sources = defaultdict(set)
    for item in items:
        query = DefinitionRef(*item.ref)
        measure = item.definition["measure"]
        baseline, balance = measure.get("baseline", {}), measure.get("balance", {})
        for part, label in (("difference", baseline.get("differenceName")), ("balance", balance.get("name"))):
            if label:
                ref = MeasureResultRef(query, part, label)
                entries[ref] = _Entry(ref, "result", label, (), (query,))
        if balance:
            # 归属以声明为准。只投影本次可见且确实可查的关联，不能把核算依赖变成读取资格。
            for key in balance["deductions"]:
                column = by_key["property", key]
                groups[query].add(column)
                sources[column].add(query)
            if link := by_key.get(("linkType", measure["subjectLink"])):
                groups[query].add(link)
    return sources


def _scoped_sources(question, rows, entries):
    """只认原文中完整的短号片段。类型声明给出可能的编号列，不核准任何实例。"""
    # 单独的数量、日期和钟点不足以说明存在编号。全角字形仅在本地匹配，报文仍带原话。
    text = normalize("NFKC", question)
    codes = [Mention(m.start(), m.group()) for m in re.finditer(r"(?<![a-zA-Z0-9])[a-zA-Z]+[0-9][a-zA-Z0-9]*", text)]
    if not codes:
        return {}
    scoped = {}
    for ref, row in rows.items():
        if ref.kind != "objectType" or DefinitionRef(*ref) not in entries:
            continue
        spec = row.get("scopedIdentifier")
        marker = spec.get("separator") if isinstance(spec, dict) else None
        if type(marker) is str and len(marker) == 1 and marker in punctuation and any(
            valid_segment(text, word, marker) for word in codes
        ):
            scoped[ref.ref] = spec.get("code")
    return scoped


def _fragment_only(question, hits, entries, columns, edges, prompt_version):
    """判断原话是否仅有一处跨对象的共有片段。完整名称、独立依据和明确量值仍用原表。"""
    if any(entries[r].kind in ("measure", "result") for r in hits):
        return False
    # 函数和输出也可能只含同一片段。输出按所属函数的对象计，不多算一种归属。
    owners = {owner for ref in hits for owner in entries[source_ref(ref)].parents or (ref,)}
    if len(owners) < 2:
        return False
    if any(
        ref in hits and (row.get("role") in ("quantity", "amount") or "unitProperty" in row or "unit" in row)
        for own in columns.values() for ref, row in own
    ):
        return False
    # 只复核实际命中的名称。同一片段落到多个定义上，仍然只有一处依据。
    labels = defaultdict(set)
    for ref in hits:
        entry = entries[ref]
        for value in (entry.name, *entry.aliases, *(name for _, name in entry.directions)):
            if key := normalized(value):
                labels[key].add(ref)
    exact, fragments = _anchor_groups(question, labels, require_word=True, prefer_exact=True)
    # 第八版保留成对路径的优先级。新版中，两条路径恰好指向同一末端不能代替第二处原文依据。
    return not exact and len(fragments) == 1 and (
        prompt_version in CONNECTED_VERSIONS or not path_context(hits, entries, edges, columns)[1]
    )


def project_discovery(
    question: str, rows: dict[CatalogRef, dict], kinds: tuple[str, ...], items: tuple[MeasureItem, ...],
    max_names: int, max_bytes: int, *, partial: bool, can_expand: bool = False,
    first: tuple[LocalRef, ...] = (), requests: list[dict] | list[str] | None = None, prompt_version: str = V8,
    with_options: bool = False, seen_before: frozenset[LocalRef] = frozenset(), can_revisit: bool = True,
    prior_tables: tuple[tuple[LocalRef, ...], ...] = (), feedback: str | None = None,
) -> _Table | _Options | _Compared | _Matched | tuple[*_Matched, tuple[str, ...]] | str:
    """默认返回名称表和本地引用。签发时按版本附补看入口、比较路线、筛选输出号和量对。"""
    project = prepare_projection(
        question, rows, kinds, items, max_names, max_bytes, partial=partial, can_expand=can_expand,
        first=first, prompt_version=prompt_version, with_options=with_options, seen_before=seen_before,
        can_revisit=can_revisit, prior_tables=prior_tables, feedback=feedback,
    )
    return project if isinstance(project, str) else project(requests)


def prepare_projection(
    question, rows, kinds, items, max_names, max_bytes, *, partial, can_expand,
    first, prompt_version, with_options, seen_before, can_revisit, prior_tables, feedback,
):
    """按一次签发的完整目录与历史建索引。过宽后的单项试投共用它，每项仍独立校验整表资格。"""
    if type(prompt_version) is not str or prompt_version not in DISCOVERY_VERSIONS:
        return "invalid_config"
    if type(can_expand) is not bool or any(type(n) is not int or n < 1 for n in (max_names, max_bytes)):
        return "limit"
    max_names, max_bytes = min(max_names, discovery_name_limit(prompt_version)), min(max_bytes, 4096)
    if len(question.encode()) > max_bytes:
        return "limit"
    bounded = prompt_version in BOUNDED_VERSIONS
    finish = prompt_version in FINISH_VERSIONS
    usable = prompt_version in UNIFIED_VERSIONS
    by_owner = prompt_version == V38
    try:
        entries, columns, edges, groups, omitted = _measure_entries(rows, kinds, items, paths=True)
        sources = _result_names(entries, groups, items)
        if prompt_version in OBJECT_VERSIONS:
            definitions = {DefinitionRef(*r): row for r, row in rows.items()}
        # 依赖只在本地保护已有列，不增加首表或外发字段。旧版保留原补看分组。
        declared = {
            DefinitionRef(*item.ref): {r.ref for r in item.requires if r.kind == "property"} for item in items
        } if usable else None
        inputs = connected_selection.function_links(
            rows, entries, edges, declared=declared,
        ) if prompt_version in RELATED_VERSIONS else {}
        recover = prompt_version in ELIGIBLE_VERSIONS
        if recover:
            # 同一判断的可筛时刻整组出现。只看可能缺值的实绩列会漏掉尚未发生的记录。
            for fn in {r.function for r in entries if isinstance(r, OutputRef)}:
                owner, = entries[fn].parents
                clocks = {r for r, row in columns[owner.ref] if connected_selection.filterable_time(row)}
                if clocks:
                    inputs.setdefault(fn, set()).update(clocks)
        connected = prompt_version in COMPARISON_VERSIONS
        scoped = _scoped_sources(question, rows, entries) if not first or connected else {}
        # 编号在这里是可供提议的名称。能否筛选、按什么范围查，仍由取证端另行核实。
        codes = {
            entries[r].parents[0]: r for owner, own in columns.items() for r, row in own
            if r.ref == scoped.get(owner) and row.get("baseType") == "string" and row.get("role") == "code"
        } if scoped and connected else {}
        partial |= omitted
        index = None
        if prompt_version in NARROW_VERSIONS and first:
            index = connected_selection.expansion_index(question, entries, inputs)

        @cache
        def overview():
            # 不按目录排列截断。操作与全部归属放不下时，仍可从完整的类型表重新点选。
            def render(refs):
                return _render(question, entries, refs, partial, max_names, max_bytes, by_owner=by_owner)

            types = {r for r, e in entries.items() if e.kind == "objectType"}
            operations = {r for r, e in entries.items() if e.kind in ("measure", "function")}
            if recover:
                results = {r for r in entries if isinstance(r, MeasureResultRef)}
                outputs = {r for r in entries if isinstance(r, OutputRef)}
                for group in (results | outputs, results, outputs):
                    if group and (table := render(types | operations | group)):
                        return table
            return render(types | operations) or render(types)

        @cache
        def options_for(table, prior=frozenset(), *, revisit=True, history=prior_tables):
            # 首表补入的短号邻居只用于首选。补看能否增加名称，按补包实际使用的声明核对。
            def choices(refs, seen):
                return connected_selection.expansion_options(
                    question, entries, columns, edges, groups, refs, seen_before=seen, inputs=inputs,
                    all_times=prompt_version in SEMANTIC_VERSIONS, index=index,
                    history=history if by_owner else None, max_names=max_names,
                )

            broad = overview() if bounded else None
            broad_refs = set(broad[1]) if broad else set()
            # 模型只能引用本轮的定义。局部表和首次到达的概况都允许重组已看过的列、边或输出。
            # 仅重访同一张概况时排除已经看过的入口，给模型改选的机会。
            local = finish and set(table) != broad_refs
            if finish and not any(set(t) == broad_refs for t in history):
                prior = frozenset()
            options = tuple(f"{kind}/{i}" for i, kind in choices(table, frozenset() if local else prior))
            if broad and broad_refs.difference(table):
                # 已看过概况时，只有仍能从中改选未看的定义、且来得及再选时才允许返回。
                visited = prior.union(table)
                new = broad_refs - visited
                # 新版概况若只有新标题，还得留一轮展开。可直接提交的新口径或输出不受此限。
                if by_owner:
                    new = {r for r in new if entries[r].kind in ("measure", "result", "output")}
                if new or revisit and choices(broad[1], visited):
                    return (*options, "overview")
            return options

        @cache
        def comparison_context():
            if prompt_version not in SEMANTIC_VERSIONS:
                return None, ()
            return _other_amounts(entries, definitions), _previous_comparisons(entries, first, rows)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return "incomplete"

    def project(requests):
        options = ()
        if requests is not None:
            # 核对发出选择时的反馈与原始数组，换表或合并重复入口后再核会漏掉超额选择。
            allowed = options_for(first, seen_before) if prompt_version in SCOPED_VERSIONS else ()
            if not valid_expansion(
                requests, len(first), prompt_version=prompt_version, expansion_options=allowed, feedback=feedback,
            ):
                return "invalid_proposal"
            if bounded and requests == ["overview"]:
                selected = overview() or "limit"
            else:
                if prompt_version in SCOPED_VERSIONS:
                    requests = [dict(entry=n, kind=k) for n, k in expansion_pairs(requests, prompt_version=prompt_version)]
                args = question, entries, columns, edges, groups, first, requests, partial, max_names, max_bytes
                keep_neighbors = prompt_version in TOOL_FEEDBACK_VERSIONS
                if connected:
                    amounts, comparisons = comparison_context()
                    selected = connected_selection.project_connected(
                        *args, inputs=inputs, declared=declared, history=prior_tables, codes=codes,
                        recover=recover, other_amounts=amounts, comparisons=comparisons,
                        index=index, merge_covered=prompt_version in NARROW_VERSIONS, by_owner=by_owner,
                    )
                elif requests[0]["kind"] == "details":
                    selected = connected_selection.project_details(
                        *args, keep_neighbors=keep_neighbors, distinguish_limit=finish, inputs=inputs, declared=declared,
                    )
                else:
                    selected = connected_selection.project_expansion(
                        *args, keep_neighbors=keep_neighbors, inputs=inputs, usable=usable,
                    )
                # 两种申请都已核实相对当前表的实质新增。第十六版由预览按历史整表和选项防止循环。
                if (
                    bounded and not finish and not isinstance(selected, str)
                    and not set(selected[1]).difference(first, seen_before)
                ):
                    return "no_new_names"
        else:
            selected = _first_table(
                question, scoped, codes, entries, columns, edges, {r: set(g) for r, g in groups.items()}, sources, inputs,
                partial, max_names, max_bytes, can_expand, prompt_version, broad=overview() if recover else None,
            )
            if bounded and can_expand and selected == "limit":
                selected = overview() or "limit"
        if isinstance(selected, str):
            return selected
        pairs = matches = quantities = None
        if prompt_version in ACTION_VERSIONS:
            # 补看试装后仍按签发的最终表核准比较资格。旧版超限不改选。
            payload = json.loads(selected[0])
            if connected:
                pairs = eligible_pairs(payload["names"], selected[1], rows)
            if prompt_version in OBJECT_VERSIONS:
                # 只筛本表的匹配资格。跨对象判断仍可作为主项，并沿已声明的关系跟进。
                matches = tuple(
                    n for n, ref in enumerate(selected[1], 1)
                    if isinstance(ref, OutputRef) and match_output(ref, definitions[ref.function])
                )
                if prompt_version in ELIGIBLE_VERSIONS:
                    quantities = quantity_pairs(selected[1], definitions, items, version=prompt_version)
            menu = available.derive(
                payload["names"], version=prompt_version, comparison_pairs=pairs, match_outputs=matches,
                quantity_pairs=quantities,
            )
            if prompt_version == V13 and with_options and can_expand and requests is None and payload["partial"]:
                options = options_for(selected[1])
            if bounded and with_options and can_expand and payload["partial"]:
                # 点回具体定义时用新表提交。概览即使已有口径，也要保留改选未见入口的机会。
                revisit = (
                    prompt_version in EXECUTABLE_VERSIONS and requests is not None and requests != ["overview"]
                    and menu.operations != ("unknown",)
                    and any(set(selected[1]) == set(prior) for prior in prior_tables)
                    and not (recover and available.is_overview(
                        payload["names"], version=prompt_version, can_expand=can_expand,
                    ))
                )
                if not revisit:
                    options = options_for(
                        selected[1], seen_before.union(first), revisit=can_revisit, history=(*prior_tables, first),
                    )
            if finish and with_options and not options and menu.operations == ("unknown",):
                # 只有类型或裸函数的概况需要后续点选。不能再选时保留上一张可用表，首包则直接停止。
                return "no_new_names" if first else "unresolved"
        if not with_options:
            return selected
        if quantities is not None:
            return (*selected, options, pairs, matches, quantities)
        if matches is not None:
            return (*selected, options, pairs, matches)
        return (*selected, options, pairs) if pairs is not None else (*selected, options)

    def checked(requests):
        try:
            return project(requests)
        except available.RouteLimit:
            return "limit"
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return "incomplete"

    return checked


def _first_table(
    question, scoped, codes, entries, columns, edges, groups, sources, inputs, partial, max_names, max_bytes, can_expand,
    prompt_version, *, broad=None,
):
    """沿用各版的首表选择，在本地副本上补入短号依赖。"""
    by_owner = prompt_version == V38
    if scoped:
        for query, deps in groups.items():
            owner, = entries[query].parents
            deps.update(ref for ref, edge in edges.items() if _upstream(edge, owner.ref) in scoped)
    # 直接点明判断时也可一次给全来源。函数输入来自发布声明，不套用口径的短号邻居选择。
    groups.update(inputs)
    # 只有局部属性或一条边常常不足以表示所求。尽量把可供补看的类型和操作一起交出。
    overview = {r for r, e in entries.items() if e.kind in ("objectType", "measure", "function")}
    for index, (anchors, values) in enumerate(_projections(question, entries, columns, edges, True)):
        # 只按首次完整命中判断。之后为限额省去附带列，不能反过来当成原问只给了弱线索。
        if index == 0:
            if not anchors and broad:
                return broad
            prefer_overview = can_expand and (
                not anchors or _fragment_only(question, anchors, entries, columns, edges, prompt_version)
            )
            judgments = {r for r in anchors if entries[r].kind in ("function", "output")}
        roots = {source_ref(r) for r in anchors}
        # 只命中明细扣减列也应看到实际使用它的口径。不能把该列当成用户所求的全部结果。
        roots.update(query for r in anchors for query in sources.get(r, ()))
        roots.update(r for r in entries if isinstance(r, MeasureResultRef) and r.query in roots)
        scope = set()
        if codes and anchors:
            subjects = {owner for r in roots for owner in entries[source_ref(r)].parents or (r,)}
            scope = connected_selection.scoped_columns(entries, edges, codes, subjects)
        selected = _select(
            question, entries, partial, max_names, max_bytes, groups=groups,
            values=values | scope, anchors=anchors | roots, by_owner=by_owner,
        )
        if isinstance(selected, str):
            continue
        _, table = selected
        # 收缩后随主体补入的口径不能代替原先命中的判断。判断仍能完整入表时保留一次提议。
        if (
            not any(entries[r].kind in ("measure", "function", "output", "result") for r in anchors)
            or prefer_overview and not judgments.issubset(table)
        ):
            if prefer_overview and broad and (expanded := _render(
                question, entries, set(table).union(broad[1]), partial, max_names, max_bytes, by_owner=by_owner,
            )):
                return expanded
            richer = _render(question, entries, set(table) | overview, partial, max_names, max_bytes, by_owner=by_owner)
            if richer:
                return richer
            if prefer_overview:
                break
        return selected
    if prefer_overview:
        return broad or _render(question, entries, overview, partial, max_names, max_bytes, by_owner=by_owner) or "limit"
    # 明确说出了多个端点时，未点名的检索列可能盖过所求。保留全部命中及实际可达路径，
    # 只有模型另行点名时才补看这些端点下的属性，绝不按顺序截掉同级竞争。
    extra, _ = path_context(anchors, entries, edges, columns)
    return _select(
        question, entries, partial, max_names, max_bytes, groups=groups, values=extra | scope, anchors=anchors | roots,
        by_owner=by_owner,
    )
