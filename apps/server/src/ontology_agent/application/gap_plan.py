"""按同一份提议核准主口径、上级集合和跟进关系。补查不能改变主项的范围。"""

import re
from dataclasses import dataclass, replace
from functools import cache

from ontology_agent.adapters.models.protocol import CONCISE_VERSIONS, DISCOVERY_VERSIONS
from ontology_agent.adapters.platform import DefinitionDetail, LinkStep, MeasureItem, ObjectType
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import _measure
from .batch_plan import BatchPlan, _Catalog, gap_method, prepare_batch
from .batch_terms import _parts, excludes_missing, status_pair
from .event_delivery import DeliveryAccess
from .fact_requests import explicit_requests
from .first_lookup import FirstLookup
from .followup_purpose import inferred_purpose
from .gap_context import ContextStep, discover_context
from .goal_intake import _primary, _uncovered, _value_columns
from .measure_binding import current_measure, step
from .measure_goals import MeasureWords
from .measure_plan import _NOW
from .name_proposal import NameBasis
from .object_plan import ValuePolicy, moment
from .path_names import directions
from .path_plan import PathAccess, PathPolicy, _end, _permissions
from .proposed_scope import _labels
from .published_event import EventIntent
from .resource_context import Resource, resource_for
from .successor_goals import _party_name, directed_steps, related_request
from .verified_context import reference_name
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class ContextRead:
    """已确认的关系原件和选列。派发前仍需从上一层实绩中取得非空起点键。"""

    role: ContextStep
    start: ObjectType
    link: LinkStep
    columns: tuple[DefinitionDetail, ...]

    def request(self, keys):
        return self.start, self.columns, keys, self.link


@dataclass(frozen=True, repr=False)
class GapPlan:
    """上级基准只用另一份签发口径中的两列，不执行它的查询，也不拿另一份实收量作比较。"""

    batch: BatchPlan
    parent: tuple[DefinitionDetail, ...]
    comparison: MeasureItem | None
    extra: LinkStep | None
    columns: tuple[DefinitionDetail, ...]
    gaps: tuple[str, ...]
    context: tuple[ContextRead, ...]
    continuation: str = ""
    materials: tuple[ContextRead, ...] = ()
    resource: Resource | None = None
    reuse_name: int | None = None

    @property
    def reads(self) -> tuple[ContextRead, ...]:
        """分笔进度与主体参照的起点不同。执行时沿同一图依次核实，展示时分别交付。"""
        return self.context + self.materials

    def current(self, session: FirstLookup) -> bool:
        return self.comparison is None or current_measure(session, self.comparison)


# 这里只核对提问动作和连接词。业务对象、角色和可作比较的量均另查本次发布。
_JOIN = re.compile(
    r"(?:\s|请问|请|帮我|查(?:询|下)?|看看?|一下|各|分别|哪些|哪几笔|有|是否|是|的|呢|吗|多少|"
    r"和|与|及|且|并|再|以及|对应|关联|核对|核实|[，,、？?。！!；;])*+"
)
_ACTION = re.compile(
    r"(?:接下来|下一步|应该|需要|可以|该|要|再|先|如何|怎样|怎么|建议|从|查|核实|核对|检查|"
    r"跟进|追查|看|哪里|哪儿|哪一?步|哪一?环节|什么|哪些|记录|吗|呢|[？?\s])+"
)
# 只理解询问跟进方向的原词，不把催办指令当成查询。可核查的对象仍由发布口径决定。
_FOLLOW = re.compile(rf"(?:{_NOW})?(?:应该?|需要|可以|该|要)(?:跟进|催促?|核对|检查|查)哪[一个]?(?:步|环节)[吗呢]?\??")


