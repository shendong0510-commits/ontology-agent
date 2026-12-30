"""从本轮独立名称表恢复全部所求。多值关联只形成候选，发布结果只回到原查询。"""

from dataclasses import replace

from ontology_agent.adapters.models.available import FACT_VERSIONS
from ontology_agent.adapters.models.protocol import (
    COMPARISON_VERSIONS, COMPLETE_VERSIONS, CONCISE_VERSIONS, DECLARED_VERSIONS, ELIGIBLE_VERSIONS,
    EXECUTABLE_VERSIONS, NARROW_VERSIONS, OBJECT_VERSIONS, RELATED_VERSIONS, V38,
)
from ontology_agent.adapters.platform import CatalogRef, MeasureItem
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .comparison_routes import aligned
from .discovery_names import match_output, quantity_sources
from .fact_paths import directed_steps, unique_step
from .ground_claims import claim_reading, pending_claim
from .local_goals import ProposedGoal, ProposedPath, valid_dependencies
from .local_names import LocalRef, MeasureResultRef, OutputRef
from .measure_names import _text_column, _upstream
from .path_goals import _resolve_goals, _supports
from .proposed_scope import ProposedPhrase, _labels
from .shared_scope import ENOUGH, amount_columns, clock_scope, difference_condition, difference_source, shared_goals


def _owner(goal: ProposedGoal, rows, measures) -> str | None:
    """按操作核实目标种类及其归属。差额与余额同名也必须区分原件内的具体结果。"""
    target = goal.target
    if goal.operation in ("collect", "compare") and isinstance(target, DefinitionRef) and target.kind == "objectType":
        return target.ref
    if goal.operation == "read" and isinstance(target, DefinitionRef) and target.kind == "property":
        return rows[target]["objectType"]
    if goal.operation == "judge" and isinstance(target, OutputRef):
        return rows[target.function]["objectType"]
    if goal.operation == "measure" and goal.measure in measures:
        measure = measures[goal.measure].definition["measure"]
        if isinstance(target, MeasureResultRef):
            names = {
                "difference": measure.get("baseline", {}).get("differenceName"),
                "balance": measure.get("balance", {}).get("name"),
            }
            if not target.label or target.label != names.get(target.part):
                return None
        elif target != goal.measure:
            return None
        return measure["subject"]
    return None


def _declared_goal(goal: ProposedGoal, table, rows, measures, *, selection=False) -> ProposedGoal | None:
    """只补回限定已指明的唯一关系。整组读列和规则筛选按当前获准目录核实，旧版仍须在表内。"""
    if goal.paths or goal.operation not in ("read", "measure", "judge"):
        return goal
    owner = _owner(goal, rows, measures)
    if not owner:
        return None
    if goal.operation == "judge" and not selection:
        # 聚合规则已有具名输入，沿用后继核验，不能把输入关系改成普通短号定位。
        fields = rows[goal.target.function].get("inputs", {})
        if not isinstance(fields, dict):
            return None
        for field in fields.values():
            source = field.get("source") if isinstance(field, dict) else None
            if not isinstance(source, dict) or "aggregate" in source:
                return goal

    ends = set()
    for phrase in goal.support:
        origins = {
            rows[r]["objectType"] if r.kind == "property" else r.ref for r in phrase.candidates
            if isinstance(r, DefinitionRef) and r.kind in ("objectType", "property")
        }
        if len(origins) > 1 and not (selection and phrase.role == "time"):
            return None
        ends.update(origins)
    ends.discard(owner)
    if not ends:
        return goal
    if len(ends) != 1:
        return None
    upper, = ends
    listed = rows if selection else set(table.values())
    types = {r.ref: r for r in listed if isinstance(r, DefinitionRef) and r.kind == "objectType"}
    if owner not in types or upper not in types:
        return None
    edges = directed_steps(rows)
    # 用编号找一批关联行时从编号端查到所求列。普通上游限定仍从列所属端核对单值归属。
    start, end = types[owner], types[upper]
    identifier = rows[end].get("scopedIdentifier") if selection else None
    anchored = (
        goal.operation == "read" and isinstance(identifier, dict)
        and any(p.role == "reference" and any(
            r == end or isinstance(r, DefinitionRef) and r.kind == "property" and r.ref == identifier.get("code")
            for r in p.candidates
        ) for p in goal.support)
    )
    if anchored:
        start, end = end, start
    try:
        hop = unique_step(start, end, edges, owner_rows=None if anchored or goal.expected is not None else rows)
    except QuantityGap:
        return None
    if hop.relation not in listed:
        return None
    if goal.operation == "judge" and not selection:
        # 判断从已核短号查回主体。单值归属本身不证明另一方向也开放。
        reverse = next((h for h in edges if h.relation == hop.relation and h.start == hop.end), None)
        if not reverse:
            return None
        hop = reverse
    path = ProposedPath(hop.start, (hop,), inferred=True)
    return replace(goal, paths=(path,), relation=hop.relation if hop.single_valued else None)


