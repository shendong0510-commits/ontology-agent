"""只在解释副本上区分用户所求与已由同一声明覆盖的取证步骤。"""

from collections import Counter

from ontology_agent.adapters.models.available import ROUTE_TARGET
from ontology_agent.adapters.models.protocol import NARROW_VERSIONS, V38
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .fact_paths import direct_step, directed_steps
from .local_goals import ProposedPath
from .local_names import MeasureResultRef


def selected_path(choice, question, visible, *, version) -> ProposedPath | str | None:
    """用正式输入核实所问的参与端。字符串只表示可纠正的选路错误，缺少依据留给执行端处理。"""
    from .name_proposal import NameBasis
    from .successor_goals import JudgmentRouteGap, declared_successors, successor_goals

    rows = {DefinitionRef(*r): row for r, row in visible.items()}
    basis = NameBasis(choice.phrases, frozenset(), choice.goals, version, combine=choice.combine)
    try:
        edges = directed_steps(rows)
        if version == V38:
            plan = declared_successors(basis, question, rows, edges)
        else:
            plan = successor_goals(basis, question, rows, edges, today=False)
    except JudgmentRouteGap:
        return ROUTE_TARGET
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if plan.shared and not plan.gaps:
        end = plan.shared[1]
        steps = (plan.collection,) if plan.collection == end else (plan.collection, end)
        return ProposedPath(plan.collection.start, steps)


def status_measure(goals, dependencies, refs, measures):
    """主项须是差额或同一声明的计入量和基准。独立列和跨口径追问不能借用这个读法。"""
    from .batch_terms import _parts, declared_baseline

    main = goals[0]
    if (main["operation"] != "measure" or main["claims"]
            or not any(kind == "detail" for _, kind, _ in dependencies)
            or any(source != main["target"] for _, _, source in dependencies)):
        return None
    target = refs[main["target"] - 1]
    pair = [goals[i] for i, kind, _ in dependencies if kind == "pair"]
    for item in measures:
        if not {"parent", "baseline"} <= item.definition["measure"].keys():
            continue
        if pair:
            if (len(pair) == 1 and pair[0]["operation"] == "read"
                    and declared_baseline(item, target, refs[pair[0]["target"] - 1])):
                return item
        elif isinstance(target, MeasureResultRef) and _parts(item).get(target) == "difference":
            return item


def _covered_paths(item, rows, *, correcting):
    """复用口径的三种实际读取方向。另一个角色即使端点相同，也不视为已经核实。"""
    spec = item.definition["measure"]
    parent = spec["parent"]
    declared = {(r.kind, r.ref): DefinitionRef(*r) for r in item.requires}
    edges = directed_steps(rows)

    def step(start, end, link, direction):
        hop, _ = direct_step(declared["objectType", start], declared["objectType", end], edges)
        if hop.direction != direction or hop.relation != declared["linkType", link]:
            raise QuantityGap("invalid_link")
        return hop.relation, hop.direction

    source, detail, upper = spec["subject"], item.definition["objectType"], parent["objectType"]
    first = step(source, detail, spec["subjectLink"], "forward")
    group = step(source, upper, parent["subjectLink"], "forward")
    paths = {
        (first,): declared["objectType", detail],
        (group,): declared["objectType", upper],
        (first, step(detail, upper, parent["link"], "reverse")): declared["objectType", upper],
    }
    # 口径以外的状态来源仅用于区分纠正时的取证尝试。实际读取仍由跟进计划独立核权。
    context = None
    if correcting:
        # 从上级或明细回指主体只证明同一角色，不能反过来从有明细的记录生成主体名单。
        # 正向角色已排除竞争，还要核准反向确实开放且单值；仅在重新提议时使用。
        for hop in edges:
            if (hop.end == declared["objectType", source] and hop.direction == "reverse" and hop.single_valued
                    and hop.relation in (first[0], group[0])):
                paths[((hop.relation, hop.direction),)] = hop.end
        statuses = Counter(
            row.get("objectType") for r, row in rows.items() if r.kind == "property" and row.get("role") == "status"
        )
        choices = [h for h in edges if h.start == declared["objectType", upper] and h.single_valued
                   and h.end.ref not in (source, detail, upper) and statuses[h.end.ref]]
        if len(choices) == 1 and statuses[choices[0].end.ref] == 1:
            hop, = choices
            direct_step(hop.start, hop.end, edges)
            context = (group, (hop.relation, hop.direction))
            paths[context] = hop.end
    return declared["objectType", source], paths, context