def main_goals(words: MeasureWords, basis: NameBasis):
    """有单独跟进所求才拆出主项；不改写或重发原提议。共享资源对照仍交原入口核实。"""
    if basis.version not in DISCOVERY_VERSIONS or basis.combine != "separate":
        return None
    queries = {g.measure for g in basis.goals if g.measure}
    if len(queries) != 1 or any(g.operation not in ("measure", "read", "collect", "unknown") for g in basis.goals):
        return None
    item = words.measure(next(iter(queries)))
    if not item or "baseline" not in item.definition["measure"]:
        return None
    parts = _parts(item)
    core = tuple(g for g in basis.goals if g.operation == "measure" or g.operation == "read" and g.target in parts)
    if len(core) == len(basis.goals) or not any(parts.get(g.target) in ("difference", "quantity") for g in core):
        return None
    return item, core


def baseline(words: MeasureWords, parent: str, permission: PathAccess) -> MeasureItem | None:
    """须先排除整个目录中的竞争，然后检查唯一声明的量和同行单位是否都允许向本次用户展示。"""
    candidates = [
        item for item in words.measures.items
        if item.definition["measure"]["subject"] == parent and "baseline" in item.definition["measure"]
    ]
    if len(candidates) != 1 or not excludes_missing(words, candidates[0]):
        return None
    item, = candidates
    spec = item.definition["measure"]["baseline"]
    if {spec["quantity"], spec["unit"]} <= {f.ref for f in permission.display}:
        return words.measure(DefinitionRef(*item.ref))
    return None


def _fields(owner, permission, catalog):
    """背景列只能来自当前展示许可。数量及同行单位由基准声明单独核准，不从相似列名推断。"""
    if type(permission) is not PathAccess:
        return ()
    units = {c.get("unitProperty") for c in catalog.columns.values()}
    return tuple(
        r for r in permission.display if r in catalog.columns and r.ref not in units
        and catalog.rows[r]["objectType"] == owner.ref and catalog.rows[r].get("name")
        and catalog.rows[r]["baseType"] in ("string", "boolean", "timestamp", "date")
        and catalog.rows[r].get("role") not in ("unit", "quantity", "amount")
        and (r.ref != catalog.rows[owner]["primaryKey"]["property"] or catalog.rows[r].get("role") == "code")
    )