def _match_goals(batch, bound, table, rows, measures, version) -> tuple[ProposedGoal, ...] | None:
    """在原回包顺序上附加每项期望，再核对同一函数、同一批范围和正式布尔输出。"""
    mode, values = batch["match"]
    if (version not in OBJECT_VERSIONS or batch["combine"] != "separate" or batch.get("dependencies")
            or not bound or len(values) != len(bound) or mode not in ("all", "any")):
        return None
    goals = tuple(replace(g, expected=value, match_combine=mode) for g, value in zip(bound, values, strict=True))
    if not valid_dependencies(goals):
        return None
    if not all(match_output(goal.target, rows[goal.target.function]) for goal in goals):
        return None
    # 范围和路线只在原件中出现一次。独立核准后分给各输出，避免走单笔判断或后继推断。
    first = _declared_goal(goals[0], table, rows, measures, selection=True)
    if not first or not _valid_goal(first, rows, measures, {}, {}, version):
        return None
    return tuple(replace(g, paths=first.paths, relation=first.relation)
                 for g in sorted(goals, key=lambda g: g.focus.mention.start))


def scoped_goals(goals: tuple[ProposedGoal, ...], rows, measures) -> tuple[ProposedGoal, ...]:
    """两个所求都引用同一限定时，仅在有共同单值上游、且原词唯一指明所属端时分清作用域。

    例如截止列限制申请，快照列另有时点。此处只给核验器划分工作，等待与恢复仍绑定整份原提议。
    """
    # 首问和补答都从原提议核准两端。只替换供核验的副本，未决状态和原始方向保留在等待指纹中。
    goals = shared_goals(goals, rows, measures) or goals
    if {g.operation for g in goals} != {"measure", "read"}:
        return goals
    owners = [_owner(g, rows, measures) for g in goals]
    if None in owners or len(set(owners)) != 2:
        return goals
    ends = [
        {p.end for p in g.paths if len(p.steps) == 1 and p.start.ref == src and p.steps[0].single_valued}
        for g, src in zip(goals, owners)
    ]
    if not set.intersection(*ends):
        return goals

    def local(phrase, src):
        if len(phrase.candidates) != 1:
            return True
        ref, = phrase.candidates
        if not isinstance(ref, DefinitionRef) or ref.kind not in ("objectType", "property"):
            return True
        owner = ref.ref if ref.kind == "objectType" else rows[ref]["objectType"]
        return owner == src or not any(
            owner == other and phrase in g.support for g, other in zip(goals, owners)
        )

    return tuple(replace(g, support=tuple(p for p in g.support if local(p, src))) for g, src in zip(goals, owners))


def _rule_scope(judge: ProposedGoal, rows) -> tuple[DefinitionRef, set[DefinitionRef]] | None:
    """核实短号所属端和判据的单值输入。经判断主体的每一步都必须是已声明的角色。"""
    from .successor_goals import _sources

    try:
        edges = directed_steps(rows)
        inputs, _ = _sources(judge, rows, edges)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    origins = [h for h in inputs.values() if isinstance(rows[h.end].get("scopedIdentifier"), dict)]
    if len(origins) != 1 or not origins[0].single_valued:
        return None
    back, = origins
    links = [h for h in edges if {h.start, h.end} == {back.start, back.end}]
    if len(links) != 2 or any(h.relation != back.relation for h in links):
        return None
    # 从编号端反查主体，再从主体按正式输入读值。不可把同端的另一角色当成这条声明。
    allowed = {*links, *inputs.values()}
    if any(step not in allowed for path in judge.paths for step in path.steps):
        return None
    return back.end, {h.end for h in inputs.values() if h.single_valued}


