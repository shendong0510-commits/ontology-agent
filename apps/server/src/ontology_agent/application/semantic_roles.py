"""按受信角色核实原话的必要含义。只有整组语义确定后才向首读签发本次引用。"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import product
from typing import Literal

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.adapters.platform._objects import verified
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent import grounding
from ontology_agent.agent.grounding.ontology_retrieval import Overlap, focus_overlaps
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .grounding import Candidate, DefinitionSession, InitialTask, LinkCandidate, LocatedDefinitions, LocatedLinks
from .implicit_types import Support
from .mention_proposals import MentionResult


@dataclass(frozen=True, repr=False)
class TypeRole:
    """原词指类型、属性的所属类型或一项具体属性。声明不接受定义编号。"""

    mention: Mention
    kind: Literal["type", "owner", "field"] = "type"


@dataclass(frozen=True, repr=False)
class Roles:
    """本轮用途和核准出处。只给起点时查一种类型，明确出发端时可由该端找回两端。"""

    purpose: str
    source: str
    start: TypeRole | None = None
    target: TypeRole | None = None
    departure: Mention | None = None


@dataclass(frozen=True, repr=False)
class RuleFocus:
    """保留规则线索与当次目录出处。名称候选提供待确认的类型，不产生用户确指的词面命中。"""

    mention: Mention
    rule: CatalogRef
    start: CatalogRef
    target: CatalogRef
    observed_at: datetime
    proposed: bool = False


@dataclass(frozen=True, repr=False)
class EventBatch:
    """一步关联的原文只作为整组核定。实例词不进入类型或关系检索。"""

    instance: Mention
    roles: Roles
    focus: RuleFocus | None = None


@dataclass(repr=False)
class SemanticGrant:
    """受信运行端在实际任务上批准角色，收回许可或更换声明会使整组结果失效。"""

    task: InitialTask
    roles: Roles
    allowed: bool


@dataclass(frozen=True, repr=False)
class SemanticValue:
    """与目录顺序、连接和请求号无关的含义。名称、版本或必要出处改变时须重新判断。"""

    start: DefinitionRef
    target: DefinitionRef | None
    link: DefinitionRef | None
    direction: str | None
    api_name: str | None
    end_name: str | None
    start_field: DefinitionRef | None
    target_field: DefinitionRef | None
    weak: frozenset[str]
    definitions: frozenset[tuple[DefinitionRef, str, str, frozenset[str]]]
    # 只描述本解释的 target，定义及内容版本由 target 给出。没有重合时仍保留原有整词依据。
    overlaps: frozenset[Overlap]
    # 仅反向可查的端只用于复核无边依据，不能充当本题的查询端。
    opposite_ends: frozenset[tuple[DefinitionRef, str, str, str | None]]


@dataclass(frozen=True, repr=False)
class _Endpoint:
    """同一类型可以有多份支持。只有需要具体字段时才按字段区分。"""

    owner: Candidate
    sources: tuple[Support, ...] = ()
    attribute: DefinitionRef | None = None

    @property
    def weak(self) -> bool:
        return bool(self.sources) and not any(
            hit.index == 0 and hit.exact for source in self.sources for hit in source.hit.matches
        )


@dataclass(frozen=True, repr=False)
class SemanticOption:
    """保留一种解释的本次依据。跨访问只能比较 value，不得沿用其余原件。"""

    value: SemanticValue
    start: _Endpoint
    target: _Endpoint | None
    link: LinkCandidate | None

    @property
    def missing_link(self) -> bool:
        """只查起点的旧用途无需关系。明确要查两端时，无边解释只供用户确认类型。"""
        return self.target is not None and self.link is None


@dataclass(frozen=True)
class SemanticBinding:
    """clarify 保留全部可确认的解释。缺口不带候选，只有 bound 具有读取所需的签发原件。"""

    reason: str
    roles: Roles | None = field(default=None, repr=False)
    options: tuple[SemanticOption, ...] = field(default=(), repr=False)
    directory_sources: tuple[str, ...] = field(default=(), repr=False)
    check: Callable[[], str | None] | None = field(default=None, repr=False)
    start: LocatedDefinitions | None = field(default=None, repr=False)
    target: LocatedDefinitions | None = field(default=None, repr=False)
    link: LocatedLinks | None = field(default=None, repr=False)


def _required(roles: Roles) -> tuple[tuple[Mention, str], ...]:
    """只有已核准为出发端的原词能限制关系，两端都明确时也可不限定出发端。"""
    if not isinstance(roles, Roles) or not roles.start and not roles.departure:
        return ()
    if not all(isinstance(s, str) and s.strip() for s in (roles.purpose, roles.source)):
        return ()
    terms = []
    for role in (roles.start, roles.target):
        if role is None:
            continue
        if not isinstance(role, TypeRole) or role.kind not in ("type", "owner", "field"):
            return ()
        terms.append((role.mention, "objectType" if role.kind == "type" else "property"))
    if roles.departure is not None:
        terms.append((roles.departure, "linkType"))
    return tuple(terms)


def _endpoint(session: DefinitionSession, ref: CatalogRef) -> _Endpoint:
    """属性和关系只能提供所属类型依据，不能冒充类型自身的词面命中。"""
    return _Endpoint(Candidate(ref, (), session.details[ref].request_id, None))


def _types(
    session: DefinitionSession, role: TypeRole, hits: tuple[Candidate, ...], objects: dict[str, CatalogRef],
) -> list[_Endpoint] | str:
    """核准属性归属须同时满足完整标识、声明和该属性的直接依赖。"""
    groups = {}
    for hit in hits:
        support = Support(role.mention, hit)
        if role.kind == "type":
            groups[hit.ref] = _Endpoint(hit, (support,))
            continue
        detail = session.details[hit.ref]
        prefix, _, local = hit.ref.ref.partition(".")
        owner = objects.get(prefix)
        if (
            not local or local.strip() != local or "." in local or detail.definition.get("objectType") != prefix
            or not owner or owner not in detail.requires
        ):
            return "incomplete"
        key = hit.ref if role.kind == "field" else owner
        endpoint = groups.get(key) or _endpoint(session, owner)
        groups[key] = replace(
            endpoint, sources=(*endpoint.sources, support),
            attribute=DefinitionRef(*hit.ref) if role.kind == "field" else None,
        )
    return list(groups.values())


def _pairs(session, roles, hits, objects, starts, targets):
    """已知两端就按类型对找竞争项。缺少一端时，只从原话确指的可查端补出类型对。"""
    if not roles.departure or starts and targets:
        return tuple(product(starts, targets or [None]))
    pairs = {}
    for hit in hits:
        detail = session.details[hit.ref]
        row = detail.definition
        left, right = objects.get(row.get("from")), objects.get(row.get("to"))
        if not left or not right or not {left, right}.issubset(detail.requires):
            return "incomplete"
        for head, tail in ((left, right), (right, left)):
            ends = grounding.link_ends(row, head.ref, tail.ref, roles.departure)
            if ends is None:
                return "incomplete"
            if not ends:
                continue
            for a, b in product(starts or [_endpoint(session, head)], targets or [_endpoint(session, tail)]):
                if a.owner.ref is head and b.owner.ref is tail:
                    pairs[a, b] = None
    return pairs


def _end_name(row: dict, direction: str) -> str | None:
    """可查端和反向依据都按实际出发侧取显示名，供换访问时按值复核。"""
    return row["ends"]["from" if direction == "forward" else "to"].get("name")


def _option(session, rows, start, target, link, overlaps, opposite) -> SemanticOption | str:
    """把当前引用转成可按值重核的语义，保留同一所属类型的全部支持定义。"""
    refs = set(opposite)
    weak = set()
    for key, endpoint in (("start", start), ("target", target)):
        if endpoint:
            refs.add(endpoint.owner.ref)
            refs.update(s.hit.ref for s in endpoint.sources)
            if endpoint.weak:
                weak.add(key + "_field" if endpoint.attribute else key)
    if link:
        refs.add(link.link)
    # 依赖中带回的类型也必须与原目录和平台留底一致，不能只凭相同的标识签发。
    definitions = set()
    opposite_ends = set()
    for ref in refs:
        detail = session.details[ref]
        try:
            doc = verified(session.access, detail, ref.kind)
        except ReadFailure:
            return "stale"
        fields = ("name", "status", "objectType", "from", "to", "queryable", "ends")
        if detail.ref is not ref or any(doc.get(k) != rows[ref].get(k) for k in fields):
            return "conflict"
        if ref in opposite:
            # 正向未命中时，缺少方向或反向端名也是缺口。不能把残缺声明误作无边。
            ends = grounding.link_ends(doc, target.owner.ref.ref, start.owner.ref.ref, None)
            if not ends:
                return "incomplete"
            for direction, api in ends:
                opposite_ends.add((DefinitionRef(*ref), direction, api, _end_name(doc, direction)))
        aliases = frozenset()
        if overlaps is not None and ref.kind == "objectType":
            # 同版别名变更也会改变整词或重合依据。仅调换次序不改变解释。
            aliases = frozenset(doc.get("aliases", ()))
            if aliases != frozenset(rows[ref].get("aliases", ())):
                return "conflict"
        definitions.add((DefinitionRef(*ref), doc["name"], doc["status"], aliases))
    end_name = _end_name(session.details[link.link].definition, link.direction) if link else None
    value = SemanticValue(
        DefinitionRef(*start.owner.ref), DefinitionRef(*target.owner.ref) if target else None,
        DefinitionRef(*link.link) if link else None, link.direction if link else None,
        link.api_name if link else None, end_name, start.attribute, target.attribute if target else None,
        frozenset(weak), frozenset(definitions), overlaps[target.owner.ref] if overlaps else frozenset(),
        frozenset(opposite_ends),
    )
    return SemanticOption(value, start, target, link)


async def _evaluate(
    session: DefinitionSession, grant: SemanticGrant, permission: Callable[[], str | None],
    *, event: bool, focus: RuleFocus | None = None,
) -> SemanticBinding:
    """用本轮允许的原词和角色独立找齐解释。补答重核也走此处，只复用当前访问的详情。"""
    task, roles, trial = grant.task, grant.roles, session.allow_trial
    directory = session.directory

    def check() -> str | None:
        if stop := session.check() or permission():
            return stop
        if grant.task is not task or task is not session.view or grant.roles is not roles:
            return "stale"
        if session.directory is not directory or session.allow_trial is not trial:
            return "stale"
        if grant.allowed is not True:
            return "not_authorized"
        return None

    if stop := check():
        return SemanticBinding(stop)
    if not isinstance(task, InitialTask) or session._semantic or session.access.data_snapshot is not None:
        return SemanticBinding("stale")
    if not directory or directory.stop:
        return SemanticBinding("incomplete")
    rows = dict(zip(directory.refs, directory.items, strict=True))
    objects = {
        ref.ref: ref for ref, row in rows.items() if ref.kind == "objectType" and grounding.usable(row["status"], trial)
    }
    hits = {}
    # 旧版预标角色不能自行启用一步关联。空字典表示新版已有整词依据，无需补充。
    overlaps = {} if event else None
    terms = _required(roles)
    if not terms:
        return SemanticBinding("invalid_role")
    for mention, kind in terms:
        if event and mention.expansions:
            return SemanticBinding("invalid_mention")
        if focus:
            # 工作台已在完整目录核过两端。泛称只保留真实位置，不伪造用户说过正式名称的依据。
            ref = focus.start if mention is roles.start.mention else focus.target
            if stop := await session.verify((ref,)) or check():
                return SemanticBinding(stop)
            if focus.proposed:
                continue
            matches = grounding.match_terms(mention, rows[ref])
            hits[mention, kind] = (Candidate(ref, matches, session.details[ref].request_id, None),)
            continue
        result = await session._retrieve(mention, kinds=(kind,))
        if stop := check():
            return SemanticBinding(stop)
        if event and mention is roles.target.mention and result.reason == "no_match":
            overlaps = focus_overlaps(mention, ((ref, rows[ref]) for ref in objects.values()))
            if isinstance(overlaps, str):
                return SemanticBinding(overlaps)
            if len(overlaps) > session.max_candidates:
                return SemanticBinding("limit")
            if overlaps:
                if stop := await session.verify(tuple(overlaps)) or check():
                    return SemanticBinding(stop)
                # 子段即使全等也没有原词命中。沿原弱项规则等待明确选择，不能把片段写回原话。
                hits[mention, kind] = tuple(
                    Candidate(ref, (), session.details[ref].request_id, None) for ref in overlaps
                )
                continue
        if not result.candidates:
            return SemanticBinding(result.reason)
        hits[mention, kind] = result.candidates

    endpoints = []
    for role in (roles.start, roles.target):
        if not role:
            endpoints.append([])
            continue
        if focus and focus.proposed:
            # 与从规则声明取得终点相同，候选只确认待核实的定义。工作台还需独立核实并等用户选择。
            endpoints.append([_endpoint(session, focus.start if role is roles.start else focus.target)])
            continue
        kind = "objectType" if role.kind == "type" else "property"
        group = _types(session, role, hits[role.mention, kind], objects)
        if isinstance(group, str):
            return SemanticBinding(group)
        endpoints.append(group)
    if focus and not roles.target:
        # 仅取平台声明的主体。空支持集表示没有用户原词，不能拿规则名冒充类型词。
        if stop := await session.verify((focus.target,)) or check():
            return SemanticBinding(stop)
        endpoints[1] = [_endpoint(session, focus.target)]
    if focus and focus.rule not in session.details[focus.target].related:
        return SemanticBinding("incomplete")
    pairs = _pairs(session, roles, hits.get((roles.departure, "linkType")), objects, *endpoints)
    if isinstance(pairs, str):
        return SemanticBinding(pairs)
    # 不同字段可能落在同一对类型上。只合并关系读取，保留字段和原词各自的解释。
    groups = await session._prepare_links((a.owner.ref, b.owner.ref) for a, b in pairs if b)
    if stop := check():
        return SemanticBinding(stop)
    if isinstance(groups, str):
        return SemanticBinding(groups)

    options = []
    missing_pair = False
    for start, target in pairs:
        links = (None,)
        opposite = ()
        if target:
            pair = start.owner.ref, target.owner.ref
            result = session._link(pair, groups[pair], roles.departure)
            if result.candidates:
                links = result.candidates
            elif event and result.reason == "no_match":
                # 只在三处原文均已核准时保留类型对，仍按一个候选计入总限额。
                opposite = tuple(ref for ref, _ in groups[pair].items)
            elif not event and result.reason in ("inactive", "no_match"):
                missing_pair = True
                continue
            else:
                return SemanticBinding(result.reason)
        for link in links:
            if link and (stop := session.check_outgoing(link)):
                return SemanticBinding(stop)
            option = _option(session, rows, start, target, link, overlaps, opposite)
            if isinstance(option, str):
                return SemanticBinding(option)
            options.append(option)
            if len(options) > session.max_candidates:
                return SemanticBinding("limit")
    if not options or all(o.missing_link for o in options):
        return SemanticBinding("no_match")
    if missing_pair and not roles.departure:
        # 未指明出发端时，缺边不能排除同名类型。即使先选好起点，也不能据此代选终点。
        return SemanticBinding("incomplete")

    reason = "clarify" if len(options) > 1 or options[0].value.weak else "ready"
    if session._semantic or session.access.data_snapshot is not None or check():
        return SemanticBinding("stale")
    session._semantic = SemanticBinding(reason, roles, tuple(options), directory.request_ids, check)
    return session._semantic


def _issue(
    session: DefinitionSession, result: SemanticBinding, option: SemanticOption, source: str | None = None,
) -> SemanticBinding:
    """只签发刚刚核实的整组原件，选项的值或同名定义不能替代本次核对。"""
    if not session.owns_binding(result) or session.access.data_snapshot is not None or result.reason == "bound":
        return SemanticBinding("stale")
    if not any(o is option for o in result.options) or result.reason != "ready" and not (source and source.strip()):
        return SemanticBinding("invalid_choice")
    if option.missing_link:
        return SemanticBinding("no_match")
    roles = result.roles
    word = roles.start.mention if roles.start else roles.departure
    start = LocatedDefinitions("bound", word, (option.start.owner,), source)
    target = link = None
    if option.target:
        word = roles.target.mention if roles.target else roles.departure
        target = LocatedDefinitions("bound", word, (option.target.owner,), source)
        link = LocatedLinks("bound", (option.link,), roles.departure, source)
    session._semantic = replace(result, reason="bound", options=(option,), start=start, target=target, link=link)
    return session._semantic


async def bind_semantics(
    session: DefinitionSession, batch: MentionResult | EventBatch, grant: SemanticGrant,
) -> SemanticBinding:
    """只接收当前会话的提议原件，按核准位置和允许检索的种类定位，不追加模型调用。"""
    proposal = session._proposal
    if not proposal or proposal[0] is not batch:
        return SemanticBinding("stale")
    _, kinds, check = proposal
    if isinstance(batch, EventBatch) and grant.roles is not batch.roles:
        return SemanticBinding("invalid_role")
    focus = batch.focus if isinstance(batch, EventBatch) else None
    if focus and not {"function", "linkType"}.issubset(kinds):
        return SemanticBinding("not_authorized")
    terms = _required(grant.roles)
    if not terms:
        return SemanticBinding("invalid_role")
    for mention, kind in terms:
        if kind not in kinds:
            return SemanticBinding("not_authorized")
        if isinstance(batch, MentionResult) and (
            not isinstance(mention, Mention) or not any(mention == item.mention for item in batch.items)
        ):
            return SemanticBinding("invalid_mention")

    def permission() -> str | None:
        """等待及实际使用时，批次和许可都必须仍是原件。"""
        return check() if session._proposal is proposal else "stale"

    result = await _evaluate(session, grant, permission, event=isinstance(batch, EventBatch), focus=focus)
    return _issue(session, result, result.options[0]) if result.reason == "ready" else result
