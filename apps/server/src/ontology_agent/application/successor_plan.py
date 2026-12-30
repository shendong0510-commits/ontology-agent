"""核准范围、关联规则与按已核键补读的方向。准备和确认阶段只读定义，不查询实例。"""

from dataclasses import dataclass, replace
from functools import cache

from ontology_agent.adapters.models.protocol import CONCISE_VERSIONS
from ontology_agent.adapters.platform import Condition, DefinitionDetail, LinkStep, ObjectType, RuleResult, get_rule
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.adapters.platform.related_rule import RelatedRule, TimeRole, bind_related_rule
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .goal_intake import _IDENTIFIER, _consistent, _primary, _value_columns
from .local_goals import PathStep, ProposedGoal
from .measure_binding import step
from .measure_goals import MeasureWords
from .measure_names import _text_column
from .measure_plan import _one
from .name_proposal import NameBasis
from .object_plan import _literal
from .path_names import directions
from .path_plan import PathAccess, PathPolicy, _end, _permissions
from .published_event import EventIntent
from .scoped_identifier import identifier_range
from .successor_goals import SuccessorGoals, _party_name, directed_steps, related_request, successor_goals
from .verified_context import reference_name
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class RuleInput:
    """从判断主体出发的时间来源。等值条件限制最大值的计算，不能先用它筛掉待判断主体。"""

    link: LinkStep
    column: DefinitionDetail
    condition: Condition | None


@dataclass(frozen=True, repr=False)
class ExtraRead:
    """单独获准的后续关联。起点必须来自本次已核实的键，端名只说明关系角色。"""

    start: ObjectType
    link: LinkStep
    label: str


@dataclass(frozen=True, repr=False)
class SuccessorPlan:
    """一次访问签发的读法。核对列可包含内部标识和条件，展示仍以各类型的明确许可为准。"""

    owner: ObjectType
    where: tuple[Condition, ...]
    identifier: DefinitionDetail
    separator: str | None
    reference: str
    collection: LinkStep
    rule: RuleResult
    related: RelatedRule
    time_roles: dict[str, TimeRole]
    inputs: dict[str, RuleInput]
    extra: tuple[ExtraRead, ...]
    columns: dict[str, tuple[DefinitionDetail, ...]]
    permissions: tuple[tuple[DefinitionRef, PathAccess], ...]
    display: tuple[DefinitionRef, ...]
    question: str | None
    label: str
    gaps: tuple[str, ...]
    context: ExtraRead | None = None

    @property
    def supplements(self) -> tuple[ExtraRead, ...]:
        """先核用户所问的关联方，余量才用于指认各笔。普通参照不能列为联系人。"""
        return (*self.extra, self.context) if self.context else self.extra


def _time_role(ref: DefinitionRef, right: PathAccess, rows: dict) -> TimeRole:
    """原生用途优先。受信声明只能补本类型、确切版本的时间列，不能改写已有用途。"""
    roles = getattr(right, "time_roles", ())
    if type(roles) is not tuple or any(type(pair) is not tuple or len(pair) != 2 for pair in roles):
        raise QuantityGap("invalid_time")
    uses = dict(roles)
    if len(uses) != len(roles):
        raise QuantityGap("invalid_time")
    for field, role in roles:
        if (
            type(field) is not DefinitionRef or field not in rows or field.kind != "property"
            or rows[field]["objectType"] != rows[ref]["objectType"] or rows[field]["baseType"] != "timestamp"
            or role not in ("forecast", "plannedTime", "deadline", "actualTime") or rows[field].get("role", role) != role
        ):
            raise QuantityGap("invalid_time")
    result = rows[ref].get("role", uses.get(ref))
    if result not in ("forecast", "plannedTime", "deadline", "actualTime"):
        raise QuantityGap("invalid_time")
    return result