def _successor_scope(goals: tuple[ProposedGoal, ...], rows, *, version: str) -> tuple[ProposedGoal, ...] | None:
    """集合与判断共用的声明起点也可限定后继。签发实际键时仍须核对规则的真实出站端。"""
    from .successor_goals import _attached_subject, asks_collection, shared_predicate

    judges = [g for g in goals if g.operation == "judge" and isinstance(g.target, OutputRef)]
    if len(judges) != 1:
        return goals
    judge, = judges
    header = rows[judge.target.function]
    owner = header["objectType"]
    collection = any(g.operation == "collect" for g in goals)
    follow = any(g.depends_on == judge.target for g in goals)
    implicit = version in RELATED_VERSIONS and (
        not judge.paths or version in CONCISE_VERSIONS and (collection or follow)
        or asks_collection(judge, header, version)
    )
    if not collection and not implicit:
        return goals
    # 允许从任一侧写出同一条关系。不能把额外条件随短号一起从后继的约束中拿掉。
    scoped = {}
    for g in goals:
        if g is judge or g.operation == "collect":
            for path in g.paths:
                hop = path.steps[0]
                if owner not in (hop.start.ref, hop.end.ref):
                    continue
                root = hop.start if hop.end.ref == owner else hop.end
                if isinstance(rows[root].get("scopedIdentifier"), dict):
                    scoped.setdefault(root, set()).update(g.support)
    inputs = set()
    if implicit and any(p.role == "reference" for p in judge.support) and (
        not scoped or version in EXECUTABLE_VERSIONS and any(p.role == "subject" for p in judge.support)
    ):
        # 只核实短号所属端，不替模型补路径。不能因未写候选号而跳过关联判断的方向冲突。
        if declared := _rule_scope(judge, rows):
            root, inputs = declared
            scoped.setdefault(root, set()).update(judge.support)
        elif not scoped and (collection or follow):
            return None
    if len(scoped) != 1:
        return goals
    (root, support), = scoped.items()
    candidates = {root} | {r for r in rows if r.kind == "property" and rows[r]["objectType"] == root.ref
                           and (r.ref == rows[root]["scopedIdentifier"].get("code") or rows[r].get("role") == "name")}
    # 仅在核对字段归属的副本中单列共用判据。交回原提议，后续仍须核实完整原词和已选路线。
    pair = shared_predicate(goals, judge, version=version)
    if pair:
        # 路线可能只附在集合上。起点仍由同一个判断的编号限定，不要求两处重复抄录。
        support.update(judge.support)
    shared = {p for p in support if p.role in ("subject", "reference") and p.candidates <= candidates}
    if version in EXECUTABLE_VERSIONS:
        # 只在归属校验副本中扣除已声明的对象。原词留给取证端核对角色，不能连带放过该端的列或条件。
        shared.update(p for p in judge.support if p.role == "subject" and len(p.candidates) == 1
                      and p.candidates <= inputs)
    predicate = None
    if pair:
        remaining = set(judge.support) - shared - {pair[0]}
        if not collection and (subject := _attached_subject(judge)) and len(subject.candidates) == 1:
            # 只认明确指向判断主体的提示。主体仍参加归属检查，取证前再按原文核实是否紧邻。
            ref, = subject.candidates
            if isinstance(ref, DefinitionRef) and ref.kind == "objectType" and ref.ref == owner:
                remaining.discard(subject)
        if not remaining:
            predicate = pair[0]
    checked = []
    for goal in goals:
        local = goal is judge or goal.operation in ("collect", "read") and goal.paths and all(
            p.start.ref == owner for p in goal.paths
        )
        # 同位条件是另一项已明确提议的判断，不能把布尔输出当作本端的普通属性筛选。
        terms = tuple(
            p for p in goal.support if p != predicate and not (local and p in shared)
            and not (goal.operation in ("collect", "unknown") and p.role == "condition"
                     and p.mention == judge.focus.mention and p.candidates <= {judge.target})
        )
        checked.append(replace(goal, support=terms) if terms != goal.support else goal)
    return tuple(checked)


