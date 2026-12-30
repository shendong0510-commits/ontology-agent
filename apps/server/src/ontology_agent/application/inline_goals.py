"""把各项所求的内联原词和路径还原为共享索引，供既有核验器整批绑定。"""

import json
import re

from ontology_agent.adapters.models.available import FACT_REQUESTS, FACT_VERSIONS, ROUTE_ISSUES, TARGET_KINDS
from ontology_agent.adapters.models.inline import LIMIT
from ontology_agent.adapters.models.protocol import (
    ACTION_VERSIONS, CONCISE_VERSIONS, FINISH_VERSIONS, INLINE_VERSIONS, TOOL_FEEDBACK_VERSIONS,
    COMPARISON_VERSIONS, ELIGIBLE_VERSIONS, OBJECT_VERSIONS, SEMANTIC_VERSIONS, V38, CandidateLimits, valid_indexed_goals,
)
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.query_understanding import resolve_mentions
from ontology_agent.domain.grounding import Mention

from .discovery_protocol import DiscoveryInput


# 分开核对数值与否定，避免否定词的匹配吃掉后一个编号的首位。只守切口，不解释业务含义。
_LITERAL = re.compile(r"[+−-]?[A-Za-z\d]+(?:[.:：/_-][A-Za-z\d]+)*[%％]?")
_NEGATION = re.compile(r"(?:[未否不无非勿]|没有?|(?<!\w)(?:别|not|no))\s*$", re.IGNORECASE)


def _spaced(text: str) -> tuple[str, list[int]]:
    """只忽略词间横向空格。数字、代号内部和否定、标点、换行处不跨越。"""
    positions = []
    start = 0
    for gap in re.finditer(r"(?<=\w)[ \t\u3000]+(?=\w)", text):
        left, right = text[gap.start() - 1], text[gap.end()]
        if (
            not (left.isalnum() and right.isalnum())
            or left.isnumeric() and right.isnumeric()
            or _LITERAL.fullmatch(left + right)
            or _NEGATION.search(text, 0, gap.start())
        ):
            continue
        positions.extend(range(start, gap.start()))
        start = gap.end()
    positions.extend(range(start, len(text)))
    return "".join(text[i] for i in positions), positions


def locate_quote(question: str, text: str, occurrence: int | None, version: str) -> Mention | None:
    """同一原词的不同间隔一起计次，随后只交出原话中的连续切片，供纠错与正式绑定共用。"""
    if text != text.strip():
        return None
    if version in CONCISE_VERSIONS:
        compact, offsets = _spaced(question)
        found = resolve_mentions(compact, [(_spaced(text)[0], occurrence)])
        if isinstance(found, str):
            return None
        word, = found
        start = offsets[word.start]
        raw = question[start:offsets[word.start + len(word.text) - 1] + 1]
        # 原本无法命中的短引文不能借空格折叠从否定后面起读，或从编号中间截取值。
        if raw != text and (
            _NEGATION.search(question, 0, start)
            or any(m.start() < start < m.end() or m.start() < start + len(raw) < m.end()
                   for m in _LITERAL.finditer(question))
        ):
            return None
        return Mention(start, raw)
    found = resolve_mentions(question, [(text, occurrence)])
    return None if isinstance(found, str) else found[0]


def _occurrence(question: str, word: Mention) -> int:
    """索引表按原字面重新计次。还原空格或切分原词后，序号也可能随之改变。"""
    return 1 + sum(question.startswith(word.text, p) for p in range(word.start))


def _focus_piece(
    question: str, focus: Mention, cuts: dict[tuple[int, int], str], *, facts: bool = True, nested: bool = True,
) -> Mention | None:
    """还原和纠错均仅保留一处连续的所求。独立问词也可指明所求，不能拼接断开的实词。"""
    from .batch_terms import _JOIN
    from .meaning_candidates import QUESTION

    words = []
    start, end = focus.start, focus.start + len(focus.text)
    for a, b in [*sorted(cuts), (end, end)]:
        gap = question[start:a]
        if a < start or b > end or "\n" in gap or "\r" in gap:
            return None
        # 标点在引文边缘才可略过，内部的断句仍由逐词核对拦截。
        stripped = gap.strip(" \t\u3000，,、？?。！!；;") if facts else gap.strip()
        if stripped:
            words.append(Mention(start + gap.index(stripped), stripped))
        start = b
    if not facts:
        # 旧版仍按签发时的切分核对原件。
        if nested and len(words) == 2 and tuple(cuts.values()) == ("subject",):
            if _JOIN.fullmatch(words[0].text) and not re.search(r"[，,、？?。！!]", words[0].text):
                words.pop(0)
        return words[0] if len(words) == 1 else None
    cores = [w for w in words if not _JOIN.fullmatch(w.text)]
    if not cores:
        cores = [w for w in words if not QUESTION.fullmatch(w.text)]
    return cores[0] if len(cores) == 1 else None


