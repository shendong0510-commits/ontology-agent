"""用同一份获准目录核实显式路线。只有缺失的关系才检查能否沿唯一声明补齐。"""

from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .local_goals import PathStep, ProposedPath
from .path_names import directions, single_valued


def directed_steps(rows: dict[DefinitionRef, dict]) -> tuple[PathStep, ...]:
    """按当前目录重建两端、基数与真实出站方向。两端未获准的关系不能用于建议。"""
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    hops = []
    for ref, row in rows.items():
        if ref.kind != "linkType":
            continue
        for direction, _ in directions(row):
            side, other = ("from", "to") if direction == "forward" else ("to", "from")
            start, end = types.get(row[side]), types.get(row[other])
            if start and end and start != end:
                hops.append(PathStep(start, ref, direction, end, single_valued(row, direction)))
    return tuple(hops)


def hinted_steps(paths: tuple[ProposedPath, ...], edges: tuple[PathStep, ...]) -> tuple[PathStep, ...]:
    """先逐条核对方向和连续性，再合并重复提示。调用方仍要核实每一步属于哪项事实。"""
    allowed = set(edges)
    steps = {}
    for path in paths:
        if not 1 <= len(path.steps) <= 2:
            raise QuantityGap("invalid_link")
        current = path.start
        for hop in path.steps:
            if hop.start != current or hop not in allowed or hop.end == path.start:
                raise QuantityGap("invalid_link")
            steps[hop] = None
            current = hop.end
    return tuple(steps)


def direct_step(
    start: DefinitionRef, end: DefinitionRef, edges: tuple[PathStep, ...], *,
    owner_rows: dict[DefinitionRef, dict] | None = None,
) -> tuple[PathStep, set[PathStep]]:
    """核准唯一可查直连，同时交回完整两跳路线上的竞争边。指定归属目录时只比较单值归属。"""
    direct = [h for h in edges if h.start == start and h.end == end]
    if not direct:
        raise QuantityGap("invalid_link")
    if len(direct) != 1:
        raise QuantityGap("clarify")
    hop, = direct
    if owner_rows is not None and not hop.single_valued:
        raise QuantityGap("invalid_link")

    def can_compete(edge: PathStep, *, reverse: bool) -> bool:
        if owner_rows is None:
            return True
        # 从上级反查到的两跳也要按主体到上级的基数判断。这里仅排歧，不授予反向读取。
        if not reverse:
            return edge.single_valued
        direction = "reverse" if edge.direction == "forward" else "forward"
        return single_valued(owner_rows[edge.relation], direction)

    indirect = set()
    for a, b in ((start, end), (end, start)):
        # 不同的直连角色即使仅开放反向也会改变口径，不能按另一端的基数排除。
        if any(h.start == a and h.end == b and h.relation != hop.relation for h in edges):
            raise QuantityGap("clarify")
        candidates = tuple(h for h in edges if can_compete(h, reverse=a == end))
        via = {h.end for h in candidates if h.start == a} & {h.start for h in candidates if h.end == b}
        indirect.update(h for h in candidates if h.start == a and h.end in via or h.end == b and h.start in via)
    return hop, indirect


def unique_step(
    start: DefinitionRef, end: DefinitionRef, edges: tuple[PathStep, ...], *,
    owner_rows: dict[DefinitionRef, dict] | None = None,
) -> PathStep:
    """调用方未向用户确认关系时，直连和间接路线不能同时成立。"""
    hop, indirect = direct_step(start, end, edges, owner_rows=owner_rows)
    if indirect:
        raise QuantityGap("clarify")
    return hop
