"""在规则宿主的可见目录里核对关联名单的所指。提议只提供原词线索，不能替用户选定业务角色。"""

from collections import defaultdict

from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .clarification import _distinct
from .fact_paths import directed_steps, hinted_steps
from .local_goals import PathStep
from .measure_plan import _one
from .name_proposal import NameBasis
from .path_names import single_valued
from .path_plan import _end
from .proposed_scope import _labels, _simple


type Route = tuple[PathStep, ...]


def proposed_route(basis: NameBasis, owner: DefinitionRef, rows: dict) -> tuple[Route, Route]:
    """提议可以从另一端描述。逐跳按同一关系核实从规则宿主出发的单值方向，不随意换边。"""
    paths = basis.paths
    if not paths:
        if any(g.relation for g in basis.goals):
            raise QuantityGap("invalid_link")
        return (), ()
    edges = directed_steps(rows)
    path = _one(list(paths))
    proposed = hinted_steps(paths, edges)
    if owner not in (path.start, path.end) or any(
        g.relation and (len(proposed) != 1 or g.relation != proposed[0].relation) for g in basis.goals
    ):
        raise QuantityGap("invalid_link")
    if path.start == owner:
        route = proposed
    else:
        route = tuple(PathStep(h.end, h.relation, "reverse" if h.direction == "forward" else "forward", h.start, True)
                      for h in reversed(proposed))
    if any(not h.single_valued or h not in edges for h in route):
        raise QuantityGap("invalid_link")
    return proposed, route


def role_names(hop: PathStep, rows: dict) -> set[str]:
    """只按出站侧的业务端名和关系名核对角色。未开放的方向不能显示或派发。"""
    row = rows[hop.relation]
    side = "from" if hop.direction == "forward" else "to"
    name = row.get("ends", {}).get(side, {}).get("name")
    return _labels(row) | ({normalized(name)} if name else set())


def matches_type(text: str, names: set[str]) -> bool:
    """匹配完整原词，不从独立条件、数字或分开的字片拼出简称。"""
    return text in names or _simple(text) and any(text in name for name in names)


def _hop_label(hop: PathStep, rows: dict) -> str:
    """出站角色和对象同名时只展示一次。签发仍保留原关系与方向。"""
    role = _end(rows[hop.relation], hop.direction)
    target = rows[hop.end]["name"]
    return target if role == target else f"{role}（{target}）"


def related_routes(
    route: Route, rows: dict, targets: set[str], roles: set[str], middle: set[str],
) -> tuple[tuple[str, Route], ...]:
    """按原话限定终点、桥接对象和方向。完整竞争一起签发，不能因某项不可读就只剩另一项。"""
    if not route:
        return (("", ()),)
    if not targets and not roles & role_names(route[-1], rows):
        raise QuantityGap("filter_target")

    owner = route[0].start
    # 把缺少出站方向的声明也保留下来核对竞争。没有真实查询方向的边永远不能签发。
    outgoing = defaultdict(list)
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    for ref, row in rows.items():
        if ref.kind != "linkType":
            continue
        for direction, left, right in (("forward", "from", "to"), ("reverse", "to", "from")):
            a, b = types.get(row.get(left)), types.get(row.get(right))
            if a and b and a != b:
                outgoing[a].append(PathStep(a, ref, direction, b, single_valued(row, direction)))
    allowed = set(directed_steps(rows))
    direct = {h.end for h in allowed if h.start == owner and h.single_valued}

    def paths():
        for first in outgoing[owner]:
            yield (first,)
            for last in outgoing[first.end]:
                if last.end != owner:
                    yield first, last

    found = []
    for hops in paths():
        end = hops[-1].end
        # 仅中间对象、属性或别处的关系名出现简称，并不说明用户要列这个终点。
        labels = _labels(rows[end])
        if not all(matches_type(t, labels) for t in targets):
            continue
        if middle and (len(hops) != 2 or not all(matches_type(t, _labels(rows[hops[0].end])) for t in middle)):
            continue
        if roles:
            names = [role_names(h, rows) for h in hops]
            if not roles <= set.union(*names) or not targets and not roles & names[-1]:
                continue
        if not all(h.single_valued for h in hops):
            # 未点名的多值绕行不改变已有直接归属。仅在长别名中重合一个字，也不足以扩大到一批明细。
            # 正式名称、独立别名、明指的角色与中间对象仍须核实，不能靠裁掉它们制造唯一。
            formal = normalized(rows[end]["name"])
            weak_alias = all(len(t) == 1 and t not in formal and t not in labels for t in targets)
            if len(hops) == 2 and not middle and not roles and (end in direct or weak_alias):
                continue
            raise QuantityGap("filter_target")
        if any(h not in allowed for h in hops):
            raise QuantityGap("filter_target")
        label = " → ".join(_hop_label(h, rows) for h in hops)
        found.append((label, hops))
    if route not in (hops for _, hops in found):
        raise QuantityGap("filter_target")
    # 保持既有不可区分角色的停因。不得用内部关系标识或目录序号给同名关系强行编号。
    if not _distinct("选择关联对象", [*(label for label, _ in found), "不采用"]):
        raise QuantityGap("clarify")
    return tuple(sorted(found, key=lambda item: normalized(item[0])))