def _touches(path, owner):
    """两跳共用的中间主体也有归属。原件保留每一跳的顺序和方向，不能替换成可达的别条边。"""
    return path.start.ref == owner or any(step.end.ref == owner for step in path.steps)


def missing_comparison(goals: tuple[ProposedGoal, ...], version: str | None) -> bool:
    """只有一个比较所求时，才按完整目录查另一端。保留原配对供确认和补答重核。"""
    main = [g for g in goals if g.intent not in ("detail", "related")]
    if version not in FACT_VERSIONS or not main:
        return False
    source = main[0]
    if (source.operation != "measure" or source.gap != "none" or not isinstance(source.target, MeasureResultRef)
            or source.target.part != "difference" or not ENOUGH.fullmatch(source.focus.mention.text)):
        return False
    if len(main) == 1:
        return source.focus.candidates == {source.target}
    if version not in NARROW_VERSIONS or len(main) != 2:
        return False
    # 同一口径下的量即使各有发布名称，也不能互作独立来源。另有报数、范围或追问时不得合并。
    peer = main[1]
    return (
        source.measure == peer.measure and not source.claims and source.focus.candidates == {source.target, peer.target}
        and peer == replace(source, target=peer.target, intent="pair", depends_on=source.target)
        and not any(g.depends_on == peer.target for g in goals)
    )


def comparison_pair(goals, rows, measures, scopes, *, version) -> tuple[ProposedGoal, ...] | None:
    """从完整目录找有独立范围的另一项量。只生成核验副本，补答时仍从原提议重建。"""
    source = next(g for g in goals if g.operation == "measure")
    owner = _owner(source, rows, measures)
    if not owner:
        return None
    edges = directed_steps(rows)
    uppers = {h.end for h in edges if h.start.ref == owner and h.single_valued}
    peers = {h.start.ref for h in edges if h.end in uppers and h.single_valued and h.start.ref != owner}
    # 不能靠部署权限排掉同样适用的量。后续仍要将另一侧的原词落实到实际检索列。
    peers &= {row["objectType"] for r, row in rows.items() if r.kind == "property"
              and _text_column(row, upstream=False)}
    amounts = amount_columns(rows, peers)
    if len(amounts) != 1:
        return None
    amount, = amounts
    peer = rows[amount]["objectType"]
    common = {h.end for h in edges if h.start.ref == peer and h.end in uppers and h.single_valued}
    if len(common) != 1 or not (rows[amount].get("unit") or rows[amount].get("unitProperty")):
        return None
    focus = replace(source.focus, candidates=frozenset({source.target, amount}))
    left = replace(source, focus=focus)
    right = replace(left, operation="read", target=amount, intent="pair", depends_on=source.target)
    # 只替换核验副本里的同源量，附属追问仍指向原主量。
    later = tuple(g for g in goals if g.intent in ("detail", "related"))
    return _pair_goals((left, right, *later), rows, measures, scopes, version=version)


