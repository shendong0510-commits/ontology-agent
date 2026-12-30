"""只在已明确选择比较后，用同表纠正的完整路径核回原所求。这里不签发读数权限。"""

import re
from dataclasses import dataclass, replace

from ontology_agent.agent.grounding.ontology_retrieval import normalized, valid_mention
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .goal_intake import _CLAUSE
from .inline_goals import locate_quote
from .local_goals import ProposedGoal, ProposedPath
from .local_names import LocalRef
from .path_goals import _resolve
from .proposed_scope import ProposedPhrase, _labels


@dataclass(frozen=True, repr=False)
class _Axis:
    """原比较端及能核对的那一侧。失配路线和拼接引文不能进入下一轮。"""

    target: DefinitionRef
    paths: tuple[ProposedPath | None, ...]
    focus: Mention
    alternatives: tuple[DefinitionRef, ...]
    claims: tuple[Mention, ...]


@dataclass(frozen=True, repr=False)
class ComparisonIntent:
    """同一次访问内的必要依据。只存稳定引用和原文位置，随预览一起核对。"""

    axes: tuple[_Axis, ...]
    combine: str
    support: tuple[tuple[Mention, str, tuple[DefinitionRef, ...]], ...]


def comparison_intent(
    goals: list[dict], combine: str, refs: tuple[LocalRef, ...], question: str, version: str,
    rows: dict[DefinitionRef, dict],
) -> ComparisonIntent | None:
    """输入为当前菜单已核准的逐条选择。只保留全为比较、共用同一范围的批次。"""
    from .path_plan import _CHANGE

    if not goals or any(g["operation"] != "compare" or g["gap"] == "unsupported" for g in goals):
        return None
    table = dict(enumerate(refs, 1))
    types = {r.ref: r for r in refs if isinstance(r, DefinitionRef) and r.kind == "objectType"}
    targets = {table[g["target"]] for g in goals}
    if len(targets) != len(goals):
        return None
    text = normalized(question)
    labels = {t: {n for n in _labels(rows[t]) if n in text} for t in targets}

    def locate(part):
        word = locate_quote(question, part["text"], part["occurrence"], version)
        return word if word and _CLAUSE.fullmatch(word.text) else None

    axes, common = [], None
    for g in goals:
        focus = locate(g["focus"])
        alternatives = tuple(table[n] for n in g["focus"]["alternatives"])
        if not focus or any(r not in types.values() for r in alternatives):
            return None
        target = table[g["target"]]
        paths = []
        for steps in g["paths"]:
            edge = rows[table[steps[0]["relation"]]]
            start = types[edge["from" if steps[0]["direction"] == "forward" else "to"]]
            path = _resolve(dict(start=refs.index(start) + 1, steps=steps), table, types, rows, cardinality=True)
            paths.append(path if path and path.end == target else None)
        if not any(paths):
            return None
        # 声明的候选只能辅助绑定。独立的猜测、数量或其他条件不能借比较转成筛选。
        claims = []
        for part in g["claims"]:
            if part["role"] in ("quantity", "time") or any(table[n] != target for n in part["candidates"]):
                return None
            if word := locate(part):
                claims.append(word)
            elif (
                part["text"] in question or not _CHANGE.search(part["text"])
                or _named(part["text"], labels) != {target}
            ):
                # 并列句可能只写一次动作。只能忽略重复补写动作的错引，目标本身必须在原问里独立点名。
                return None
        support = []
        for part in g["support"]:
            word = locate(part)
            hints = tuple(table[n] for n in sorted(part["candidates"]))
            if not word or part["role"] == "quantity" or not all(r in rows for r in hints):
                return None
            support.append((word, part["role"], hints))
        if common is not None and set(common) != set(support):
            return None
        common = support
        axes.append(_Axis(target, tuple(paths), focus, alternatives, tuple(claims)))
    return ComparisonIntent(tuple(axes), combine, tuple(common))


def _pairs(intent, goal, rows):
    """仅消费本次已经绑定的路径，按终点而非数组顺序成对。额外列出的公共前缀不是第三条分支。"""
    from .path_plan import _read_paths, _routes

    allowed = {goal.target, *(axis.target for axis in intent.axes)}
    if any(not set(a.alternatives) <= allowed for a in intent.axes):
        return None
    pairs = []
    for axis in intent.axes:
        pair = tuple(p for p in goal.paths if p.start == goal.target and p.end == axis.target)
        if len(set(pair)) != 2 or len(pair) != 2:
            return None
        # 修错不能换掉原本正确的比较端，也不能把数组顺序解释为左右角色。
        if not any(p in pair for p in axis.paths):
            return None
        if axis.paths[0] == pair[1] or axis.paths[1] == pair[0]:
            pair = pair[::-1]
        pairs.append(pair)
    reading = _read_paths(tuple(pairs), rows)
    owner = reading[0][0].start
    routes = _routes(rows, {a.target for a in intent.axes})
    for axis, pair, actual in zip(intent.axes, pairs, reading, strict=True):
        if routes[owner, axis.target] != set(actual):
            return None
        for old, path, read in zip(axis.paths, pair, actual, strict=True):
            # 从事件本身描述同一侧时，须与改为逐事件读取后的每一步完全相同。
            if old and old != path and tuple(replace(s, single_valued=None) for s in old.steps) != read.steps:
                return None
    fork = next((p.steps[0] for p in pairs[0] if p.steps[0].end == owner), None)
    extras = set(goal.paths).difference(*pairs)
    if extras:
        # 逐事件读取已核准公共边的两向权限。额外一步须与提议首跳或实际回查首跳完全相同。
        if not fork or len(extras) != 1:
            return None
        extra, = extras
        back = next(p.steps[0] for p in reading[0] if p.steps[0].end == goal.target)
        if extra.steps not in ((fork,), (replace(back, single_valued=True),)):
            return None
    return pairs, fork


