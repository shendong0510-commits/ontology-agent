"""以原话和完整获准目录核准同源比较。确认前只核定义，路径和终点都不携带实例读取权。"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, time

from ontology_agent.adapters.models.protocol import (
    DISCOVERY_VERSIONS, EXECUTABLE_VERSIONS, PATH_VERSIONS, SEMANTIC_VERSIONS,
)
from ontology_agent.adapters.platform import Condition, DefinitionDetail, LinkStep, ObjectType
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.semantic_binding import local_instant
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .filtered_goal import _label
from .first_lookup import FirstLookup
from .goal_intake import _consistent, _primary
from .local_goals import PathStep, ProposedPath
from .measure_binding import step
from .measure_goals import MeasureWords
from .measure_plan import _NOW, _one
from .name_proposal import NameBasis
from .object_plan import moment
from .path_names import directions, single_valued
from .proposed_scope import ProposedPhrase, _labels, _simple
from .published_event import EventIntent
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class PathAccess:
    """逐类型核准分区、附带列和行权。无原生时间角色时只可批准带版本的确切时间列。"""

    plant: DefinitionRef | None = None
    display: tuple[DefinitionRef, ...] = ()
    global_rows: bool = False
    time_roles: tuple[tuple[DefinitionRef, str], ...] = ()
    # 仅供未点名的关联方提问。可显示名称并不意味着该对象一定是人或组织。
    party_names: tuple[tuple[DefinitionRef, str], ...] = ()


type PathPolicy = Callable[[DeliveryAccess, DefinitionRef], PathAccess | None]
type PathPairs = tuple[tuple[ProposedPath, ...], ...]


@dataclass(frozen=True, repr=False)
class PathRoute:
    """本次核准的出站方向和业务端名，步骤按原始起点至末端排列。"""

    label: str
    steps: tuple[LinkStep, ...]


@dataclass(frozen=True, repr=False)
class PathPair:
    """同一目标的两条不同路径。左右只区分来源，不暗示先后或责任。"""

    label: str
    left: PathRoute
    right: PathRoute


@dataclass(frozen=True, repr=False)
class PathPlan:
    """一次访问的定义原件和读法。columns 是读取投影，不能把内部核对用的主键当作展示列。"""

    owner: ObjectType
    where: tuple[Condition, ...]
    actual: DefinitionDetail
    columns: dict[str, tuple[DefinitionDetail, ...]]
    pairs: tuple[PathPair, ...]
    combine: str
    permissions: tuple[tuple[DefinitionRef, PathAccess], ...]
    label: str
    question: str | None
    display: tuple[DefinitionRef, ...]
    proposed: PathPairs

    @property
    def subject(self) -> ObjectType | None:
        """只有按事件反查归属时，用户所问的主体才不同于逐笔取证的起点。"""
        if self.proposed[0][0].start.ref == self.owner.name:
            return None
        pair = self.pairs[0]
        return next(route.steps[0].target for route in (pair.left, pair.right) if len(route.steps) == 2)


def _read_paths(proposed: PathPairs, rows: dict[DefinitionRef, dict]) -> PathPairs:
    """仅将各项共有的一对多首跳改为逐事件反查。保留每项的左右顺序，原路径仍用于复核。"""
    root = proposed[0][0].start
    forks = set()

    def checked(path: ProposedPath) -> ProposedPath:
        # 核对原提议的基数。执行与回查按同一目录重建方向，不能因旧版没有基数标记而误判路径不同。
        if path.start != root:
            raise QuantityGap("invalid_link")
        steps = []
        for hop in path.steps:
            single = single_valued(rows[hop.relation], hop.direction)
            if hop.single_valued is not None and hop.single_valued != single:
                raise QuantityGap("invalid_link")
            step = PathStep(hop.start, hop.relation, hop.direction, hop.end)
            steps.append(step)
            if not single:
                forks.add(step)
        return ProposedPath(root, tuple(steps))

    paths = tuple(tuple(checked(path) for path in pair) for pair in proposed)
    if not forks:
        return paths
    fork = _one(list(forks))
    edge = rows[fork.relation]
    if (
        fork.start != root or fork.direction != "forward" or edge.get("cardinality") != "one-to-many"
        or set(dict(directions(edge))) != {"forward", "reverse"}
        or any(sorted(len(p.steps) for p in pair) != [1, 2] for pair in paths)
    ):
        raise QuantityGap("invalid_link")
    event = fork.end
    back = PathStep(event, fork.relation, "reverse", root)

    def read(path: ProposedPath) -> ProposedPath:
        if len(path.steps) == 1:
            return ProposedPath(event, (back, *path.steps))
        if path.steps[0] != fork:
            raise QuantityGap("invalid_link")
        return ProposedPath(event, path.steps[1:])

    return tuple(tuple(read(path) for path in pair) for pair in paths)


def follows_proposal(plan: PathPlan, session: FirstLookup) -> bool:
    """回看已重取的定义，核对从原方向到实际路径的逐项对应。随后还须核实原页和出站请求。"""
    rows = {DefinitionRef(*doc.ref): doc.definition for doc in session.details.values()}
    expected = _read_paths(plan.proposed, rows)
    owner = DefinitionRef(*plan.owner.detail.ref)

    def actual(route: PathRoute) -> ProposedPath:
        hops = []
        start = owner
        for link in route.steps:
            end = DefinitionRef(*link.target.detail.ref)
            hops.append(PathStep(start, DefinitionRef(*link.link.ref), link.direction, end))
            start = end
        return ProposedPath(owner, tuple(hops))

    return expected == tuple((actual(pair.left), actual(pair.right)) for pair in plan.pairs)


def _routes(rows: dict[DefinitionRef, dict], targets: set[DefinitionRef]):
    """从完整目录沿可查的单值方向反查。短表之外的第三条路线或另一种起点也可能改变答案。"""
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    incoming = defaultdict(list)
    for ref, row in rows.items():
        if ref.kind != "linkType":
            continue
        for direction, _ in directions(row):
            if not single_valued(row, direction):
                continue
            source, target = ("from", "to") if direction == "forward" else ("to", "from")
            start, end = types[row[source]], types[row[target]]
            if start != end:
                incoming[end].append(PathStep(start, ref, direction, end))
    routes = defaultdict(set)
    for end in targets:
        for last in incoming[end]:
            routes[last.start, end].add(ProposedPath(last.start, (last,)))
            for first in incoming[last.start]:
                if first.start != end:
                    routes[first.start, end].add(ProposedPath(first.start, (first, last)))
    return routes


def _end(row: dict, direction: str) -> str:
    """题面优先取实际出站侧的业务名称。没有可读端名时也不能退回接口名。"""
    title = dict(directions(row))[direction] or row.get("name")
    end = row.get("ends", {}).get("from" if direction == "forward" else "to", {})
    if not title or title in (row["id"], end.get("apiName")) or not title.isprintable():
        raise QuantityGap("incomplete")
    return title


# 只解释提问、当日和变化组合。独立日期、否定、数量及附加条件不能被一整段所求引文遮住。
_DIFFERENT = re.compile(r"更换|变更|调换|换|改变|变化|变动|不同|差异")
_CHANGE = re.compile(_DIFFERENT.pattern + r"|相同|一致|对比|比较|核对")
_DAY = re.compile(r"今天|今日|当天|当日")
_OBSERVE = re.compile(_NOW)
_COMBINE = {
    "any": re.compile(r"任(?:一|何一?)项?|至少一项|或者?"),
    "all": re.compile(r"全部|同时|都|均|每项"),
    "separate": re.compile(r"分别|逐项|各自"),
}
_JOIN = re.compile(
    r"请问|请|帮我|查一下|查询|查|看看?|一下|截至|现在|当前|目前|发生|已经|实际|是否|有没有|"
    r"哪(?:些|[一几]?[笔条个项件次组场份批班趟])|记录|关联|对应|有|已|的|是|了|过|吗|呢|和|与|及|跟|、|[,\s?。!]"
)


def _unnamed_event(quote: str, rows: dict[DefinitionRef, dict]) -> bool:
    """只接受无独立限制的短称。完整列名和同名定义会改变解释，较长名称中重合的字不算独立命中。"""
    if len(quote) < 2 or not _simple(quote) or _CHANGE.search(quote) or re.search("仅|除|指定|范围", quote):
        return False
    for ref, row in rows.items():
        labels = _labels(row)
        if quote in labels or ref.kind == "property" and any(n in quote for n in labels):
            return False
        if ref.kind == "linkType" and any(quote == normalized(n) for _, n in directions(row)):
            return False
    return True


def _observation(phrase: ProposedPhrase) -> bool:
    """仅无列提示的观察词沿用任务时点。它不参与业务日和实际时刻的选择。"""
    return phrase.role == "time" and not phrase.candidates and bool(_OBSERVE.fullmatch(phrase.mention.text))


def _shared_day(basis: NameBasis, actual: DefinitionRef) -> bool:
    """共同事件的省略提示只在各项指向同一业务日和同一实际列时成立。"""
    goals = basis.goals
    scope = set(goals[0].support)
    times = [p for p in scope if p.role == "time" and not _observation(p)]
    return (
        basis.version in EXECUTABLE_VERSIONS and len({g.target for g in goals}) == len(goals) > 1
        and all(set(g.support) == scope for g in goals)
        and len(times) == 1 and times[0].candidates == {actual} and bool(_DAY.fullmatch(times[0].mention.text))
    )


def _subject_pointer(phrase: ProposedPhrase, start: DefinitionRef, rows: dict[DefinitionRef, dict]) -> bool:
    """只认指向原共同起点的问词或类型名。称呼中另带的限定不能随主体一起消去。"""
    if phrase.role != "subject" or phrase.candidates != {start}:
        return False
    text = normalized(phrase.mention.text)
    ask = _JOIN.match(text) if text.startswith("哪") else None
    name = text[ask.end():].strip() if ask else text
    if ask and not name:
        return True
    return {r for r, row in rows.items() if r.kind == "objectType" and name in _labels(row)} == {start}


def _suggested_event(
    basis: NameBasis, rows: dict[DefinitionRef, dict], reading: PathPairs, actual: DefinitionRef, term: str,
    *, shifted: bool, implicit: bool, question: str,
) -> str:
    """只允许一个尚待确认的事件泛称。核对原话、所选时刻及各项共用的范围。"""
    # 只认各项实际共用的反向单值首跳。单独一条可达关系不能代替事件类型。
    owner = reading[0][0].start
    common = set.intersection(*({p.steps[0] for p in pair if len(p.steps) == 2} for pair in reading))
    bridge = None
    if len(common) == 1:
        step, = common
        if step.direction == "reverse" and rows[step.relation]["cardinality"] == "one-to-many":
            bridge = step.relation
    optional = shifted and basis.version in DISCOVERY_VERSIONS
    candidates = [
        p for p in basis.phrases if p.role in ("subject", "condition", "time", "reference")
        and (p.candidates & {owner, actual} or optional and not p.candidates or p.candidates == {bridge})
        and term in normalized(p.mention.text)
    ]
    if not _unnamed_event(term, rows):
        raise QuantityGap("unsupported")
    if not candidates and implicit and _shared_day(basis, actual):
        # 逐事件反查改变了读取起点，原路径共同指向的主体仍是用户所问。事件短称须连同时刻一起确认。
        start = basis.goals[0].paths[0].start
        if (
            all(
                p.role == "time" or basis.version in SEMANTIC_VERSIONS and _subject_pointer(p, start, rows)
                for p in basis.goals[0].support
            )
            and len(_DAY.findall(question)) == question.count(term) == 1
            and not any(
                term in p.mention.text for p in basis.phrases
                if basis.version not in SEMANTIC_VERSIONS or p.role != "focus"
            )
        ):
            return term
    if len(candidates) != 1:
        raise QuantityGap("unsupported")
    phrase, = candidates
    # 两种起点都按逐事件读法核对。各项反查同一主体时，归属边和事件类型可以共同指认事件。
    allowed = {owner, actual}
    edge_only = phrase.candidates == {bridge}
    if edge_only and (
        phrase.role not in ("condition", "reference") or not _shared_day(basis, actual)
        or any(p.role in ("condition", "reference") and p != phrase for p in basis.phrases)
    ):
        raise QuantityGap("unsupported")
    if bridge and (owner in phrase.candidates or edge_only):
        allowed.add(bridge)
    # 不能截取其他条件中的几个字，也不能让单项目标的条件影响另一项。
    if not phrase.candidates <= allowed or shifted and phrase.role != "condition" and not edge_only:
        raise QuantityGap("unsupported")
    if (phrase.role == "condition" or edge_only) and (
        normalized(phrase.mention.text) != term
        or any(phrase not in g.support for g in basis.goals)
        or any(p.role == "condition" and p != phrase for p in basis.phrases)
    ):
        raise QuantityGap("unsupported")
    return phrase.mention.text


def _event_terms(
    basis: NameBasis, rows: dict[DefinitionRef, dict], actual: DefinitionRef, question: str, names: set[str],
) -> tuple[str, str | None]:
    """取证起点改变须有独立的事件时间依据。未能绑定的共享俗称整段交还用户，不拆成两个限制。"""
    common = set.intersection(*(set(g.support) for g in basis.goals))
    times = [p for p in basis.phrases if p.role == "time" and not _observation(p)]
    # 实际列已按完整目录核准。无列号的业务日只能说明共同时间范围，不能据此自行指定另一时刻。
    day_only = (
        basis.version in DISCOVERY_VERSIONS and len(times) == 1 and times[0] in common
        and not times[0].candidates and _DAY.fullmatch(times[0].mention.text)
    )
    if not day_only and not any(
        p in common and p.candidates == {actual}
        and (_DAY.search(p.mention.text) or any(n in normalized(p.mention.text) for n in _labels(rows[actual])))
        for p in times
    ):
        raise QuantityGap("invalid_time")
    if len(basis.goals) < 2:
        return question, None
    # 后续仍逐项用完整名称和端名核实焦点。只有独立点名的终点才能支撑共用俗称。
    named = {g.target for g in basis.goals if g.focus.candidates == {g.target}}
    subjects = [
        p.mention for p in common if p.role == "subject" and len(p.candidates) == 1 and p.candidates <= named
        and normalized(p.mention.text) not in names
    ]
    if not subjects:
        return question, None
    mention = _one(subjects)
    quote = normalized(mention.text)
    if not _unnamed_event(quote, rows):
        raise QuantityGap("unsupported")
    return question[:mention.start] + " " + question[mention.start + len(mention.text):], mention.text


def _named_targets(ends, named) -> bool:
    """每个比较端都须有独立原词依据，同一段角色名不能同时证明两个终点。"""
    counts = Counter(name for labels in ends for name in labels & named)
    return all(any(counts[name] == 1 for name in labels) for labels in ends)


def _shared_pointer(goals, reading, ends, named) -> bool:
    """共同指代可落在起点或共同的中间对象。每个终点仍须有独立的类型名或端名。"""
    common = goals[0].focus
    targets = {g.target for g in goals}
    if len(targets) != len(goals) or len(targets) < 2 or not targets <= common.candidates or any(
        g.focus != common for g in goals
    ):
        return False
    # 只看每一项实际经过的类型。能从其中一条路径到达的对象不能代替全组共同指代。
    participants = set.intersection(*({s.start for path in pair for s in path.steps} for pair in reading))
    if not common.candidates - targets <= participants:
        raise QuantityGap("invalid_proposal")
    if not _named_targets(ends, named):
        raise QuantityGap("unsupported")
    # 点名了其中一端的焦点不能替另一端提问。指代起点或完整点名并列各端都可以。
    focus = normalized(common.mention.text)
    mentioned = [any(name in focus for name in labels) for labels in ends]
    if any(mentioned) and not all(mentioned):
        raise QuantityGap("invalid_proposal")
    return not any(mentioned)


def _joined_targets(text, remainder, matches, ends, mode) -> bool:
    """逻辑词须连接这组明确点名的终点，或紧接整组修饰变化。范围里的“都”不决定比较方式。"""
    markers = list(_COMBINE[mode].finditer(remainder))
    if len(markers) != 1 or not _DIFFERENT.search(remainder):
        return False
    marker, = markers
    labels = set.union(*ends)
    words = [m for m in matches if m[0] in labels]
    if len(words) != len(ends) or any(sum(m[0] in group for m in words) != 1 for group in ends):
        return False
    joins = [text[left.end():right.start()].strip() for left, right in zip(words, words[1:])]
    if marker[0] in ("或", "或者"):
        return marker[0] in joins and all(j in ("、", marker[0]) for j in joins)
    suffix = text[words[-1].end():].lstrip()
    return (
        all(j in ("和", "与", "及", "、") for j in joins)
        and suffix.startswith(marker[0]) and _DIFFERENT.match(suffix[len(marker[0]):].lstrip(" 有已")) is not None
    )


def _meaning(
    basis: NameBasis, rows: dict[DefinitionRef, dict], reading: PathPairs, question: str,
) -> tuple[DefinitionRef, str | None, str | None]:
    """逐项核对原文、双方角色和组合。第二项是要请用户确认的组合，直通时为空。"""
    text = normalized(question)
    goals = basis.goals
    targets = {goal.target for goal in goals}
    paths = basis.paths
    owner = reading[0][0].start
    shifted = owner != paths[0].start
    participants = {paths[0].start, *(s.end for path in paths for s in path.steps)}
    edges = {s.relation for path in paths for s in path.steps}
    clocks = [r for r, row in rows.items() if r.kind == "property"
              and row.get("objectType") == owner.ref and row.get("role") == "actualTime"]
    # 记录上可以有多个实际完成时刻。先找用户点名的列，再核实是否可筛；
    # 只有未点名时才按可筛资格提出唯一候选。其他实际时间仍存在时须明确问清这次采用哪一列。
    specified = [r for r in clocks if any(n in text for n in _labels(rows[r]))]
    usable_clocks = [r for r in clocks if rows[r].get("baseType") == "timestamp" and rows[r].get("filterable") is True]
    if not usable_clocks or not set(specified) <= set(usable_clocks):
        raise QuantityGap("invalid_time")
    actual = _one(specified or usable_clocks)
    # 明确指定某列等于当前时刻是另一项筛选，不能并入“当天截至观察时点”的范围。
    if any(_label(question[:m.start()], 0, _labels(rows[actual])) for m in _OBSERVE.finditer(question)):
        raise QuantityGap("invalid_time")

    allowed = participants | edges | {actual}
    for phrase in basis.phrases:
        if phrase.role == "quantity" or not phrase.candidates <= allowed:
            raise QuantityGap("unsupported")
        if phrase.role == "time" and not phrase.candidates <= {actual}:
            raise QuantityGap("invalid_time")
    # 两个方向的业务端名都可出现在原问里，执行只能从实际出站端取名。
    hops = {s for pair in (*reading, paths) for path in pair for s in path.steps}
    roles = {s: normalized(_end(rows[s.relation], s.direction)) for s in hops}
    names = {label for r in allowed for label in _labels(rows[r])} | set(roles.values())
    suggestion = None
    if shifted:
        remaining, suggestion = _event_terms(basis, rows, actual, question, names)
        text = normalized(remaining)
    # 业务名内部也可能含“或”“全部”。只在名称之外核对逻辑联结词，不依赖引文先后。
    pattern = re.compile("|".join(map(re.escape, sorted(names, key=len, reverse=True))))
    matches = list(pattern.finditer(text))
    ends = [
        _labels(rows[g.target]) | {roles[p.steps[-1]] for p in pair}
        for g, pair in zip(goals, reading, strict=True)
    ]
    named = {m[0] for m in matches}
    remainder = pattern.sub(" ", text)
    shared = _shared_pointer(goals, reading, ends, named)
    modes = {mode for mode, rule in _COMBINE.items() if rule.search(remainder)}
    combine = basis.combine
    if modes and modes != {combine}:
        # 分项提议没有给出合并结论。仅按原文唯一明确的逻辑提出确认，不改原件或已选的相反组合。
        if combine != "separate" or len(modes) != 1 or not _shared_day(basis, actual):
            raise QuantityGap("invalid_proposal")
        combine, = modes
        if not _joined_targets(text, remainder, matches, ends, combine):
            raise QuantityGap("invalid_proposal")
    if not _CHANGE.search(remainder) or combine != "separate" and re.search("相同|一致", remainder):
        raise QuantityGap("unsupported")
    confirm = shifted or not _DAY.search(remainder) or len(goals) > 1 and not modes or len(clocks) > 1 and not specified
    confirm |= combine != basis.combine
    for part in (_DAY, _CHANGE, *_COMBINE.values(), _OBSERVE, _JOIN):
        remainder = part.sub(" ", remainder)
    unknown = remainder.split()
    if unknown:
        # 已知名称中的短称不能证明含义。确实没有名称依据的事件表述要原样交还用户判断。
        if not all(_simple(word) for word in unknown):
            raise QuantityGap("unsupported")
        # 完整端名已在上面核过。条件恰好是较长名称的一部分，仍要核实它是否限定每一项。
        conditions = {normalized(p.mention.text) for p in basis.phrases if p.role in ("condition", "reference")}
        unmatched = [word for word in unknown if word in conditions or not any(word in n for n in names)]
        if unmatched:
            if (
                suggestion is not None or len(unmatched) != 1 or len(usable_clocks) != 1
                or named & (_labels(rows[owner]) | _labels(rows[actual]))
            ):
                raise QuantityGap("unsupported")
            # 是否共用同一段指代与能否确认共同事件是两个判断。分开摘录也要在原话中核准两端与组合。
            implicit = shared or (
                basis.version in SEMANTIC_VERSIONS and modes == {combine} and _named_targets(ends, named)
            )
            suggestion = _suggested_event(
                basis, rows, reading, actual, unmatched[0], shifted=shifted, implicit=implicit, question=question,
            )
        confirm = True

    routes = _routes(rows, targets)
    roots = {start for start, end in routes if len(routes[start, end]) >= 2}
    if not named & _labels(rows[owner]):
        confirm = True
        if any(
            start != owner and all(len(routes[start, target]) >= 2 for target in targets)
            for start in roots
        ):
            raise QuantityGap("clarify")
    confirm |= shared
    for goal, pair in zip(goals, reading, strict=True):
        target = goal.target
        if (
            target not in goal.focus.candidates or goal.gap == "unsupported"
            or len(set(pair)) != 2 or not set(pair) <= routes[owner, target]
        ):
            raise QuantityGap("invalid_link")
        # 末端类型必须有原词依据。允许用明确的角色名指代该端，不能把两个所求对调。
        labels = {n for n in _labels(rows[target]) if n in text}
        if any(
            r != target and r.kind == "objectType" and labels & _labels(row) for r, row in rows.items()
        ):
            raise QuantityGap("clarify")
        terminals = {roles[path.steps[-1]] for path in pair}
        focus = normalized(goal.focus.mention.text)
        if not labels and not terminals & named:
            raise QuantityGap("unsupported")
        # 若焦点只说“是否变化”，可以由双方角色或共用的支持片段指明对象。两项分别点名时不得串用。
        explicit = len(terminals) == 2 and terminals <= named
        if not shared and not any(n in focus for n in labels | terminals) and not (
            _CHANGE.search(focus) and (
                explicit or any(n in normalized(p.mention.text) for p in goal.support for n in labels | terminals)
            )
        ):
            raise QuantityGap("invalid_proposal")
        for other in routes[owner, target] - set(pair):
            last = other.steps[-1]
            if not explicit or normalized(_end(rows[last.relation], last.direction)) in terminals:
                raise QuantityGap("clarify")
        confirm |= not explicit or goal.gap != "none"
    return actual, combine if confirm else None, suggestion


def _permissions(
    policy: PathPolicy, access: DeliveryAccess, types: tuple[DefinitionRef, ...], rows: dict[DefinitionRef, dict],
) -> tuple[tuple[DefinitionRef, PathAccess], ...]:
    """沿已核路径逐类型核权。起点始终需要可筛的分区，其他类型不得把别处的列带入投影。"""
    result = []
    for ref in types:
        permission = policy(access, ref) if policy else None
        if (
            type(permission) is not PathAccess or type(permission.global_rows) is not bool
            or type(permission.display) is not tuple or len(set(permission.display)) != len(permission.display)
            or ref == types[0] and (not permission.plant or permission.global_rows)
            or permission.plant and permission.global_rows
        ):
            raise QuantityGap("not_authorized")
        fields = (*permission.display, permission.plant) if permission.plant is not None else permission.display
        if any(
            type(column) is not DefinitionRef or column.kind != "property"
            or column not in rows or rows[column].get("objectType") != ref.ref for column in fields
        ):
            raise QuantityGap("not_authorized")
        if permission.plant is not None and rows[permission.plant].get("baseType") != "string":
            raise QuantityGap("missing_scope")
        result.append((ref, permission))
    return tuple(result)


async def prepare_paths(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, scope: ScopeGrant | None,
    access: DeliveryAccess, policy: PathPolicy,
) -> PathPlan | str:
    """首问、确认和回看共用。合并核实类型、键、关系与选列，等候后重核许可，只交回本次访问的原件。"""
    if stop := words.check():
        return stop
    if not {"objectType", "property", "linkType"} <= set(words.kinds):
        return "not_authorized"
    if (
        basis.version not in PATH_VERSIONS or not basis.goals
        or any(g.operation != "compare" or g.claims or len(g.paths) != 2 for g in basis.goals)
    ):
        return "unsupported"
    zone = session.directory_zone(session.view.zone)
    if (
        not zone or type(intent) is not EventIntent or intent.error()
        or event_instant(intent.as_of) != words.intake.observed_at
        or (session.view.task_id, session.view.authorization) != (access.owner.run_id, access.authorization)
        or (session.access._application, session.access._ontology) != (access.owner.application, access.owner.ontology)
        or scope is not None and (
            type(scope) is not ScopeGrant or not scope.same_terms(intent) or scope.context.get("asOf") != intent.as_of
        )
    ):
        return "missing_scope"
    day = intent.business_date(zone.key)
    if not day or day != words.intake.observed_at.astimezone(zone).date().isoformat():
        return "invalid_day"
    start = local_instant(date.fromisoformat(day), time(), zone)
    if start is None:
        return "invalid_time"
    try:
        refs = {DefinitionRef(*r): r for r, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
        rows = {r: words.rows[ref] for r, ref in refs.items()}
        proposed = tuple(g.paths for g in basis.goals)
        reading = _read_paths(proposed, rows)
        owner = reading[0][0].start
        hops = tuple(dict.fromkeys(s for pair in reading for path in pair for s in path.steps))
        types = tuple(dict.fromkeys([owner, *(s.end for s in hops)]))
        if scope is not None and not scope.ordinary(*(r.ref for r in types)):
            return "snapshot_required"
        actual, pending, suggestion = _meaning(basis, rows, reading, session.view.question)
        combine = pending or basis.combine
        permissions = _permissions(policy, access, types, rows)
        plant = permissions[0][1].plant
        # 题面要用的名称与 SDK 需要的内部主键分开。未核准展示的键即使作为唯一选列也不能显示。
        display = tuple(dict.fromkeys((
            *types, actual, plant, *(s.relation for s in hops), *(r for _, p in permissions for r in p.display),
        )))
        required = {refs[r] for r in display}
        properties = {r.ref: ref for r, ref in refs.items() if r.kind == "property"}
        keys = {r: _primary(rows[r], properties) for r in types}
        if not all(keys.values()):
            return "missing_key"
        required.update(keys.values())
        if stop := words.check() or await session.verify(tuple(r for r in words.rows if r in required)):
            return stop
        if permissions != _permissions(policy, access, types, rows):
            return "not_authorized"
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        docs = {r: session.details[refs[r]] for r in display}
        if any(not (doc.definition.get("name") or "").strip() for r, doc in docs.items() if r.kind != "linkType"):
            return "incomplete"
        objects = {r: ObjectType(docs[r], session.details[keys[r]]) for r in types}
        columns = {}
        for ref, permission in permissions:
            obj = objects[ref]
            key_type(session.access, obj)
            selected = ((actual,) if ref == owner else ()) + permission.display
            projection = tuple(docs[r] for r in dict.fromkeys(selected)) or (obj.primary_key,)
            _projection(session.access, obj, projection)
            columns[obj.name] = projection
        where = (
            Condition(docs[plant], "eq", intent.plant), Condition(docs[actual], "gte", start.isoformat()),
            Condition(docs[actual], "lte", intent.as_of),
        )
        _filters(session.access, objects[owner], where)
        # 原提议的首跳不发查询，也必须能从主体这一侧核实当前发布、可查端名和方向。
        subject = proposed[0][0].start
        if subject != owner:
            fork = next(s for s in hops if s.end == subject)
            step(session, objects[subject], objects[owner], docs[fork.relation], "forward")
        steps = {
            s: step(session, objects[s.start], objects[s.end], docs[s.relation], s.direction) for s in hops
        }

        def route(path: ProposedPath) -> PathRoute:
            labels = [_end(docs[s.relation].definition, s.direction) for s in path.steps]
            return PathRoute("的".join(labels), tuple(steps[s] for s in path.steps))

        pairs = tuple(
            PathPair(docs[g.target].definition["name"], *(route(path) for path in pair))
            for g, pair in zip(basis.goals, reading, strict=True)
        )
        if any(normalized(pair.left.label) == normalized(pair.right.label) for pair in pairs):
            return "clarify"
        label, prompt = docs[owner].definition["name"], None
        if pending:
            comparisons = "、".join(f"“{p.left.label}”与“{p.right.label}”" for p in pairs)
            mode = {"any": "任一项变化", "all": "全部变化", "separate": "逐项核对"}[combine]
            prefix = f"你说的“{suggestion}”，" if suggestion else ""
            site = f"{docs[plant].definition['name']} {intent.plant}"
            clock = docs[actual].definition["name"]
            scope_text = f"{site}，{clock}从 {day} 00:00 到 {moment(intent.as_of, zone)}（含结束时刻）。"
            # 引号标明发布原名，避免给名称再补一个“记录”。
            if subject != owner:
                name = docs[subject].definition["name"]
                question = f"只按“{label}”核对“{name}”吗？"
                scope_text += f"只看有“{label}”的“{name}”，同一“{name}”的多笔记录分开核对。"
            else:
                question = f"只按“{clock}”筛选“{label}”吗？"
            prompt = f"{prefix}{question}\n{scope_text}\n逐笔比较{comparisons}（{mode}）。"
        return PathPlan(
            objects[owner], where, docs[actual], columns, pairs, combine, permissions, label, prompt, display,
            proposed,
        )
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError):
        return "incomplete"