def _pair_goals(goals, rows, measures, scopes, *, version) -> tuple[ProposedGoal, ...] | None:
    """按声明拆分合写的两量。只分派原有路径，未指定的边仍由取证端按完整目录核实。"""
    from .batch_terms import split_report

    result = list(goals)
    for index, paired in enumerate(goals):
        if paired.intent != "pair":
            continue
        first = next(i for i, g in enumerate(goals) if g.target == paired.depends_on)
        source = goals[first]
        if (source.focus, source.paths, source.support, source.claims) != (
            paired.focus, paired.paths, paired.support, paired.claims,
        ):
            # 已分写的各项按原件分别核实，不能从另一项目标挪入定位条件。
            continue
        pair = source, paired
        owners = [_owner(g, rows, measures) for g in pair]
        if None in owners:
            return None
        routes = [tuple(p for p in source.paths if _touches(p, owner)) for owner in owners]
        # 同一声明的差额与扣减列定位同一批主体。明细边只归扣减端，不能当作主量的额外筛选。
        component = False
        difference = None
        reported_unit = None
        for i, g in enumerate(pair):
            if g.measure is None or pair[1 - i].operation != "read":
                continue
            spec = measures[g.measure].definition["measure"]
            if pair[1 - i].target.ref in spec.get("balance", {}).get("deductions", ()):
                component = True
                if isinstance(g.target, MeasureResultRef) and g.target.part == "difference":
                    difference = g.target
                    if len(spec["balance"]["deductions"]) == 1 and (parts := split_report(g, measures[g.measure])):
                        reported_unit = parts[-1]
                owners[1 - i] = owners[i]
                routes[i] = tuple(p for p in routes[i] if p.steps[-1].relation.ref != spec["subjectLink"])
        if set(source.paths) != set().union(*routes):
            return None

        domains = []
        for owner, paths in zip(owners, routes):
            domain = {owner, *(r.ref for p in paths for step in p.steps for r in (step.start, step.end))}
            domain.update(upper for ref, row in rows.items() if ref.kind == "linkType"
                          and (upper := _upstream(row, owner)))
            domains.append(domain)
        same = owners[0] == owners[1]
        if same:
            domains = [set.union(*domains)] * 2
        # 两端合写时，空提示不代表范围缺失。先保留共同原词，等能核对分组展示权和快照归属再分列。
        joint = difference_source(pair, measures, offer=True) if version in COMPLETE_VERSIONS and not same else None
        support, claims = ([], []), ([], [])
        for phrase in source.support:
            # 已明确指向派生差额的报数没有源列可筛。保留原词，交两端的声明与原文核验。
            if (version in EXECUTABLE_VERSIONS and difference and phrase.role == "quantity"
                    and phrase.candidates == {difference}):
                for side in claims:
                    side.append(phrase)
                continue
            if joint and difference_condition(joint[0], phrase):
                support[pair.index(joint[0])].append(phrase)
                continue
            shared = same or joint and not phrase.candidates
            sides = (0, 1) if shared else _condition_sides(phrase, owners, domains, routes, rows)
            if not sides:
                return None
            for i in sides:
                support[i].append(phrase)
        for phrase in source.claims:
            # 同一口径的全额追问共用原报数。独立的两量必须能核准陈述到底属于哪一端。
            # 基准与明细的单位列分属两端。只有已核准的单位片段可以依据共同声明归属。
            sides = [i for i, g in enumerate(pair)
                     if phrase == reported_unit or _claim(phrase, g, rows, measures, domains[i])]
            selected = [i for i, g in enumerate(pair) if g.target in phrase.candidates]
            if selected and not component:
                if len(selected) != 1 or selected[0] not in sides:
                    return None
                sides = selected
            elif joint and phrase.role == "condition" and phrase.candidates <= {joint[1]}:
                # 即使另列了差额原词，也只供同一口径核名，不能用作快照的筛选条件。
                sides = [pair.index(joint[0])]
            if not sides or len(sides) > 1 and not same:
                return None
            for i in (0, 1) if component else sides:
                claims[i].append(phrase)
        for i, pos in enumerate((first, index)):
            paths = routes[i]
            step = paths[0].steps[0] if len(paths) == 1 and len(paths[0].steps) == 1 else None
            result[pos] = replace(pair[i], support=tuple(support[i]), claims=tuple(claims[i]), paths=paths,
                                  relation=step.relation if step and step.single_valued else None)
            # 联合核过的报数仍在原提议里。范围只给这一个目标，不能授予同列的其他独立请求。
            scopes[result[pos]] = domains[i]
    return tuple(result)