def _extras(
    goals: SuccessorGoals, basis: NameBasis, edges: tuple[PathStep, ...], rows: dict,
    core: tuple[DefinitionRef, ...], access: DeliveryAccess, policy: PathPolicy, scope: ScopeGrant | None,
) -> tuple[tuple[PathStep, ...], list[str], set[ProposedGoal]]:
    """仅从已核端提议获准的一跳。另交回能核实角色或状态的跟进，未解缺项不能触发补名。"""
    gaps, selected = list(goals.gaps), []
    suggested = set()
    # 指向规则的跟进可从已核实的参与对象继续。若明确引用某一集合，只能从该集合继续。
    participants = goals.participants

    def applies(goal: ProposedGoal, source: DefinitionRef) -> bool:
        if goal in goals.purposes:
            return source in participants
        return not goal.intent or (
            source in participants and goal.depends_on in (goals.judgment.target, source)
        )

    # 进度沿用已经核实的状态列。不能把查询状态的请求转成尝试所有可达的关联方。
    pending = []
    for goal in (*goals.pending, *goals.purposes):
        if goals.purposes.get(goal, goal.intent) != "detail":
            pending.append(goal)
        elif any(
            rows.get(field, {}).get("role") == "status"
            for ref in participants if applies(goal, ref)
            for field in getattr(policy(access, ref), "display", ())
        ):
            suggested.add(goal)
        else:
            gaps.append(goal.focus.mention.text)
    choices = goals.extra
    if pending:
        choices += tuple(sorted(
            (e for e in edges if e.start in core and e.end not in core and e not in choices
             and any(applies(g, e.start) for g in pending)),
            key=lambda h: (core.index(h.start), h.relation.ref),
        ))
    for hop in choices:
        right = policy(access, hop.end)
        # 原话只问关联方时，须有授权的名称用途。角色同名且两端都相同则无法区分，不能代选。
        role = dict(directions(rows[hop.relation])).get(hop.direction)
        matches = {g for g in pending if applies(g, hop.start) and (
            _party_name(hop.end, right, rows) if g in goals.purposes
            else related_request(g.focus.mention.text, hop, rows, right)
        )}
        if matches and matches <= goals.purposes.keys() and any(
            peer != hop and peer.start == hop.start and peer.end == hop.end
            and dict(directions(rows[peer.relation])).get(peer.direction) == role for peer in edges
        ):
            continue
        if hop not in goals.extra and not matches:
            continue
        asks = [g for g in basis.goals if any(hop in path.steps for path in g.paths)]
        # 只求某列时，不准以能展示同一对象的另一列为由查这条边。
        if asks and all(g.operation == "read" for g in asks) and (
            type(right) is not PathAccess or not any(g.target in right.display for g in asks)
        ):
            continue
        if (
            type(right) is PathAccess and right.display and (not scope or scope.ordinary(hop.end.ref))
            and role
        ):
            selected.append(hop)
            suggested.update(matches)
        elif hop in goals.extra:
            gaps.append(rows[hop.end]["name"])
    gaps.extend(g.focus.mention.text for g in pending if g not in suggested)
    return tuple(selected), gaps, suggested


def _name_source(
    goals: SuccessorGoals, basis: NameBasis, rows: dict, access: DeliveryAccess, policy: PathPolicy,
    scope: ScopeGrant | None, exclude: set[DefinitionRef], suggested: set[ProposedGoal],
) -> tuple[PathStep, DefinitionRef] | None:
    """跟进确有可查内容时才补名。明确所求的集合限定来源，不能借另一端的名称代替。"""
    if basis.version not in CONCISE_VERSIONS or not suggested:
        return None
    subject = goals.collection.end
    starts = goals.participants - {goals.collection.start}
    collections = [g for g in basis.goals if g.operation == "collect"]
    if collections:
        if len(collections) != 1 or collections[0].gap != "none":
            return None
        starts &= {collections[0].target}
    # 判据和集合可以共用一处引文。两种表达都已核过归属，若不一致则没有可补名的起点。
    if goals.shared:
        starts &= {goals.shared[1].end}
    elif not collections and any(
        rows.get(f, {}).get("role") == "name" for f in getattr(policy(access, subject), "display", ())
    ):
        return None
    # 原话核定的次问依附同一主旨。显式跟进若只指某端，仍须按该端收窄。
    sources = [
        match for start in starts
        if any(g in goals.purposes or g.depends_on in (goals.judgment.target, start) for g in suggested)
        if (match := reference_name(start, rows, policy, access, scope, exclude=exclude))
    ]
    return sources[0] if len(sources) == 1 else None


def _columns(
    session: FirstLookup, objects: dict, docs: dict, permissions: tuple, identifier: DefinitionRef,
    inputs: dict[str, RuleInput], gaps: list[str],
) -> dict[str, tuple[DefinitionDetail, ...]]:
    """保留核对实际归属的时间值和原条件，不因同页有数量而顺带请求未获准的单位列。"""
    columns = {}
    for ref, right in permissions:
        obj = objects[ref]
        selected = [identifier] if ref == permissions[0][0] else []
        for item in inputs.values():
            if item.link.target is obj:
                selected.append(DefinitionRef(*item.column.ref))
                if item.condition:
                    selected.append(DefinitionRef(*item.condition.property.ref))
        granted = {r.ref: docs[r] for r in right.display}
        for field in right.display:
            col = docs[field]
            if not _value_columns(obj, col, granted.get(col.definition.get("unitProperty"))):
                gaps.append(col.definition["name"])
                continue
            selected.append(field)
        values = tuple(docs[f] for f in dict.fromkeys(selected)) or (obj.primary_key,)
        _projection(session.access, obj, values)
        columns[obj.name] = values
    return columns