def _separate_focus(
    question, goals, positions, items, *, nested: bool, facts: bool, columns: bool,
) -> list[Mention] | None:
    """只在副本中分出已独立标明的事实。原位置、用途和各项目标索引不变。"""
    words = []
    for focus, uses in positions.items():
        words.append(focus)
        if not (index := uses.get("focus")):
            continue
        start, end = focus.start, focus.start + len(focus.text)
        # 只扣除各项共同引用的事实。独立猜测仍按 claims 交付，不能因包含在所求中变成筛选。
        shared = set.intersection(*(
            set(g["support"]).union(g["claims"] if facts else ()) for g in goals if g["focus"] == index
        ))
        cuts = {}
        for word, roles in positions.items():
            a, b = word.start, word.start + len(word.text)
            if word == focus or end <= a or b <= start:
                continue
            # 同一行的列名可在原问中共享修饰语。只放行各自的所求，仍逐个核对范围和报数。
            if columns and uses.keys() == roles.keys() == {"focus"}:
                continue
            part = roles.get("support") or roles.get("claims")
            if len(uses) != 1 or len(roles) != 1 or part not in shared or a < start or b > end:
                return None
            cuts[a, b] = items[part - 1]["role"]
        if not cuts:
            continue
        boundaries = {p for cut in cuts for p in cut if start < p < end}
        if any(
            question[p - 1].isnumeric() and question[p].isnumeric() or _NEGATION.search(question, start, p)
            for p in boundaries
        ) or any(m.start() < p < m.end() for m in _LITERAL.finditer(question) for p in boundaries):
            return None
        if not (core := _focus_piece(question, focus, cuts, facts=facts, nested=nested)):
            return None
        items[index - 1].update(text=core.text, occurrence=_occurrence(question, core))
        words[-1] = core
    # 各个所求与事实的交叉已经逐一检查。其余限定相互间仍须独立。
    return [w for w, roles in positions.items() if roles.keys() != {"focus"}] if columns else words


def _parallel_focus(goals, question, names, version, combine, visible):
    """并列对象只共用原问已出现的动作。错引只能退回自己的完整端名，不拼接两段原词。"""
    from .meaning_candidates import QUESTION
    from .path_plan import _CHANGE, _COMBINE, _JOIN
    from .proposed_scope import _labels

    if len(goals) < 2 or any(g["operation"] != "compare" for g in goals):
        return
    if all(g["focus"]["text"] in question for g in goals):
        return
    types = [row for row in (visible.values() if visible is not None else names) if row["kind"] == "objectType"]
    axes = []
    for goal in goals:
        focus = goal["focus"]
        quote = focus["text"]
        # 找完整末端名称。另一个可用类型同名也不能任选。
        labels = _labels(names[goal["target"] - 1])
        ends = [name for name in labels if normalized(quote).endswith(name)]
        if len(ends) != 1 or focus["occurrence"] not in (None, 1):
            return
        name, = ends
        word = locate_quote(question, quote[-len(name):], None, version)
        if not word or sum(name in _labels(row) for row in types) != 1:
            return
        axes.append((word, quote[:-len(name)].rstrip(), goal))
    axes.sort(key=lambda axis: axis[0].start)
    first, action, _ = axes[0]
    if not action or not question[:first.start].rstrip().endswith(action):
        return
    # 只核一次原文共有的前缀。连接词规则还含时点、关系等实义词，这里只借用其中的疑问量词。
    verb = _CHANGE.search(action)
    if not verb or action[verb.end():] not in ("", "了", "过"):
        return
    modifier = action[:verb.start()].strip()
    rest = modifier[QUESTION.match(modifier).end():]
    if rest and not (rest.startswith("哪") and _JOIN.fullmatch(rest)):
        return
    start = len(question[:first.start].rstrip()) - len(action)
    if _NEGATION.search(question, 0, start):
        return
    joins = []
    for (left, _, _), (right, verb, _) in zip(axes, axes[1:]):
        if verb and verb != action:
            return
        joins.append(question[left.start + len(left.text):right.start].strip())
    if not all(j in ("和", "与", "及", "、") or _COMBINE[combine].fullmatch(j) for j in joins):
        # 默认逐项时只据端名之间唯一的“或”还原原词。组合仍由 _meaning 核对整句并交用户确认。
        if combine != "separate" or [j for j in joins if j != "、"] not in (["或"], ["或者"]):
            return
    for word, verb, goal in axes[1:]:
        if verb:
            goal["focus"] = dict(goal["focus"], text=word.text)