def _requests(catalog, basis, main, spec, policy, access, scope, context):
    """核实补查方向和原词。无上级声明时只能沿用户点名的主体一跳，不从可达关系猜测业务责任。"""
    rows, types = catalog.rows, catalog.types
    base = {p for g in main for p in (*g.support, *g.claims, g.focus)}
    parent = spec.get("parent")
    origin = types[spec["subject"]]
    source = types[parent["objectType"]] if parent else origin
    path = parent and parent["subjectLink"]
    edges = [e for e in directed_steps(rows) if e.start == source and e.end != origin]
    requested, used, gaps = [], set(), []
    parents = False
    general = True
    explicit = explicit_requests(basis)
    kinds = set()
    proposed = {}
    for goal in basis.goals:
        if goal in main:
            continue
        word = goal.focus.mention.text
        text = normalized(word)
        used.add(goal.focus)
        purpose = goal.intent or (inferred_purpose(basis, goal, main) if len(main) == 1 else None)
        if purpose and not goal.intent:
            proposed[word] = purpose
        if goal.claims or goal.focus in base:
            raise QuantityGap("unsupported")
        for phrase in goal.support:
            if phrase in base or purpose and any(
                phrase.mention == p.mention and phrase.candidates <= p.candidates for p in base
            ):
                continue
            # 不能把另一截止或分类条件仅当成补查说明而丢掉。
            if (phrase.role != "subject" or phrase.candidates != {source}
                    or normalized(phrase.mention.text) not in _labels(rows[source])):
                raise QuantityGap("unsupported")
            used.add(phrase)
        if goal.target is None:
            if (goal.gap == "none"
                    or re.search(r"不含|排除|除了|以外|只[要查看]|仅限|截至|早于|晚于|之前|之后", text)):
                raise QuantityGap("unsupported")
            if goal.paths or explicit and not purpose:
                # 未决的路径不是已选关系。保留该问题，不能按模型列出的边直接发出读取。
                gaps.append(word)
                continue
            if purpose:
                # 附项只引用一个已核数量。所求本身不补列权，也不能让另一组限定消失。
                if goal.intent and (not any(g.target == goal.depends_on for g in main)
                                    or goal.gap != "missing" or goal.focus.candidates):
                    raise QuantityGap("invalid_proposal")
                if purpose == "detail":
                    # 没有已选依赖时，先证明有获准的进度节点。仅有上级关系不能把未知项变成分笔读取。
                    if parent and (goal.intent or context() or any(
                        rows[r].get("role") == "status" for r in _fields(source, policy(access, source), catalog)
                    )):
                        kinds.add("event")
                        parents = True
                    else:
                        gaps.append(word)
                    continue
                if purpose != "related":
                    raise QuantityGap("unsupported")
                matches = [e for e in edges if goal.intent and related_request(word, e, rows, policy(access, e.end))]
                if not matches:
                    matches = [e for e in edges if _party_name(e.end, policy(access, e.end), rows)
                               and (goal.intent or dict(directions(rows[e.relation])).get(e.direction))]
                if not matches and parent and (goal.intent or any(c.kind == "organization" for c in context())):
                    kinds.add("organization")
                    parents = True
                    continue
            else:
                check = _ACTION.fullmatch(text) and re.search("核对|核实|检查|跟进|追查|查|看", text)
                follow = (_FOLLOW.fullmatch(text) and goal.gap == "missing" and goal.support
                          and any(set(goal.support) == set(g.support) for g in main))
                if parent and not goal.focus.candidates and (check or follow):
                    parents = True
                    general &= goal.gap == "missing" and bool(follow or re.search("跟进|追查|哪|怎么|怎样|如何", text))
                    continue
                matches = [e for e in edges if parent and not goal.focus.candidates
                           and related_request(word, e, rows, policy(access, e.end))]
        else:
            general = False
            target = goal.target
            if target not in rows or target not in goal.focus.candidates:
                raise QuantityGap("invalid_proposal")
            if not goal.paths or goal.focus.candidates != {target} or goal.gap != "none":
                gaps.append(word)
                continue
            if goal.operation == "read":
                terminal = types[rows[target]["objectType"]]
            elif goal.operation == "collect":
                terminal = target
            else:
                raise QuantityGap("unsupported")
            hops = []
            for route in goal.paths:
                steps = route.steps
                if parent and steps[0].relation.ref == path and steps[0].start == origin and steps[0].end == source:
                    steps = steps[1:]
                if steps:
                    if len(steps) != 1 or steps[0] not in edges or steps[0].end != terminal:
                        raise QuantityGap("invalid_link")
                    hops.append(steps[0])
                elif terminal != source:
                    raise QuantityGap("invalid_link")
            # 列必须有明确原词依据。关系和对象的称呼只按本次真实端名对照。
            labels = _labels(rows[target])
            if goal.operation == "collect":
                labels = labels | {normalized(_end(rows[e.relation], e.direction)) for e in hops}
                if terminal == source and parent:
                    labels.add(normalized(_end(rows[goal.paths[0].steps[0].relation], "forward")))
            if text not in labels:
                gaps.append(word)
                continue
            if terminal == source and parent:
                if goal.operation == "read" and target not in _fields(source, policy(access, source), catalog):
                    gaps.append(word)
                    continue
                parents = True
                continue
            matches = list(dict.fromkeys(hops))
            if len(matches) == 1:
                peers = [e for e in edges if e.end == terminal]
                if len(peers) > 1 and [e for e in peers if normalized(_end(rows[e.relation], e.direction)) == text] != matches:
                    matches = []
        if len(matches) != 1:
            gaps.append(word)
            continue
        edge, = matches
        right = policy(access, edge.end)
        if (
            type(right) is not PathAccess or not _fields(edge.end, right, catalog)
            or scope and not scope.ordinary(edge.end.ref)
            or goal.operation == "read" and goal.target not in _fields(edge.end, right, catalog)
        ):
            gaps.append(word)
            continue
        requested.append((edge, word))
    if {p.mention for p in base | used} != {p.mention for p in basis.phrases}:
        raise QuantityGap("unsupported")
    choices = {e for e, _ in requested}
    if len(choices) > 1:
        gaps.extend(raw for _, raw in requested)
    hop = next(iter(choices)) if len(choices) == 1 else None
    parents |= bool(parent and hop)
    # 只为独立、未点名方向的跟进提议关联。用户明示的角色和未解的路径都不能由自动补查替代。
    if not explicit and parents and general and not requested and not gaps:
        kinds.update(("event", "organization"))
    return base, used, parents, hop, gaps, kinds, proposed