def _same_subject(question, owner, relation, rows, spans):
    """主体名单只能重复主项。另有限定或点明关联对象、关系角色时，不能放弃存在性要求。"""
    from .gap_plan import _JOIN
    from .goal_intake import _uncovered
    from .path_names import directions
    from .proposed_scope import _labels

    if not all(spans) or _uncovered(question, 0, len(question), spans, _JOIN):
        return False
    link = rows[relation]
    labels = _labels(link) | {normalized(n) for _, n in directions(link) if n}
    for ref, row in rows.items():
        if ref.kind == "objectType" and ref.ref == link["to"]:
            labels.update(_labels(row))
    return not any(n in normalized(question) for n in labels - _labels(rows[owner]))


def fold_lookups(batch, goals, question, refs, measures, visible, *, version, correcting=False):
    """仅处理一项事实里嵌入的重复集合。原位、同范围和完整有向路线缺一时保留原提议。"""
    from .batch_terms import status_words
    from .inline_goals import _focus_piece, _predicate_hint, locate_quote

    extra = {i for i, g in enumerate(goals) if g["operation"] == "collect"}
    dependencies = batch.get("dependencies", ())
    if not extra or batch["combine"] != "separate" or not (item := status_measure(goals, dependencies, refs, measures)):
        return goals

    def locate(part):
        return locate_quote(question, part["text"], part["occurrence"], version)

    main = goals[0]
    focus = locate(main["focus"])
    if not focus:
        return goals
    targets = {main["target"]} | {goals[i]["target"] for i, kind, _ in dependencies if kind == "pair"}
    hint = _predicate_hint(question, focus, main, version, targets)
    subjects, cuts = set(), {}
    for part in main["support"]:
        if part is hint or not (word := locate(part)):
            continue
        if focus.start <= word.start and word.start + len(word.text) <= focus.start + len(focus.text):
            cuts[word.start, word.start + len(word.text)] = part["role"]
        if part["role"] == "subject" and len(part["candidates"]) == 1:
            ref = refs[part["candidates"][0] - 1]
            if isinstance(ref, DefinitionRef) and ref.kind == "objectType" and ref.ref == item.definition["measure"]["subject"]:
                subjects.add(word)
    core = _focus_piece(question, focus, cuts)
    rows = {r if isinstance(r, DefinitionRef) else DefinitionRef(*r): row for r, row in visible.items()}
    prefix = ""
    try:
        owner, paths, context = _covered_paths(item, rows, correcting=correcting)
        if core and not any(p["role"] == "subject" for p in main["support"]):
            prefix, _ = status_words(normalized(core.text).removesuffix("?"), owner, rows, version)
    except (KeyError, QuantityGap):
        return goals
    for i in extra:
        goal = goals[i]
        word = locate(goal["focus"])
        # 同处的集合问词和主体可一起重复。任意前缀或另一处同字不能据此变成取证步骤。
        subject = word in subjects or (prefix and word and word.start == core.start and normalized(word.text) == prefix)
        if not word or not subject and word not in (focus, core):
            return goals
        if goal["support"] != main["support"] or not goal["paths"]:
            return goals
        target = refs[goal["target"] - 1]
        for path in goal["paths"]:
            route = tuple((refs[s["relation"] - 1], s["direction"]) for s in path)
            if route not in paths or route == context and not subject:
                return goals
            if target == owner:
                # 正式取证路线也可从所问集合出发。只折叠主问内同一处主体，不能拿下游记录的存在性限定它。
                if paths[route] == owner:
                    if word != focus:
                        return goals
                elif (version not in NARROW_VERSIONS or route == context or not subject or word.start < focus.start
                      or word.start + len(word.text) > focus.start + len(focus.text)):
                    return goals
                terms = main["support"]
                if (not core or not (subjects or prefix)
                        or any(p is not hint and p["role"] not in ("time", "subject") for p in terms)):
                    return goals
                spans = [focus, *map(locate, terms), *(locate(goals[j]["focus"]) for j, _, _ in dependencies)]
                if not _same_subject(question, owner, route[0][0], rows, spans):
                    return goals
            elif paths[route] != target:
                return goals
    # 模型可在取数步骤之间穿插追问。只重排依赖位置，保留原主项号及每个真实追问。
    kept = [i for i in range(len(goals)) if i not in extra]
    batch["dependencies"] = tuple((kept.index(i), kind, source) for i, kind, source in dependencies)
    return [goals[i] for i in kept]