def _predicate_hint(question, focus, goal, version, selected):
    """扣除实际范围后，只合并原位复述且恰好指回所选结果的提示。谓语仍留在所求中核验。"""
    from .filtered_goal import _EQUAL

    cuts, hint, repeated = {}, None, None
    for part in goal["support"]:
        word = locate_quote(question, part["text"], part["occurrence"], version)
        if not word or word.start < focus.start or word.start + len(word.text) > focus.start + len(focus.text):
            continue
        if part["role"] == "condition" and set(part["candidates"]) == selected:
            if hint:
                return None
            hint, repeated = word, part
        else:
            cuts[word.start, word.start + len(word.text)] = part["role"]
    if not hint or hint == focus or _EQUAL.search(question[:hint.start]):
        return None
    core = _focus_piece(question, focus, cuts)
    return repeated if core and predicate_covers(core, hint) else None


def predicate_covers(core: Mention, hint: Mention) -> bool:
    """首次提议和纠正共用原位谓语边界。只有同一处开头才能覆盖提示，不能借用问句中其他位置。"""
    from .filtered_goal import _QUALIFIER

    if core.start != hint.start or not core.text.startswith(hint.text):
        return False
    # 完整比较也可能被标成一个条件。谓语自身的否定要按原文交下游判方向，不能截成肯定式。
    if any(c.isnumeric() or c in "<>=≤≥≠" for c in normalized(core.text)) or any(
        not _NEGATION.fullmatch(m[0]) for m in _QUALIFIER.finditer(core.text)
    ):
        return False
    return True


def judgment_scope(goals, refs, visible):
    """同一聚合判断至多附列一个集合。还原和纠正都按该轮的稳定函数引用核实。"""
    from .local_names import OutputRef
    from .successor_goals import aggregate_output

    primary = [g for g in goals if g["operation"] != "unknown"]
    if [g["operation"] for g in primary] not in (["judge"], ["judge", "collect"]):
        return None
    judge = primary[0]
    target = refs[judge["target"] - 1]
    if not isinstance(target, OutputRef):
        return None
    fn = target.function
    header = visible.get(fn) or visible.get((fn.kind, fn.ref, fn.version), {})
    if aggregate_output(target, header):
        return judge, primary[1] if len(primary) > 1 else None, target


def _judgment_focus(goals, question, version, refs, visible):
    """附列的集合恰是主问末尾的所指时共用同一处引文。保留两项选择，参与端和路线仍须按发布输入核验。"""
    from .successor_goals import _SET_ASK

    if not (scope := judgment_scope(goals, refs, visible)):
        return
    judge, member, _ = scope
    if not member or judge["support"] != member["support"] or judge["claims"] or member["claims"]:
        return
    focus, word = (locate_quote(question, g["focus"]["text"], g["focus"]["occurrence"], version) for g in (judge, member))
    if not focus or not word or not (part := _SET_ASK.fullmatch(focus.text)):
        return
    if (word.start in (focus.start + len(part[1]), focus.start + part.start(2))
            and word.start + len(word.text) == focus.start + len(focus.text)):
        member["focus"] = judge["focus"]