def _bind_context(session, choices, docs, parent, subject, resource):
    """实际端名、关系方向和选列都用本次详情核验。某一外层端冲突时保留其余独立分支。"""
    owners = {DefinitionRef(*obj.detail.ref): obj for obj in (subject, parent)}
    reads = []
    for role in choices:
        hop = role.hop
        if hop.start not in owners:
            continue
        try:
            start = owners[hop.start]
            target = ObjectType(docs[hop.end], docs[role.key])
            link = step(session, start, target, docs[hop.relation], hop.direction)
            columns = tuple(docs[r] for r in role.columns)
            if role.kind == "resource" and not _value_columns(
                target, docs[resource.amount], docs.get(resource.unit),
            ):
                continue
            _projection(session.access, target, columns)
        except (QuantityGap, ReadFailure):
            continue
        owners[hop.end] = target
        reads.append(ContextRead(role, start, link, columns))
    return tuple(reads)


def comparison_columns(item: MeasureItem, parent: tuple[DefinitionDetail, ...]) -> tuple[DefinitionDetail, ...]:
    """按口径引用查两列，不能按显示顺序或同名列选基准。"""
    refs = {c.ref.ref: c for c in parent}
    spec = item.definition["measure"]["baseline"]
    return refs[spec["quantity"]], refs[spec["unit"]]