def _missing_values(
    basis: NameBasis, rows: dict, goals: SuccessorGoals, rights: dict, columns: dict,
) -> list[str]:
    """逐个检查明示的列。只有能发布实际对应原记录的目标可答，聚合值不能冒充单条来源。"""
    missing = []
    for goal in basis.goals:
        if goal.operation != "read" or goal.target is None:
            continue
        target = goal.target
        name = rows[target]["objectType"]
        owner = next((r for r in rights if r.ref == name), None)
        if (
            not owner or owner == goals.collection.start
            or any(h.end == owner and not h.single_valued for h in goals.inputs.values())
            or target not in rights[owner].display
            or all(DefinitionRef(*column.ref) != target for column in columns[name])
        ):
            missing.append(goal.focus.mention.text)
    return missing


def _qualified_role(branch: ExtraRead) -> str:
    """标明关系从哪一端出发，正式角色已含起点名称时只写一遍。"""
    source = branch.start.detail.definition["name"]
    return branch.label if branch.label.startswith(source) else f"{source}的{branch.label}"


def _related_labels(extra: tuple[ExtraRead, ...], rows: dict, rights: dict[DefinitionRef, PathAccess]) -> str:
    """角色已指明来源且只查名称时不再读列名。同名关系和多列仍须说明要查哪个对象、哪些字段。"""
    parts = []
    for branch in extra:
        target = DefinitionRef(*branch.link.target.detail.ref)
        role = _qualified_role(branch)
        fields = [rows[f] for f in rights[target].display]
        ambiguous = any(e != branch and e.start == branch.start and e.label == branch.label for e in extra)
        if ambiguous or len(fields) != 1 or fields[0].get("role") != "name":
            qualifier = rows[target]["name"] + "的" if ambiguous else ""
            role += f"（{qualifier}{'、'.join(f['name'] for f in fields)}）"
        parts.append(role)
    return "、".join(parts)


def _question(
    goals: SuccessorGoals, rows: dict, day: str, field: DefinitionRef, separator: str | None,
    edges: tuple[PathStep, ...], extra: tuple[ExtraRead, ...], proposed: bool, rights: dict[DefinitionRef, PathAccess],
    context: ExtraRead | None = None, statuses: tuple[str, ...] = (),
) -> str | None:
    """只确认仍需约定的范围、所求或关联角色。既不暗示已查到记录，也不把关联称为责任。"""
    if not (goals.confirm or proposed or separator is None or context or statuses):
        return None
    root, subject = goals.collection.start, goals.collection.end
    name, member = rows[root]["name"], rows[subject]["name"]
    by = "短号" if separator else rows[field]["name"]
    label = goals.judgment.target.label
    focus = goals.judgment.focus.mention.text.rstrip("？?")
    role = _end(rows[goals.collection.relation], goals.collection.direction)
    # 同一对类型间有多条关系时，目标名即使包含端名，也不能替用户区分实际选择的关系。
    competing = sum(e.start == root and e.end == subject for e in edges) > 1
    if member in role:
        target = f"“{role}”" if competing else role
    elif role in member and not competing:
        target = member
    else:
        target = f"“{role}”（{member}）"
    if goals.shared:
        # 共用焦点问的是哪些对象，不能把它当作规则名称。说清按哪一项判断、查哪个关联端。
        predicate, selected = goals.shared
        ask = f"“{predicate.mention.text}”按“{label}”判断，列出符合条件的{member}"
        if selected != goals.collection:
            ask += f"及其{_end(rows[selected.relation], selected.direction)}"
    else:
        ask = f"“{focus}”按“{label}”判断" if focus != label else f"逐笔核实“{label}”"
    if statuses:
        ask += f"，一并核实{'、'.join(statuses)}"
    if extra or context:
        parts = [_related_labels(extra, rows, rights)] if extra else []
        if context:
            parts.append(f"{_qualified_role(context)}名称")
        ask += f"，有符合项时再查{'、'.join(parts)}"
    # 范围定位已限定同一分区。日期和标识读法仍需确认，默认分区和完整规则留在依据里。
    return f"{ask}，可以吗？范围是 {day} {name}（{by} {goals.reference.mention.text}）的{target}。"


