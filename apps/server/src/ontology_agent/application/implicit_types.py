"""沿同批命中及其直接依赖找回类型，附上完整目录内的一跳线索。全程不补读、不签发绑定。"""

from dataclasses import dataclass, field

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.adapters.platform._objects import verified
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent.grounding import link_ends, usable
from ontology_agent.domain.grounding import Mention

from .grounding import Candidate, DefinitionSession, LocatedDefinitions


@dataclass(frozen=True, repr=False)
class Support:
    """保留原词位置和该次命中的引用与请求。via 仅标出从原词起点另沿目录发现的链接。"""

    mention: Mention
    hit: Candidate
    via: CatalogRef | None = None


@dataclass(frozen=True, repr=False)
class TypeOption:
    """合并同一类型的全部出处。没有详情请求时仅有目录依据。"""

    ref: CatalogRef
    detail_source: str | None
    sources: tuple[Support, ...]


@dataclass(frozen=True, repr=False)
class LinkOption:
    """一个实际可查方向的线索。端名取自出发端，只有目录依据时没有详情请求。"""

    link: CatalogRef
    start: CatalogRef
    target: CatalogRef
    direction: str
    api_name: str
    detail_source: str | None
    sources: tuple[Support, ...]


@dataclass(frozen=True)
class TypeView:
    """只供本轮语义核对。缺口仅记录原因，不带不可见的类型和关系标识。"""

    reason: str
    types: tuple[TypeOption, ...] = field(default=(), repr=False)
    links: tuple[LinkOption, ...] = field(default=(), repr=False)
    directory_sources: tuple[str, ...] = field(default=(), repr=False)
    gaps: tuple[str, ...] = ()


def _type_view(session: DefinitionSession, batch: tuple[LocatedDefinitions, ...], limit: int) -> TypeView:
    """仅由原词提议入口在交接前调用。总数按类型和有向链接去重，超过上限不截取。"""
    if type(limit) is not int or limit < 1:
        return TypeView("invalid_limit")
    directory = session.directory
    complete = directory.stop is None
    rows = dict(zip(directory.refs, directory.items, strict=True)) if complete else {}
    # 目录条目是可变字典，只有对上本轮核准的不可变引用才能作为一跳依据。
    if any((row.get("kind"), row.get("id"), row.get("version")) != ref for ref, row in rows.items()):
        return TypeView("conflict")
    gaps = set() if complete else {"partial_directory"}

    # 详情可能因不同词的依赖而重取。核对本次访问原件，仍将每次命中的原请求留在 Support。
    details = {}
    for ref, detail in session.details.items():
        if ref.kind not in ("property", "objectType", "linkType"):
            continue
        try:
            doc = verified(session.access, detail, ref.kind)
        except ReadFailure:
            return TypeView("conflict")
        if detail.ref is not ref or not usable(doc.get("status"), session.allow_trial):
            return TypeView("conflict")
        if ref in rows and any(
            rows[ref].get(k) != doc.get(k) for k in ("status", "objectType", "from", "to", "queryable", "ends")
        ):
            return TypeView("conflict")
        details[ref] = detail

    # 大目录只能从已核的直接依赖取类型。完整目录则须看到获准的类型条目。
    visible = {
        ref.ref: ref for ref in (rows if complete else details)
        if ref.kind == "objectType" and (not complete or usable(rows[ref].get("status"), session.allow_trial))
    }
    hits = {}
    for item in batch:
        for hit in item.candidates:
            if hit.ref.kind not in ("property", "objectType", "linkType"):
                continue
            if hit.ref not in details or details[hit.ref].ref is not hit.ref:
                return TypeView("conflict")
            hits.setdefault(hit.ref, []).append(Support(item.mention, hit))

    def endpoint(name: str | None, parent: CatalogRef) -> CatalogRef | None:
        """必须是这一项要求的类型，不能借用同批另一个词带回的同名详情。"""
        ref = visible.get(name)
        if ref is None:
            gaps.add("missing_endpoint")
            return None
        if parent in details and (
            ref not in details or not any(dep is ref for dep in details[parent].requires)
        ):
            gaps.add("missing_dependency")
            return None
        return ref

    seeds = {}
    for ref, sources in hits.items():
        if ref.kind == "objectType":
            owner = ref
        elif ref.kind == "property":
            name, _, local = ref.ref.partition(".")
            declared = details[ref].definition.get("objectType")
            if not declared or not local or "." in local or local.strip() != local:
                gaps.add("missing_owner")
                continue
            if declared != name:
                return TypeView("conflict")
            owner = endpoint(name, ref)
            if owner is None:
                continue
        else:
            continue
        seeds.setdefault(owner, []).extend(sources)
    if len(seeds) > limit:
        return TypeView("limit")

    # 先固定起点。后面加入的关系两端及邻居绝不能再引出第二跳。
    objects = {ref: list(sources) for ref, sources in seeds.items()}
    links = []
    for ref in rows if complete else hits:
        if ref.kind != "linkType":
            continue
        row = rows[ref] if complete else details[ref].definition
        if not usable(row.get("status"), session.allow_trial):
            continue
        left, right = row.get("from"), row.get("to")
        anchors = []
        if complete and seeds:
            if not left and not right:
                gaps.add("missing_endpoint")
            anchors = [anchor for name in dict.fromkeys((left, right)) if (anchor := visible.get(name)) in seeds]
        direct = hits.get(ref, [])
        if not direct and not anchors:
            continue
        head, tail = endpoint(left, ref), endpoint(right, ref)
        for side in dict.fromkeys((head, tail)):
            if side and direct:
                objects.setdefault(side, []).extend(direct)
        # 链接命中的已核一端可以单独保留。仅沿目录发现邻居时则两端都须可见。
        sources = list(direct)
        for anchor in anchors if head and tail else ():
            support = [Support(s.mention, s.hit, ref) for s in seeds[anchor]]
            sources.extend(support)
            other = tail if anchor is head else head
            if other is not anchor:
                objects.setdefault(other, []).extend(support)
        if len(objects) + len(links) > limit:
            return TypeView("limit")
        if not head or not tail:
            continue

        # 从终点发现也不改变查询方向。自关联单独核实两端，缺失一端不能冒用另一端的名称。
        allowed = row.get("queryable")
        if not allowed or not set(allowed) <= {"forward", "reverse"}:
            gaps.add("missing_direction")
            continue
        for start, target, direction in ((head, tail, "forward"), (tail, head, "reverse")):
            if direction not in allowed:
                continue
            ends = link_ends(dict(row, queryable=[direction]), start.ref, target.ref, None)
            if not ends:
                gaps.add("missing_end_name")
                continue
            source = details[ref].request_id if ref in details else None
            links.append(LinkOption(ref, start, target, direction, ends[0][1], source, tuple(sources)))
            if len(objects) + len(links) > limit:
                return TypeView("limit")

    types = tuple(
        TypeOption(ref, details[ref].request_id if ref in details else None, tuple(sources))
        for ref, sources in objects.items()
    )
    reason = "incomplete" if gaps else "candidates" if types else "unresolved"
    return TypeView(reason, types, tuple(links), directory.request_ids, tuple(sorted(gaps)))