async def prepare_gaps(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent,
    scope: ScopeGrant | None, access: DeliveryAccess, policy: PathPolicy, primary: tuple,
    *, coverage=None, verify_with=None, values: ValuePolicy | None = None,
) -> GapPlan | str:
    """共同核准原问和目录。只有已批准的上级或关联才加入一次确认，不给未决问题造查询。"""
    try:
        catalog = _Catalog(session, words)
        item, main = primary
        spec = item.definition["measure"]
        rows, types = catalog.rows, catalog.types
        # 按端名选择与授权使用同一份许可，等待后再按当前策略核对。
        permit = cache(policy)

        @cache
        def available_context():
            """确认和计划共用同一份节点与权限，未问进度或关联方时不扩展。"""
            owner = types[spec["parent"]["objectType"]]
            excluded = {types[spec["subject"]], owner, types[item.definition["objectType"]]}
            return discover_context(catalog, owner, excluded, permit, access, scope)

        # 跟进仍挂在原来选中的主项。基准写在前面时也不能把从项当成另一条跟进依据。
        source = status_pair(main, item, basis.version)
        if source and any(g.intent in ("detail", "related") and g.depends_on != source.target for g in basis.goals):
            return "invalid_proposal"
        base, used, parents, hop, gaps, kinds, proposed = _requests(
            catalog, basis, main, spec, permit, access, scope, available_context,
        )
        selected = replace(basis, goals=main, phrases=tuple(sorted(base, key=lambda p: p.mention.start)))
        fields = {r.ref: r for r in catalog.columns}
        owners = [types[spec["subject"]]]
        choices = ()
        # 只为差额主项上的明细追问准备扩展。量对还须通过下方 prepare_batch 的状态核验和确认。
        extend = basis.version in CONCISE_VERSIONS and "event" in kinds and any(
            g.intent == "detail" and (source is not None or _parts(item).get(g.depends_on) == "difference")
            for g in basis.goals
        )
        if parents:
            owner = types[spec["parent"]["objectType"]]
            owners.append(owner)
            if kinds:
                wanted = kinds | ({"organization"} if extend and not hop else set())
                choices = tuple(c for c in available_context() if c.kind == "state" or c.kind in wanted)
                if (explicit_requests(basis) and "organization" in kinds
                        and not any(c.kind == "organization" for c in choices)):
                    gaps.extend(g.focus.mention.text for g in basis.goals if g.intent == "related")
                    if "event" not in kinds:
                        choices = ()
                owners.extend(role.hop.end for role in choices)
        if hop:
            owners.append(hop.end)
        resource = None
        if extend and (match := reference_name(
            owners[0], rows, permit, access, scope, exclude={*owners, types[item.definition["objectType"]]},
        )):
            edge, name = match
            key = _primary(rows[edge.end], fields)
            if key:
                choices += (ContextStep("name", edge, (name,), key, _end(rows[edge.relation], edge.direction), ()),)
                owners.append(edge.end)
                resource = resource_for(catalog, edge.end, scope, values, access)
                if resource:
                    choices += (resource.role,)
        grants = _permissions(permit, access, tuple(owners), rows)
        permissions = dict(grants)
        extra, labels, comparison = (), (), None
        if parents:
            labels = _fields(owner, permissions[owner], catalog)
            comparison = baseline(words, owner.ref, permissions[owner])
            if comparison:
                numbers = comparison.definition["measure"]["baseline"]
                labels += (fields[numbers["quantity"]], fields[numbers["unit"]])
        if hop:
            extra = (tuple(c for c, _ in permissions[hop.end].party_names) if "related" in proposed.values()
                     else _fields(hop.end, permissions[hop.end], catalog))
            pk = _primary(rows[hop.end], fields)
        show = tuple(dict.fromkeys((*labels, *((hop.end, hop.relation, *extra) if hop else ()))))
        selected_roles = []

        async def verify(required):
            # 一次核实同一份详情。分两次查重复的列会覆盖第一份签发原件。
            needed = set(required) | {catalog.refs[r] for r in show}
            if hop:
                needed.add(catalog.refs[pk])
            # 定义额度也优先留给主项和上级。放不下单值端时，不能只签发它的子节点。
            for role in choices:
                refs = {catalog.refs[r] for r in (role.hop.end, role.key, role.hop.relation, *role.columns)}
                if len(session.details.keys() | needed | refs) > session.max_definitions:
                    if role.kind == "state":
                        break
                    continue
                needed.update(refs)
                selected_roles.append(role)
            return await (verify_with or session.verify)(tuple(r for r in words.rows if r in needed))

        covered = []
        batch = await prepare_batch(session, words, selected, intent, scope, access, policy,
                                    coverage=covered, verify_with=verify, follow_up=True)
        if isinstance(batch, str):
            return batch
        question = session.view.question
        covered.extend(p.mention for p in used)
        if coverage is not None:
            coverage.extend(covered)
        elif _uncovered(question, 0, len(question), covered, _JOIN):
            return "unsupported"
        if _permissions(policy, access, tuple(owners), rows) != grants:
            return "not_authorized"
        rule = batch.binding.rule
        start = rule.subject
        parent, link, columns = (), None, ()
        docs = {DefinitionRef(*r): d for r, d in session.details.items()}
        checks = []
        if parents:
            start = rule.parent_owner_link.target
            if rule.parent_owner_link.link.definition["cardinality"] not in ("one-to-many", "one-to-one"):
                return "invalid_link"
            parent = tuple({d.ref: d for d in (*batch.binding.parent_select, *(docs[r] for r in labels))}.values())
            _projection(session.access, start, parent)
            if comparison:
                amount, unit = comparison_columns(comparison, parent)
                _measure(session, start, amount, unit, parent)
                checks.append(f"核对每笔{rows[owner]['name']}的{amount.definition['name']}和计入量")
            else:
                checks.append("核对关联的" + rows[owner]["name"])
        context = _bind_context(session, selected_roles, docs, start, rule.subject, resource)
        if proposed:
            # 签发时可能放不下所问的角色。只有中间节点可读时，不能用它代替关联方或触发无关查询。
            bound = {c.role.kind for c in context}
            statuses = [rows[r]["name"] for r in labels if rows[r].get("role") == "status"]
            for word, purpose in proposed.items():
                if word in gaps:
                    continue
                if purpose == "related" and not hop and "organization" not in bound:
                    gaps.append(word)
                elif purpose == "detail" and "state" not in bound:
                    if statuses:
                        checks.append("核实" + "、".join(statuses))
                    else:
                        gaps.append(word)
            if all(w in gaps for w in proposed) and not any(g.intent for g in basis.goals):
                return GapPlan(batch, (), None, None, (), tuple(gaps), ())
        for role in choices:
            if not any(c.role.hop.end == role.hop.end for c in context):
                permissions.pop(role.hop.end, None)
        progress = [read for read in context if read.role.kind not in ("name", "resource")]
        if progress:
            others = "、".join(f"“{read.role.label}”" for read in progress[1:])
            more = f"及其{others}" if others else ""
            checks.append(f"仍需跟进的再查“{progress[0].role.label}”的状态、时间{more}")
        reuse = None
        if not any(read.role.kind == "resource" for read in context):
            resource = None
        for read in context:
            role = read.role
            show += (role.hop.end, role.hop.relation, *role.columns)
            if role.kind == "name":
                reuse = next((i for i, limit in enumerate(batch.upstream)
                              if limit.link == read.link and read.columns[0] in limit.select), None)
                checks.append(f"核实“{role.label}”的{rows[role.columns[0]]['name']}")
            elif role.kind == "resource":
                stamp = moment(resource.at, session.directory_zone(session.view.zone))
                checks.append(f"多笔共用时再查{stamp}“{role.label}”的{rows[resource.amount]['name']}")
        if hop:
            target = ObjectType(docs[hop.end], docs[pk])
            link = step(session, start, target, docs[hop.relation], hop.direction)
            columns = tuple(docs[r] for r in extra)
            _projection(session.access, target, columns)
            checks.append(f"查{start.detail.definition['name']}的“{_end(rows[hop.relation], hop.direction)}”")
        prompt, continuation = batch.question, ""
        if checks:
            difference = spec["baseline"]["differenceName"]
            if "difference" not in batch.targets:
                # 查哪些记录要跟进依赖这个差额。用户先看到比较口径，确认后保留基准和算式。
                batch = replace(batch, targets=(*batch.targets, "difference"))
                if prompt:
                    prompt += f"同时核实“{difference}”。{gap_method(batch.binding, batch.label)}"
            if not prompt:
                subject = rule.subject.detail.definition["name"]
                selection = f"只查{batch.scope}的{subject}。" if batch.scope else ""
                prompt = f"是否按“{difference}”判断{subject}的缺口？\n{selection}{gap_method(batch.binding, batch.label)}"
            # 组合对照也会单独复用这句话，问句只由主项提供。
            continuation = "只对有缺口的记录，" + "，".join(checks) + "。"
            prompt += f"\n{continuation}"
        if comparison:
            # 口径已经在同次访问签发。仅把引用交给确认权限复核，不能再把它当成属性取一次详情。
            show += (DefinitionRef(*comparison.ref),)
        batch = replace(batch, question=prompt, permissions=tuple((dict(batch.permissions) | permissions).items()),
                        display=tuple(dict.fromkeys((*batch.display, *show))))
        return GapPlan(batch, parent, comparison, link, columns, tuple(gaps), tuple(progress), continuation,
                       context[len(progress):], resource, reuse)
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError):
        return "invalid_proposal"