def aligned_goals(
    batch, question, names, version, visible, *, refs=(), measures=(), single_fact=False, correcting=False,
):
    """只整理解释副本。量对和沿用主项范围的附属集合共用同一次归并，独立提议逐项保留。"""
    from .proposed_scope import _labels
    from .scope_hints import align_scope

    goals = [dict(goal) for goal in batch["goals"]]
    if version not in FACT_VERSIONS:
        return goals
    goals = align_scope(batch, goals, question, names, version, visible)
    if version in SEMANTIC_VERSIONS and single_fact and refs and measures and visible:
        from .goal_resolution import fold_lookups

        goals = fold_lookups(batch, goals, question, refs, measures, visible, version=version, correcting=correcting)
    _parallel_focus(goals, question, names, version, batch["combine"], visible)
    # 分写的两量可能恰好连在一起、共用所求，却各有自己的条件。只归并整组同源的范围。
    peers = {}
    for i, intent, source in batch.get("dependencies", ()):
        if intent != "pair" or not i or goals[i - 1]["target"] != source:
            continue
        if all(goals[i - 1][k] == goals[i][k] for k in ("focus", "support", "claims", "paths")):
            peers[i], peers[i - 1] = source, goals[i]["target"]
    if version in ELIGIBLE_VERSIONS and refs and len(peers) == 2:
        # 两端同引整句时，先按声明分清报数与归因，避免纠正和实际取证把它们切成不同的原词。
        from .batch_terms import align_attribution

        align_attribution(tuple(goals[i] for i in peers), question, refs, measures, version)
    # 仅一对合写量与它的跟进可共用状态。两端同名或可达都不足以证明基准关系。
    paired = False
    if version in COMPARISON_VERSIONS and refs and len(peers) == 2 and len(goals) == 1 + len(batch["dependencies"]):
        from .batch_terms import declared_baseline

        pair = {goals[i]["operation"]: refs[goals[i]["target"] - 1] for i in peers}
        paired = pair.keys() == {"measure", "read"} and any(
            declared_baseline(item, pair["measure"], pair["read"]) for item in measures
        )
    scope = None
    for i, goal in enumerate(goals):
        # 第二十五版起集合继承主项范围，二者之间可以插入跟进。只同步同一范围上已核过的去重。
        if goal["operation"] == "collect" and version != FACT_REQUESTS:
            if scope and goal["support"] == scope[0]:
                goal["support"] = scope[1]
            continue
        if goal["operation"] not in ("measure", "judge", "read"):
            continue
        scope = None
        focus = goal["focus"]
        word = locate_quote(question, focus["text"], focus["occurrence"], version)
        if word:
            # 共用所求点名其中一端时，另一端的同位提示不能冒充它。
            selected = {goal["target"], peers.get(i, goal["target"])}
            named = {n for n in selected if normalized(word.text) in _labels(names[n - 1])}
            original = goal["support"]
            single = i not in peers and names[goal["target"] - 1]["kind"] in ("output", "result")
            hint = None
            if not goal["claims"] and (single or paired and i in peers):
                hint = _predicate_hint(question, word, goal, version, selected)
            goal["support"] = [
                p for p in original if p is not hint and not (
                    p["role"] == "condition" and len(p["candidates"]) == 1 and p["candidates"][0] in (named or selected)
                    and locate_quote(question, p["text"], p["occurrence"], version) == word
                )
            ]
            scope = original, goal["support"]
    if version == V38 and refs and visible:
        _judgment_focus(goals, question, version, refs, visible)
    return goals


def _index_words(goals: list[dict], question: str, version: str, *, columns=False) -> list[dict] | str:
    """逐项回查原文，只将副本里的引文替换为索引。同位的其他备选须在合入目标前一致。"""
    positions, items, quotes = {}, [], {}
    shared = version in FINISH_VERSIONS
    for goal in goals:
        used = set()
        for use in ("focus", "support", "claims"):
            focus = use == "focus"
            indexes = []
            parts = (goal[use],) if focus else goal[use]
            for part in parts:
                text, occurrence = part["text"], part["occurrence"]
                quote = text, occurrence
                if quote not in quotes:
                    quotes[quote] = locate_quote(question, text, occurrence, version)
                word = quotes[quote]
                if word is None:
                    return "inline_quote"
                # 省略次序只有在原词唯一时才成立。不能先把歧义的空序号当成第一处。
                item = dict(
                    text=word.text, occurrence=_occurrence(question, word), role="focus" if focus else part["role"],
                    candidates=sorted(part["alternatives"] if focus else part["candidates"]),
                )
                roles = positions.setdefault(word, {})
                if word in used:
                    return "inline_conflict"
                used.add(word)
                if use not in roles:
                    # 同一谓词可在另一项目标中作为筛选依据。各自的候选独立核实，猜测不能改作条件。
                    if roles and (
                        not shared or roles.keys() | {use} != {"focus", "support"}
                        or (items[roles["support"] - 1] if focus else item)["role"] != "condition"
                    ):
                        return "inline_conflict"
                    items.append(item)
                    roles[use] = len(items)
                index = roles[use]
                if items[index - 1] != item:
                    return "inline_conflict"
                indexes.append(index)
            goal[use] = indexes[0] if focus else indexes
    words = positions
    if version in TOOL_FEEDBACK_VERSIONS:
        words = _separate_focus(
            question, goals, positions, items, nested=shared, facts=version in FACT_VERSIONS, columns=columns,
        )
    if words is None:
        return "inline_quote"
    ordered = sorted(words, key=lambda word: word.start)
    if any(a.start + len(a.text) > b.start for a, b in zip(ordered, ordered[1:])):
        return "inline_quote"
    return items