async def prepare_successors(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, scope: ScopeGrant | None,
    access: DeliveryAccess, policy: PathPolicy,
) -> SuccessorPlan | str:
    """首问和补答各用本次签发的原件。合批取齐必要定义，等待后重核授权，再核对同版规则正文。"""
    if stop := words.check():
        return stop
    if not policy or not {"function", "objectType", "property", "linkType"} <= set(words.kinds):
        return "not_authorized"
    if not {"query_objects", "call_function", "get_rule"} <= dict(session.access.catalog).keys():
        return "verdict_unavailable"
    task = session.view
    zone = session.directory_zone(task.zone)
    if (
        not zone or type(intent) is not EventIntent or intent.error()
        or event_instant(intent.as_of) != words.intake.observed_at or task.question != words.intake.question
        or (task.task_id, task.authorization) != (access.owner.run_id, access.authorization)
        or (session.access._application, session.access._ontology) != (access.owner.application, access.owner.ontology)
        or scope is not None and (
            type(scope) is not ScopeGrant or not scope.same_terms(intent) or scope.context.get("asOf") != intent.as_of
        )
    ):
        return "missing_scope"
    day = intent.business_date(zone.key)
    if not day:
        return "invalid_day"
    try:
        refs = {DefinitionRef(*r): r for r, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
        rows = {r: words.rows[source] for r, source in refs.items()}
        props = {r.ref: r for r in rows if r.kind == "property"}
        edges = directed_steps(rows)
        goals = successor_goals(
            basis, task.question, rows, edges, today=day == words.intake.observed_at.astimezone(zone).date().isoformat(),
        )
        root, subject = goals.collection.start, goals.collection.end
        core = tuple(dict.fromkeys((root, subject, *(hop.end for hop in goals.inputs.values()))))
        if scope is not None and not scope.ordinary(*(ref.ref for ref in core)):
            return "snapshot_required"
        word = goals.reference.mention
        origin = identifier_range(session, words.rows, refs[root], word, intent.terms())
        if isinstance(origin, str):
            return origin
        identifier, separator = DefinitionRef(*origin.identifier), origin.separator
        if not _IDENTIFIER.fullmatch(word.text):
            if not _literal(word.text, linked=True, name=True):
                return "invalid_mention"
            identifier = _one([
                r for r in props.values() if rows[r]["objectType"] == root.ref and _text_column(rows[r], upstream=True)
            ])
            separator = None
        if not goals.reference.candidates <= {root, identifier}:
            return "invalid_proposal"
        # 选择关联和签发投影共用同一次核权。等待详情或规则后仍直接调用策略，不能沿用这份许可。
        issued = cache(policy)
        extra, gaps, suggested = _extras(goals, basis, edges, rows, core, access, issued, scope)
        types = tuple(dict.fromkeys((*core, *(hop.end for hop in extra))))
        permissions = _permissions(issued, access, types, rows)
        # 重签仍核实完整授权。用户泛问的是关联方，不能顺带把其他可显示的列加入补读。
        projection = permissions
        if "related" in goals.purposes.values():
            projection = tuple(
                (r, p if r in core else replace(p, display=tuple(f for f, _ in p.party_names)))
                for r, p in permissions
            )
        rights = dict(projection)
        if (
            rights[root].plant != DefinitionRef(*origin.conditions[0].field)
            or any(rights[owner].global_rows for owner in core)
        ):
            return "not_authorized"

        # 只检查实际要展示的定义。内部主键、筛选列没有显示名时，不能拿接口标识填进问题或依据。
        names = (
            *types, identifier, *(DefinitionRef(*term.field) for term in origin.terms),
            *(r for _, right in projection for r in right.display),
        )
        if any(not (rows[r].get("name") or "").strip() for r in names):
            return "incomplete"
        for hop in (goals.collection, *goals.inputs.values()):
            _end(rows[hop.relation], hop.direction)

        output = goals.judgment.target
        aggregates = {k: spec["source"]["aggregate"] for k, spec in rows[output.function]["inputs"].items()}
        roles = {
            name: _time_role(props[via["value"]], rights[goals.inputs[name].end], rows)
            for name, via in aggregates.items()
        }
        display = tuple(dict.fromkeys((
            *types, output.function, identifier, *(DefinitionRef(*t.field) for t in origin.terms),
            *(hop.relation for hop in (goals.collection, *goals.inputs.values(), *extra)),
            *(props[v["value"]] for v in aggregates.values()),
            *(props[v["where"]["property"]] for v in aggregates.values() if "where" in v),
            *(r for _, right in projection for r in right.display),
            *(p.plant for _, p in permissions if p.plant),
        )))
        keys = {ref: _primary(rows[ref], props) for ref in types}
        if not all(keys.values()):
            return "missing_key"
        required = {refs[r] for r in (*display, *keys.values())}
        # 与规则一起取定义，只申请普通参照的名称和主键。可选列不能占去主项的定义名额。
        name_source = _name_source(goals, basis, rows, access, issued, scope, set(types), suggested)
        if name_source:
            hop, field = name_source
            key = _primary(rows[hop.end], props)
            needed = {refs[r] for r in (hop.end, hop.relation, field, key)} if key else set()
            if needed and len(session.details.keys() | required | needed) <= session.max_definitions:
                required.update(needed)
            else:
                name_source = None
        if stop := words.check() or await session.verify(tuple(r for r in words.rows if r in required)):
            return stop
        originals = dict(session.details)

        def check() -> str | None:
            """策略和授权均可能在等待期间变化，详情与规则正文不得分属两次授权。"""
            if _permissions(policy, access, types, rows) != permissions:
                return "not_authorized"
            return words.check() or _consistent(session, words.rows, originals)

        if stop := check():
            return stop
        docs = {r: originals[refs[r]] for r in (*display, *keys.values())}
        objects = {r: ObjectType(docs[r], docs[keys[r]]) for r in types}
        for obj in objects.values():
            key_type(session.access, obj)

        def checked(hop: PathStep) -> LinkStep:
            return step(session, objects[hop.start], objects[hop.end], docs[hop.relation], hop.direction)

        where = tuple(Condition(originals[t.field], "eq", t.value) for t in origin.terms)
        _filters(session.access, objects[root], where)
        collection = checked(goals.collection)
        inputs = {}
        for name, via in aggregates.items():
            link = checked(goals.inputs[name])
            condition = None
            if clause := via.get("where"):
                condition = Condition(docs[props[clause["property"]]], clause["op"], clause["value"])
                _filters(session.access, link.target, (condition,))
            inputs[name] = RuleInput(link, docs[props[via["value"]]], condition)
        columns = _columns(session, objects, docs, projection, identifier, inputs, gaps)
        # 只承诺已获准且会从参与记录核对的状态。不因问进度而追查其他对象。
        statuses = ()
        if "detail" in goals.purposes.values():
            statuses = tuple(
                f"{rows[r]['name']}的{c.definition['name']}" for r in core if r in goals.participants
                for c in columns[r.ref] if c.definition.get("role") == "status"
                and DefinitionRef(*c.ref) in rights[r].display
            )
            if not statuses:
                gaps.extend(g.focus.mention.text for g, purpose in goals.purposes.items() if purpose == "detail")
        gaps.extend(_missing_values(basis, rows, goals, rights, columns))
        additions = tuple(ExtraRead(objects[e.start], checked(e), _end(rows[e.relation], e.direction)) for e in extra)
        rule = await get_rule(session.access, docs[output.function])
        if stop := rule.stop or check():
            return stop
        related = bind_related_rule(
            session.access, rule, collection.target, tuple(originals.values()), output.key,
            goals.duration, words.intake.observed_at, roles,
        )
        if related.types != {r.ref for r in core}:
            return "invalid_link"
        context = None
        if name_source and policy(access, hop.end) == issued(access, hop.end):
            # 参照不属于判断输入。单独核实本次出站端与名称列，不把额外的展示许可当作查询投影。
            try:
                target = ObjectType(originals[refs[hop.end]], originals[refs[key]])
                link = step(session, objects[hop.start], target, originals[refs[hop.relation]], hop.direction)
                selected = (originals[refs[field]],)
                _projection(session.access, target, selected)
                context = ExtraRead(objects[hop.start], link, _end(rows[hop.relation], hop.direction))
            except (QuantityGap, ReadFailure):
                pass
            else:
                columns[target.name] = selected
                permissions += ((hop.end, issued(access, hop.end)),)
                display += (hop.relation, hop.end, field)
        proposed = any(goals.purposes.get(g, g.intent) != "detail" for g in suggested)
        prompt = _question(
            goals, rows, day, identifier, separator, edges, additions, proposed, rights, context, statuses,
        )
        return SuccessorPlan(
            objects[root], where, docs[identifier], separator, word.text, collection, rule, related, roles,
            inputs, additions, columns, permissions, display, prompt, output.label, tuple(dict.fromkeys(gaps)), context,
        )
    except QuantityGap as gap:
        return str(gap)
    except ReadFailure as failure:
        return failure.stop
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return "incomplete"