def _named(quote: str, labels: dict[DefinitionRef, set[str]]) -> frozenset[DefinitionRef]:
    """陈述中只能有独立点名的比较对象及比较成分。先扣完整名称，不能把其中的连接字拆开。"""
    from .measure_plan import _NOW
    from .path_plan import _CHANGE, _COMBINE, _JOIN

    names = sorted(set.union(*labels.values()), key=len, reverse=True)
    if not names:
        return frozenset()
    pattern = re.compile("|".join(map(re.escape, names)))
    text = normalized(quote)
    found = set()
    for name in pattern.findall(text):
        targets = [t for t, group in labels.items() if name in group]
        if len(targets) != 1:
            return frozenset()
        found.update(targets)
    remainder = pattern.sub(" ", text)
    if re.search(_NOW, remainder):
        return frozenset()
    for part in (_CHANGE, *_COMBINE.values(), _JOIN):
        remainder = part.sub(" ", remainder)
    return frozenset() if remainder.strip() else frozenset(found)


def recover_comparison(
    intent: ComparisonIntent, goal: ProposedGoal, question: str, rows: dict[DefinitionRef, dict],
) -> tuple[ProposedGoal, ...] | None:
    """已绑定的集合只能补足关系。每一项必须仍有原词出处，时间和事件同时沿用原限定。"""
    from .path_plan import _end

    if goal.operation != "collect" or goal.gap == "unsupported" or goal.intent:
        return None
    try:
        resolved = _pairs(intent, goal, rows)
        if not resolved:
            return None
        pairs, fork = resolved
        labels = {
            a.target: _labels(rows[a.target]) | {
                normalized(_end(rows[p.steps[-1].relation], p.steps[-1].direction)) for p in pair
            } for a, pair in zip(intent.axes, pairs, strict=True)
        }
    except (KeyError, ValueError):
        return None

    terms = {p.mention: p for p in goal.support}
    support = []
    for word, role, refs in intent.support:
        hints = frozenset(refs)
        if current := terms.pop(word, None):
            if current.role != role or current.candidates and hints and current.candidates != hints:
                return None
            hints = hints or current.candidates
        elif not (role == "condition" and fork and (hints <= {fork.end} or hints == {fork.relation})):
            # 仅允许事件条件由同一条共享的事件边复核。日期、编号等不能靠已选路径补出。
            return None
        if role == "condition" and fork and hints == {fork.relation}:
            # 原边仍保留在每项路径中。共同首跳已逐条核过方向，交给事件核验的是该边指向的记录类型。
            hints = frozenset({fork.end})
        support.append(ProposedPhrase(word, role, hints))

    # 集合指代仍须对应用户原话。两项共用的一段引文可以同时点名两个不同终点。
    support.append(ProposedPhrase(goal.focus.mention, "subject", goal.focus.candidates))
    focuses = {}
    if any(p.role != "condition" for p in goal.claims):
        return None
    for phrase in (*terms.values(), *goal.claims):
        word = phrase.mention
        hits = _named(word.text, labels)
        if not hits or hits & focuses.keys() or not phrase.candidates <= hits or phrase.role in ("time", "quantity"):
            return None
        focuses.update(dict.fromkeys(hits, ProposedPhrase(word, "focus", hits)))

    result = []
    for axis, pair in zip(intent.axes, pairs, strict=True):
        focus = focuses.get(axis.target)
        if focus is None:
            return None
        if axis.focus not in (goal.focus.mention, focus.mention):
            return None
        # 只把有同一处明确名称的陈述还原成所求。任何附带事实仍需要独立核实。
        for claim in axis.claims:
            if not (_named(claim.text, labels) == {axis.target} and focus.mention.start <= claim.start
                    and claim.start + len(claim.text) <= focus.mention.start + len(focus.mention.text)):
                return None
        result.append(ProposedGoal(focus, tuple(support), "compare", axis.target, None, goal.gap, pair))
    if not all(valid_mention(question, p.mention) for p in (*support, *focuses.values())):
        return None
    return tuple(result)