def _path_start(steps: list[dict], names: list[dict]) -> int | None:
    """起点由首条边的实际方向决定。方向字段即使没有端名也可查，未列出的方向不可借用。"""
    route = []
    for step in steps:
        edge, direction = names[step["relation"] - 1], step["direction"]
        if edge["kind"] != "linkType" or direction not in edge:
            return None
        start, end = edge["from"], edge["to"]
        if direction == "reverse":
            start, end = end, start
        if not route:
            route.append(start)
        if route[-1] != start or end in route:
            return None
        route.append(end)
    return route[0]


def restore_inline(raw: dict, packet: DiscoveryInput, *, visible=None, refs=(), measures=()) -> dict | str:
    """仅接收已通过本轮协议核对的完整提议。保留原件，整批还原失败时只交回固定原因。"""
    if packet.prompt_version not in INLINE_VERSIONS:
        return "inline_batch"
    payload = json.loads(packet.question)
    names, limit = payload["names"], packet.max_mentions
    tool_feedback = packet.prompt_version in TOOL_FEEDBACK_VERSIONS
    original = raw
    if packet.prompt_version in ACTION_VERSIONS:
        # 只在本轮原表解码动作，保留实际版号和原始回复。后续逐词、归属和数额核验与第十一版相同。
        raw = packet.menu(names).normalize(
            raw, limit, routes="binding" if tool_feedback else "strict",
        )
        if isinstance(raw, str):
            return raw if raw in ROUTE_ISSUES or raw == LIMIT else "inline_batch"
    single_fact = (
        packet.prompt_version in SEMANTIC_VERSIONS and len(original["goals"]) == 1 and "fact" in original["goals"][0]
    )
    goals = aligned_goals(
        raw, payload["question"], names, packet.prompt_version, visible, refs=refs, measures=measures,
        single_fact=single_fact,
    )
    columns = (
        packet.prompt_version in OBJECT_VERSIONS and len(goals) > 1 and not raw.get("dependencies")
        and all(g["operation"] == "read" for g in goals)
        and len({names[g["target"] - 1]["owner"] for g in goals}) == 1
    )
    items = _index_words(goals, payload["question"], packet.prompt_version, columns=columns)
    if isinstance(items, str):
        return items
    if (single_fact and goals and goals[0]["operation"] == "measure"
            and any(kind == "detail" for _, kind, _ in raw.get("dependencies", ()))
            and any(g["operation"] == "collect" and g["focus"] == goals[0]["focus"] for g in goals[1:])):
        # 数量及其附属名单无法靠同一个所求独立核实。保留原件，交回本轮额度更正操作。
        return "inline_binding"
    paths, numbers = [], {}
    for goal in goals:
        target = goal["target"]
        if target is not None:
            if names[target - 1]["kind"] not in TARGET_KINDS[goal["operation"]]:
                return "inline_target"
            # 共用焦点只并入同一位置各项明示的目标，不能从其他位置或同名定义补入。
            candidates = items[goal["focus"] - 1]["candidates"]
            if target not in candidates:
                candidates.append(target)
        indexes = []
        for steps in goal["paths"]:
            key = tuple((s["relation"], s["direction"]) for s in steps)
            if key not in numbers:
                start = _path_start(steps, names)
                if start is None:
                    return "inline_direction"
                paths.append(dict(start=start, steps=[dict(step) for step in steps]))
                numbers[key] = len(paths)
            indexes.append(numbers[key])
        goal["paths"] = indexes
    if (
        len({(i["text"], i["occurrence"]) for i in items}) > limit or len(paths) > 2 * limit
        or any(len(item["candidates"]) > packet.max_candidates for item in items)
    ):
        return LIMIT
    batch = dict(items=items, paths=paths, goals=goals, combine=raw["combine"])
    # 主项不同的跟进可以共用原词。依赖只从核准过的菜单取，按本次回包顺序核对。
    dependencies = raw.get("dependencies", ())
    if not valid_indexed_goals(
        batch, max_mentions=max(limit, len(items)), candidates=CandidateLimits(packet.max_candidates, packet.count),
        prompt_version=packet.prompt_version, dependencies=dependencies,
    ):
        return "inline_batch"
    if dependencies:
        batch["dependencies"] = dependencies
    if "match" in raw:
        # 条件顺序只在还原副本内有效，绑定时逐项写回，不能借用根级比较的结合方式。
        batch["match"] = raw["match"]
    return batch
