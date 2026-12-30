"""核实单厂事件所需的直接外键与每页行权。授权集合不能反过来决定用户所问的范围。"""

from ontology_agent.adapters.platform import ObjectPage
from ontology_agent.adapters.platform._objects import verified
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.domain.event_window import EventPlantScope
from ontology_agent.domain.link_basis import LinkBasis
from ontology_agent.domain.selection import DefinitionRef

from .grounding import DefinitionSession, LocatedDefinitions, LocatedLinks


def link_basis(links: LocatedLinks) -> LinkBasis:
    """按值保留本次核准的关系，原件与签发权仍留在本次访问内。"""
    path, = links.candidates
    return LinkBasis(
        DefinitionRef(*path.start), DefinitionRef(*path.target), DefinitionRef(*path.link),
        path.direction, path.api_name, path.detail_source, links.mention, links.choice_source,
    )


def scoped_link(session: DefinitionSession, start: LocatedDefinitions) -> LinkBasis | None:
    """起点读取前就须核准实际出站端。多对多可能经未单列行权的关联表，不能凭回包猜测。"""
    binding = session._semantic
    if not binding or not session.owns_link(binding.link, start, binding.target):
        return None
    path, = binding.link.candidates
    if path.start.ref == path.target.ref:
        return None
    header = next((row for ref, row in zip(session.directory.refs, session.directory.items, strict=True)
                   if ref is path.link), None)
    detail = session.details.get(path.link)
    if not header or detail is None or detail.ref is not path.link or detail.request_id != path.detail_source:
        return None
    try:
        row = verified(session.access, detail, "linkType")
    except ReadFailure:
        return None
    if row.get("cardinality") not in ("one-to-one", "one-to-many") or header.get("cardinality") != row["cardinality"]:
        return None
    return link_basis(binding.link)


def covers_plant(page: ObjectPage, scope: EventPlantScope, *types: str) -> bool:
    """每个预期类型都恰限一厂。更宽授权可能改变唯一性，也不能在本地筛掉多余行。"""
    return (
        len(page.row_scope) == len(types) == len(set(types))
        and {s["objectType"] for s in page.row_scope} == set(types)
        and all(s["rows"] == "plants" and s.get("plants") == [scope.plant] for s in page.row_scope)
    )
