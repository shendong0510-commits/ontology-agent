"""签发时逐对筛选可比较的路线，绑定时用取证端的同一判据核实整组。"""

from ontology_agent.adapters.models import available
from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .inline_goals import _path_start
from .local_goals import ProposedPath
from .local_names import LocalRef
from .path_goals import _resolve


def aligned(pairs: tuple[tuple[ProposedPath, ...], ...], rows: dict[DefinitionRef, dict]) -> bool:
    """核对非空比较组的起点和逐条对齐能力。这里不授予读取权，也不排除其他可行解释。"""
    # 路径计划还依赖提议入口。到核实目录时再引入，避免两个入口在加载时互相引用。
    from .path_plan import _read_paths

    try:
        _read_paths(pairs, rows)
    except QuantityGap:
        return False
    return True


def eligible_pairs(
    names: list[dict], refs: tuple[LocalRef, ...], visible: dict[CatalogRef, dict],
) -> tuple[str, ...]:
    """从本轮临时号还原方向。每条路线只解一次，保留所有合格对，枚举上限由菜单决定。"""
    candidates = available.candidate_pairs(names)
    if not candidates:
        return ()
    rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
    table = dict(enumerate(refs, 1))
    types = {r.ref: r for r in refs if isinstance(r, DefinitionRef) and r.kind == "objectType"}
    paths = {}
    for key in {route for pair in candidates.values() for route in pair}:
        steps = available._steps(key)
        start = _path_start(steps, names)
        path = _resolve(dict(start=start, steps=steps), table, types, rows, cardinality=True)
        if path is None:
            raise ValueError("invalid_link")
        paths[key] = path
    return tuple(
        code for code, (left, right) in candidates.items() if aligned(((paths[left], paths[right]),), rows)
    )
