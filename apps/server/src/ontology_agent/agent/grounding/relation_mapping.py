"""对照已核实的类型和链接定义，从起点一侧判断可用的一步关联。"""

from ontology_agent.domain.grounding import Mention

from .ontology_retrieval import normalized


def connects(link: dict, start: str, target: str) -> bool | None:
    """按类型对找齐双向竞争链接。缺端点且已知一侧仍可能相关时，不能排除该链接。"""
    left, right = link.get("from"), link.get("to")
    if not left or not right:
        known = left or right
        return None if not known or known in (start, target) else False
    return (left, right) in ((start, target), (target, start))


def link_ends(
    link: dict, start: str, target: str, mention: Mention | None,
) -> tuple[tuple[str, str], ...] | None:
    """返回允许的方向与起点端名。空集表示没有匹配方向，None 表示缺依据，不能排除竞争。"""
    allowed = link.get("queryable")
    if not allowed or not set(allowed) <= {"forward", "reverse"}:
        return None
    word = normalized(mention.text) if mention else None
    matches = []
    # 自关联的两端可能都可用。端名必须取自实际出发侧，不能改用链接标识或对端名称。
    for side, other, direction in (("from", "to", "forward"), ("to", "from", "reverse")):
        if (link.get(side), link.get(other)) != (start, target) or direction not in allowed:
            continue
        end = link.get("ends", {}).get(side, {})
        api = end.get("apiName")
        if not isinstance(api, str) or not api or api.strip() != api:
            return None
        # 只认原话的确切限定。旧端名、扩展词或部分命中不能改选剩下的端。
        if word is None or word in (normalized(api), normalized(end.get("name", ""))):
            matches.append((direction, api))
    return tuple(matches)