def _condition_sides(phrase, owners, domains, routes, rows):
    """同一上游可同时限定两量。不同端都有相容的独立列时，不能把同一值任选一端或同时施加。"""
    if phrase.candidates:
        types = set()
        for ref in phrase.candidates:
            if not isinstance(ref, DefinitionRef):
                return ()
            if ref.kind == "linkType":
                if len(phrase.candidates) != 1:
                    return ()
                return [i for i, paths in enumerate(routes) if any(
                    step.relation == ref for p in paths for step in p.steps
                )]
            types.add(rows[ref]["objectType"] if ref.kind == "property" else ref.ref)
    else:
        text = normalized(phrase.mention.text)
        types = {r.ref for r in rows if r.kind == "objectType" and text in _labels(rows[r])}
        if not types:
            def fits(row):
                owner = row["objectType"]
                if phrase.role == "time":
                    return row.get("filterable") and row.get("baseType") in ("timestamp", "date")
                if phrase.role == "quantity":
                    return row.get("baseType") in ("decimal", "integer")
                return _text_column(row, upstream=owner not in owners)

            available = set.union(*domains)
            types = {row["objectType"] for r, row in rows.items() if r.kind == "property"
                     and row["objectType"] in available and fits(row)}
    return [i for i, domain in enumerate(domains) if types <= domain] if len(types) == 1 else ()


def _valid_goal(goal: ProposedGoal, rows, measures, subjects, scopes, version) -> bool:
    """关联可以从目标出发限定它，或从已指明的对象走向它。禁止夹带与所求无关的另一条路径。"""
    scope = scopes.get(goal)
    paths = goal.paths
    owners = {r.ref for p in paths for step in p.steps for r in (step.start, step.end)}
    shared = ()
    if goal.target is None:
        # 未解项仍保留原话和缺口，不借缺口给其他目标增加限制。
        if goal.gap == "none":
            return False
        if not paths:
            return True
    else:
        owner = _owner(goal, rows, measures)
        if owner is None:
            return False
        # 共用起点时，一条路径确定所求，其他路径可限定同一批起点。也允许从多个起点指向同一所求。
        quantity = version in CONCISE_VERSIONS and (
            goal.operation == "measure"
            or goal.operation == "read" and rows[goal.target].get("baseType") in ("decimal", "integer")
        )
        # 判断挂在中间主体时也要保留原方向与两条边，供取证前按正式输入逐步核实。
        middle = quantity or version in DECLARED_VERSIONS and goal.operation == "judge"
        related = [_touches(p, owner) if middle else owner in (p.start.ref, p.end.ref) for p in paths]
        if paths and (not any(related) or not all(related) and len({p.start for p in paths}) != 1):
            return False
        owners.add(owner)
        if goal.operation == "compare":
            left, right = paths
            if left.start != right.start or left.end != right.end or left.end != goal.target or left == right:
                return False
            shared = subjects.get(left.start, ())
        elif goal.operation == "collect" and not paths and goal.gap == "none":
            return False
        elif version == V38 and goal.operation == "measure":
            goal = replace(goal, support=tuple(clock_scope(p, owner) for p in goal.support))

    if scope is not None:
        return _supports(goal, rows, scope, shared)
    return _supports(goal, rows, owners, shared) and all(_claim(p, goal, rows, measures, owners) for p in goal.claims)


def _claim(phrase, goal, rows, measures, owners) -> bool:
    """陈述只用于指定需要核实的内容，不能转成筛选，也不能把别的口径或不相连的列挂上来。"""
    declaration = measures[goal.measure].definition["measure"] if goal.measure in measures else {}
    deductions = declaration.get("balance", {}).get("deductions", ())
    for ref in phrase.candidates:
        if ref == goal.target or ref == goal.measure:
            continue
        if isinstance(ref, MeasureResultRef) and ref.query == goal.measure:
            continue
        if not isinstance(ref, DefinitionRef):
            return False
        if ref.kind == "property":
            # 用户可以猜测已经发布的某项扣减解释了差额。即使未申请遍历明细，也能保留该猜测。
            if rows[ref]["objectType"] in owners or ref.ref in deductions or ref.ref == declaration.get("quantity"):
                continue
        if ref.kind != "objectType" or ref.ref not in owners:
            return False
    return True


def bind_discovery(
    batch: dict, phrases: tuple[ProposedPhrase, ...], table: dict[int, LocalRef],
    visible: dict[CatalogRef, dict], items: tuple[MeasureItem, ...], *, version: str,
) -> tuple[ProposedGoal, ...] | None:
    """只绑定最后一次完整回复。任一目标不成立就不交出其余目标。"""
    rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
    measures = {DefinitionRef(*item.ref): item for item in items}
    resolved = _resolve_goals(batch, phrases, table, rows, discovery=True)
    if resolved is None:
        return None
    original, subjects = resolved
    if "match" in batch:
        return _match_goals(batch, original, table, rows, measures, version)
    # 还原器的序号只在本批有效。先按原回包顺序绑定，之后补答、回看只用稳定目标引用。
    bound = list(original)
    for index, intent, source in batch.get("dependencies", ()):
        if (
            version not in RELATED_VERSIONS or type(index) is not int or not 0 <= index < len(bound)
            or bound[index].intent or type(source) is not int or source not in table
        ):
            return None
        goal, primary = bound[index], table[source]
        if intent == "pair":
            if version in ELIGIBLE_VERSIONS:
                # 不能用旧表里恰好相同的临时号跨表，追问所指的主量也必须与签发方向一致。
                pair = primary, goal.target
                if pair not in quantity_sources(pair, rows, items, version=version):
                    return None
            elif any(
                isinstance(r, DefinitionRef) and r.kind == "property"
                and rows[r].get("baseType") not in ("decimal", "integer") for r in (goal.target, primary)
            ):
                return None
        bound[index] = replace(goal, intent=intent, depends_on=primary)
    goals = tuple(sorted(bound, key=lambda g: g.focus.mention.start))
    if not valid_dependencies(goals):
        return None
    # 同源的各对可能经不同的一对多首跳，单独能读也不能拼成同一批。逐路提交仍须核实整对。
    comparisons = tuple(g.paths for g in goals if g.operation == "compare")
    if version in COMPARISON_VERSIONS and comparisons:
        if not aligned(comparisons, rows):
            return None
    elif len({p.start for pair in comparisons for p in pair}) > 1:
        return None
    offered = missing_comparison(goals, version)
    proposed = goals
    if version in OBJECT_VERSIONS and goals and all(g.operation == "read" and not g.intent for g in goals):
        # 各列按自己的原词核对，绝不把一列的筛选补到另一列；是否同行由集合计划复核。
        goals = tuple(_declared_goal(g, table, rows, measures, selection=True) for g in goals)
        if None in goals:
            return None
    elif not offered and version in FACT_VERSIONS and len(goals) == 1:
        # 从第二十四版开始，单项目标可省略已由当前本体唯一确定的关系。
        # 数量口径已经确定主体，限定点明的上游可在完整目录核准，不能用小表的遗漏排除它。
        goal = _declared_goal(
            goals[0], table, rows, measures, selection=version == V38 and goals[0].operation == "measure",
        )
        if goal is None:
            return None
        if version in OBJECT_VERSIONS and goal.operation == "collect" and (
            len(goal.paths) != 1 or goal.paths[0].end != goal.target
        ):
            return None
        goals = (goal,)
    scopes = {}
    if version in CONCISE_VERSIONS:
        bind = comparison_pair if offered else _pair_goals
        goals = bind(goals, rows, measures, scopes, version=version)
        if not goals:
            return None
    # 跟进只引用主项，不能将它的限定挪给主量，也不能让它阻断两项量按声明分清各自范围。
    later = tuple(g for g in goals if g.intent in ("detail", "related"))
    primary = tuple(g for g in goals if g not in later)
    if not scopes:
        primary = scoped_goals(primary, rows, measures)
    checked = _successor_scope(primary + later, rows, version=version)
    if pending_claim(goals):
        reading = claim_reading(goals[0], rows, items)
        if reading is None:
            return None
        # 用同一套归属约束核实读法。交回的仍是原始未决提议，确认前没有可执行目标。
        checked = (reading,)
    elif version in COMPLETE_VERSIONS and all(g.operation == "unknown" for g in goals) and any(
        isinstance(ref, MeasureResultRef) for g in goals for p in g.claims for ref in p.candidates
    ):
        # 口径结果只出现在待核陈述中。请模型在剩余额度内明确所求，不能把猜测当作已选操作。
        return None
    if not checked or not all(_valid_goal(g, rows, measures, subjects, scopes, version) for g in checked):
        return None
    return proposed if offered else goals
