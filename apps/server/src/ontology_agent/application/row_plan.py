"""从同一批已绑定目标核实编号范围、出站关系和所求列。这里只签发定义，确认前不读取实例。"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace

from ontology_agent.adapters.models.protocol import DISCOVERY_VERSIONS, SEMANTIC_VERSIONS
from ontology_agent.adapters.platform import Condition, DefinitionDetail, LinkStep, ObjectType
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable, valid_mention
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .fact_paths import direct_step, directed_steps, hinted_steps, unique_step
from .filtered_goal import _QUALIFIER
from .first_lookup import FirstLookup
from .gap_context import _identifies
from .goal_intake import _IDENTIFIER, _consistent, _primary, _uncovered, _unit_ref, _value_columns
from .local_goals import PathStep, ProposedGoal, ProposedPath, valid_dependencies
from .meaning_candidates import _overlaps
from .measure_binding import step
from .measure_goals import MeasureWords
from .measure_plan import _EXTRA_ACTION, _NOW, _RESTRICTION, _literal, _one
from .name_proposal import NameBasis
from .object_plan import ObjectPlan, moment
from .path_plan import PathAccess, PathPolicy, _end, _permissions
from .proposed_scope import ProposedPhrase, _labels, _simple
from .published_event import EventIntent
from .scoped_identifier import identifier_range
from .scoped_value import _focus
from .shared_scope import oriented_path
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class RowField:
    """一项原值及其单位来源。同行单位要等实际记录返回后逐行核实。"""

    attribute: DefinitionDetail
    unit_property: DefinitionDetail | None
    requested_unit: str | None


@dataclass(frozen=True, repr=False)
class RowPlan:
    """按实际出站方向连接同一批记录。编号起点的首列是范围编号，名单不附加属性所求。"""

    owner: ObjectType
    where: tuple[Condition, ...]
    select: tuple[DefinitionDetail, ...]
    reference: str
    separator: str
    steps: tuple[LinkStep, ...]
    columns: dict[str, tuple[DefinitionDetail, ...]]
    fields: tuple[RowField, ...]
    permissions: tuple[tuple[DefinitionRef, PathAccess], ...]
    display: tuple[DefinitionRef, ...]
    label: str
    question: str
    proposal: NameBasis
    snapshot: ObjectPlan | None = None


def _endpoints(goals, rows, props):
    """编号声明决定起点。逐列读取要有共同属主，独立名单只能指向一个终点。"""
    objects = {r.ref: r for r in rows if r.kind == "objectType"}
    listing = goals[0].operation == "collect"
    target = goals[0].target if listing else _one(list({objects[rows[g.target]["objectType"]] for g in goals}))
    ref = _one(list({p for g in goals for p in g.support if p.role == "reference"}))
    if not _IDENTIFIER.fullmatch(ref.mention.text) or listing and goals[0].focus.candidates != {target}:
        raise QuantityGap("invalid_proposal")
    owner = _one([
        r for r in objects.values() if "scopedIdentifier" in rows[r]
        and ref.candidates <= {r, props.get(rows[r]["scopedIdentifier"]["code"])}
    ])
    return owner, target, ref


def _route(
    basis: NameBasis, rows: dict, owner: DefinitionRef, target: DefinitionRef,
) -> tuple[PathStep, ...]:
    """多列可以共用提议路径。只在同一条已开放的直连上允许从另一端描述读取。"""
    edges = directed_steps(rows)
    routes = set()
    for goal in basis.goals:
        if goal.relation and (len(goal.paths) != 1 or len(goal.paths[0].steps) != 1
                              or goal.paths[0].steps[0].relation != goal.relation):
            raise QuantityGap("invalid_link")
        for path in goal.paths:
            hinted_steps((path,), edges)
            if goal.operation == "read" and path.start != owner:
                path = oriented_path(path, owner.ref, rows, to_owner=False)
            if not path or path.start != owner or path.end != target:
                raise QuantityGap("invalid_link")
            routes.add(path.steps)
    if not routes:
        if basis.goals[0].operation == "collect":
            raise QuantityGap("invalid_link")
        return () if owner == target else (unique_step(owner, target, edges),)
    hops = _one(list(routes))
    for hop in hops:
        # 显式路径不能越过同端的其他业务角色。只核准这一跳，不能用旁路替代它。
        if direct_step(hop.start, hop.end, edges)[0] != hop:
            raise QuantityGap("invalid_link")
    return hops


def revisable_scope(
    basis: NameBasis, question: str, rows: dict, offered: Iterable[ProposedPath],
) -> tuple[DefinitionRef, tuple[DefinitionRef, DefinitionRef]] | None:
    """按取数规则试核本轮菜单。只交回原问可核准的所求和编号声明，不把试查的路线用于派发。"""
    props = {r.ref: r for r in rows if r.kind == "property"}
    owner, target, ref = _endpoints(basis.goals, rows, props)
    spec = rows[owner]["scopedIdentifier"]
    code = props[spec["code"]]
    if (rows[code].get("objectType") != owner.ref or rows[code].get("role") != "code"
            or not valid_segment(question, ref.mention, spec["separator"])):
        return None
    try:
        _route(basis, rows, owner, target)
        return None
    except QuantityGap as error:
        if str(error) != "invalid_link":
            return None

    # 合法的反向描述已由原路线核准。只在明确的编号和所求之间试查，竞争角色和无路仍由原入口处理。
    listing = basis.goals[0].operation == "collect"
    targets = set()
    for path in offered:
        if path.start != owner or not listing and path.end != target:
            continue
        goals = tuple(replace(g, paths=(path,), relation=None) for g in basis.goals)
        if listing:
            goal, = goals
            focus = replace(goal.focus, candidates=frozenset({path.end}))
            goals = (replace(goal, target=path.end, focus=focus),)
        phrases = tuple(dict.fromkeys(p for g in goals for p in (g.focus, *g.support)))
        trial = replace(basis, goals=goals, phrases=phrases)
        try:
            hops = _route(trial, rows, owner, path.end)
            _coverage(question, trial, rows, (owner, *(s.end for s in hops)), hops, code, ref)
        except QuantityGap:
            continue
        targets.add(path.end)
    if len(targets) == 1:
        return targets.pop(), (owner, code)


_CONNECTOR = re.compile(
    r"\s|请问|请|帮我|查(?:询|下)?|看看?|一下|列出|哪些|哪几笔|什么|多少|分别|各自|各|每个|所有|"
    r"对应|关联|涉及|名单|上|里|中|都|有|是|的|呢|了|和|与|以及|及|[，,、？?。！!]"
)
_JOIN = re.compile(rf"(?:{_CONNECTOR.pattern})*+")


def _relation_words(remainder: str, rows: dict, names: dict) -> None:
    """路径和所求已有原词依据时，允许口语描述关系。独立限定和目录里的其他所求仍须单独核实。"""
    rest = _CONNECTOR.sub(" ", remainder)
    if (
        _QUALIFIER.search(remainder) or _EXTRA_ACTION.search(rest) or _RESTRICTION.search(rest)
        or any(c.isnumeric() for c in rest) or re.search(r"[<>=≤≥和与另]|以及", remainder)
        or any(r not in names and any(len(n) >= 2 and n in remainder for n in _labels(row))
               for r, row in rows.items())
    ):
        raise QuantityGap("unsupported")


def _named_list(text: str, rows: dict, names: dict, last: PathStep, remainder: str) -> bool:
    """有正式终点或出站角色时，问句中的动作可以随关系一并确认。不能借此省去另一项要求。"""
    labels = names[last.end] | names[last.relation]
    explicit = {name for name in labels if name in text}
    if "多少" in remainder:
        raise QuantityGap("unsupported")
    if _JOIN.fullmatch(remainder) and not explicit:
        return False
    if not explicit:
        # 简称要在原句连续出现，不能从分隔的两段拼出一个名称。
        short = _CONNECTOR.sub("", remainder)
        if len(short) < 2 or short not in remainder or not _simple(short) or not any(short in n for n in labels):
            raise QuantityGap("unsupported")
        explicit.add(short)
    elif not _JOIN.fullmatch(remainder):
        _relation_words(remainder, rows, names)
    if any(r.kind == "objectType" and r != last.end and explicit & _labels(row) for r, row in rows.items()):
        raise QuantityGap("clarify")
    return True


def _route_question(question, reference, goal, rows, names, last, pattern, gaps):
    """一条路径只解释一个所求。按终点在原问中的位置区分关系描述、对象修饰和另起的提问。"""
    word = reference.mention
    text = normalized(question[:word.start] + " " + question[word.start + len(word.text):])
    listing = goal.operation == "collect"
    names = {**names, goal.target: _labels(rows[goal.target])}
    targets = names[goal.target] | (names[last.relation] if listing else set())
    if not any(n in text for n in targets):
        # 用户可以只说列名或终点的连续简称，但不能凭模型选中它就忽略未引用的条件。
        focus = goal.focus.mention
        hits = _overlaps(focus, {goal.target: rows[goal.target]})
        if not hits or isinstance(hits, str):
            if any(not _JOIN.fullmatch(re.sub(_NOW, " ", pattern.sub(" ", normalized(g.text)))) for g in gaps):
                raise QuantityGap("unsupported")
            return
        targets = {normalized(question[h.start:h.start + h.length]) for h in hits[goal.target]}
    anchor = re.search("|".join(map(re.escape, sorted(targets, key=len, reverse=True))), text)
    if not anchor:
        raise QuantityGap("unsupported")
    before = pattern.split(re.sub(_NOW, " ", text[:anchor.start()]))
    after = re.sub(_NOW, " ", text[anchor.end():])
    remainder = " ".join((*before, pattern.sub(" ", after)))
    _relation_words(remainder, rows, names)
    if ("多少" in remainder and (listing or "多少" not in goal.focus.mention.text)
            or len(re.findall(r"哪|什么|谁|多少", remainder)) > 1):
        raise QuantityGap("unsupported")

    # 路径名划开了各个对象。只有所求前的短动作或同一指代中的口语主体可随关系确认，
    # 跳过已识别的对象就可能把它的筛选值当成动作。这里的简称不用于选路或排除竞争。
    ask = re.search(r"(?:哪(?:几?[\u4e00-\u9fff])?|什么|谁)\s*$", before[-1])
    if ask:
        before[-1] = before[-1][:ask.start()].rstrip()
    labels = set.union(*names.values())
    for i, span in enumerate(before):
        terms = _CONNECTOR.sub(" ", span).split()
        pronouns = {w for w in terms if w.startswith(("这", "那", "该")) and _simple(w)}
        rest = [w for w in terms if w not in pronouns and not any(w in n for n in labels)]
        if rest and not (
            ask and i == len(before) - 1 and len(rest) == 1 and len(rest[0]) <= 4
            and (span.endswith(rest[0]) or listing and pronouns and _simple(rest[0]))
            and _literal(rest[0], linked=True, name=False)
        ):
            raise QuantityGap("unsupported")
    tail = after.strip().rstrip("?。!呢了").removesuffix("的")
    if not _JOIN.fullmatch(after) and not (ask and _simple(tail)):
        raise QuantityGap("unsupported")


def _coverage(
    question: str, basis: NameBasis, rows: dict, types: tuple[DefinitionRef, ...], hops: tuple[PathStep, ...],
    identifier: DefinitionRef, reference: ProposedPhrase,
) -> None:
    """只合并同一处的编号和观察词。独立时间、数量、否定和未解释的限定不能借整句焦点带过。"""
    phrases = {p for g in basis.goals for p in (*g.support, g.focus)}
    if phrases != set(basis.phrases) or any(
        not valid_mention(question, p.mention) or p.mention.expansions for p in phrases
    ):
        raise QuantityGap("invalid_proposal")
    names = {r: _labels(rows[r]) for r in (*types, identifier)}
    for hop in hops:
        names[hop.relation] = _labels(rows[hop.relation]) | {normalized(_end(rows[hop.relation], hop.direction))}
    labels = set.union(*names.values())
    pattern = re.compile("|".join(map(re.escape, sorted(labels, key=len, reverse=True))))
    goal = basis.goals[0]
    listing = goal.operation == "collect"
    named = False
    for part in phrases - {reference}:
        text = normalized(part.mention.text)
        if part.role == "time":
            if part.candidates or not re.fullmatch(_NOW, text):
                raise QuantityGap("invalid_time")
        elif part.role == "focus":
            if listing:
                named |= _named_list(text, rows, names, hops[-1], pattern.sub(" ", text))
        elif part.role in ("subject", "condition"):
            matches = {r for r, labels in names.items() if text in labels}
            if not matches and part.role == "subject" and len(text) >= 2 and _simple(text):
                matches = {r for r in types if any(text in n for n in names[r])}
            if not matches or not part.candidates <= matches:
                raise QuantityGap("unsupported")
            if listing and part.role == "subject" and matches & {types[-1], hops[-1].relation}:
                left, right = sorted((basis.goals[0].focus.mention, part.mention), key=lambda m: m.start)
                named |= not question[left.start + len(left.text):right.start].strip()
        else:
            raise QuantityGap("unsupported")
    if listing and not named:
        raise QuantityGap("unsupported")
    gaps = _uncovered(question, 0, len(question), [p.mention for p in phrases], _JOIN)
    if basis.version in SEMANTIC_VERSIONS and hops and len(basis.goals) == 1:
        _route_question(question, reference, goal, rows, names, hops[-1], pattern, gaps)
    elif any(not _JOIN.fullmatch(pattern.sub(" ", normalized(gap.text))) for gap in gaps):
        raise QuantityGap("unsupported")


def _field_goals(basis: NameBasis, rows: dict) -> tuple[ProposedGoal, ...]:
    """同一段原文列出多项时，先核对每一项都被点名，再分别检查列与单位。保留原提议供回看。"""
    if basis.goals[0].operation == "collect":
        return ()
    targets = {g.target: rows[g.target] for g in basis.goals}
    result = []
    for goal in basis.goals:
        raw = goal.focus.mention
        shared = {g.target for g in basis.goals if g.focus.mention == raw}
        if not goal.focus.candidates <= shared or goal.target not in goal.focus.candidates:
            raise QuantityGap("clarify")
        if len(targets) == 1 or len(shared) == 1 and not any(
            name in normalized(raw.text) for r in targets if r != goal.target for name in _labels(rows[r])
        ):
            result.append(goal)
            continue
        # 规范化仅用于比对。原文中的全角字符、大小写及位置必须随各自的所求交给下一步。
        hits = _overlaps(Mention(0, raw.text), targets)
        if isinstance(hits, str):
            raise QuantityGap(hits)
        found = {}
        for r, occurrences in hits.items():
            spans = [Mention(h.start, raw.text[h.start:h.start + h.length]) for h in occurrences]
            if spans := [m for m in spans if normalized(m.text) in _labels(rows[r])]:
                found[r] = _one(spans)
        if not shared <= found.keys() or _uncovered(raw.text, 0, len(raw.text), list(found.values()), _JOIN):
            raise QuantityGap("unsupported")
        piece = found[goal.target]
        goal = replace(goal, focus=replace(goal.focus, mention=Mention(raw.start + piece.start, piece.text)))
        result.append(goal)
    return tuple(result)


def row_scope(session, words, intent, scope, access):
    """编号、按日判断共用任务范围。恢复时不能更换观察时点、所属应用或业务时区。"""
    task, sdk = session.view, session.access
    zone = session.directory_zone(task.zone)
    if (
        not zone or type(intent) is not EventIntent or intent.error()
        or event_instant(intent.as_of) != words.intake.observed_at or task.question != words.intake.question
        or (task.task_id, task.authorization) != (access.owner.run_id, access.authorization)
        or (sdk._application, sdk._ontology) != (access.owner.application, access.owner.ontology)
        or scope is not None and (not scope.same_terms(intent) or scope.context.get("asOf") != intent.as_of)
    ):
        return None
    return zone


def identity_columns(permissions, rows, keys, props):
    """只用获准的编号、名称和区分列标识对象。单位、未声明的主键和时间列不能冒充身份。"""
    units = {rows[r].get("unitProperty") for r in props.values()}
    return {r: tuple(c for c in right.display if (
        _identifies(c, rows[c], keys[r], units)
        or c != keys[r] and rows[c].get("role") == "name" and rows[c].get("baseType") == "string"
    )) for r, right in permissions}


async def prepare_rows(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, scope: ScopeGrant | None,
    access: DeliveryAccess, policy: PathPolicy | None,
) -> RowPlan | str:
    """按分区和业务日核实短号，合并签发各端原件。跨过等待后重核本次许可，不借用快照的读取资格。"""
    if stop := words.check():
        return stop
    task, sdk = session.view, session.access
    if not policy or not {"objectType", "property"} <= set(words.kinds):
        return "not_authorized"
    if not (zone := row_scope(session, words, intent, scope, access)):
        return "invalid_scope"
    goals = basis.goals
    listing = len(goals) == 1 and goals[0].operation == "collect"
    if (
        not goals or basis.version not in DISCOVERY_VERSIONS or basis.combine != "separate"
        or not valid_dependencies(goals)
        or any(g.intent or g.claims or g.gap not in ("none", "ambiguous")
               or g.operation != ("collect" if listing else "read") or type(g.target) is not DefinitionRef
               or g.target.kind != ("objectType" if listing else "property") or g.target not in g.focus.candidates
               or g.focus.role != "focus" for g in goals)
        or len({g.target for g in goals}) != len(goals)
    ):
        return "unsupported"
    try:
        refs = {DefinitionRef(*r): r for r, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
        rows = {r: words.rows[src] for r, src in refs.items()}
        props = {r.ref: r for r in rows if r.kind == "property"}
        owner, target, ref = _endpoints(goals, rows, props)
        spec = identifier_range(session, words.rows, refs[owner], ref.mention, intent.terms())
        if isinstance(spec, str):
            return spec
        identifier = DefinitionRef(*spec.identifier)
        if (owner != target or basis.paths) and "linkType" not in words.kinds:
            return "not_authorized"
        hops = _route(basis, rows, owner, target)
        types = (owner, *(s.end for s in hops))
        if scope and not scope.ordinary(*(r.ref for r in types)):
            return "snapshot_required"
        _coverage(task.question, basis, rows, types, hops, identifier, ref)
        permissions = _permissions(policy, access, types, rows)
        rights = dict(permissions)
        if rights[owner].plant != DefinitionRef(*spec.conditions[0].field) or identifier not in rights[owner].display:
            return "not_authorized"
        keys = {r: _primary(rows[r], props) for r in types}
        if not all(keys.values()):
            return "missing_key"
        fields = []
        field_refs = []
        for goal in _field_goals(basis, rows):
            unit = _unit_ref(session, rows, props, target, goal.target)
            requested = _focus(words, goal, target, rows, refs, rights[target])
            fields.append((goal.target, unit, requested))
            field_refs.extend((goal.target, unit) if unit else (goal.target,))
        if not set(field_refs) <= set(rights[target].display):
            return "not_authorized"

        projections = {owner: (identifier,), **identity_columns(permissions[1:], rows, keys, props)}
        if listing and not projections[target]:
            return "not_authorized"
        projections[target] = tuple(dict.fromkeys((*projections[target], *field_refs)))
        display = tuple(dict.fromkeys((
            *types, *(s.relation for s in hops), *(DefinitionRef(*c.field) for c in spec.terms),
            *(c for r in types for c in projections[r]),
        )))
        if any(not (rows[r].get("name") or "").strip() for r in display if r.kind != "linkType"):
            return "incomplete"
        required = {refs[r] for r in (*display, *keys.values())}
        if stop := words.check() or await session.verify(tuple(r for r in words.rows if r in required)):
            return stop
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        if _permissions(policy, access, types, rows) != permissions:
            return "not_authorized"
        docs = {r: session.details[refs[r]] for r in (*display, *keys.values())}
        typed = {r: ObjectType(docs[r], docs[keys[r]]) for r in types}
        where = tuple(Condition(session.details[t.field], "eq", t.value) for t in spec.terms)
        _filters(sdk, typed[owner], where)
        columns = {}
        for r, obj in typed.items():
            key_type(sdk, obj)
            selected = tuple(docs[c] for c in projections[r]) or (obj.primary_key,)
            _projection(sdk, obj, selected)
            columns[obj.name] = selected
        steps = tuple(step(session, typed[h.start], typed[h.end], docs[h.relation], h.direction) for h in hops)
        requested = tuple(RowField(docs[c], docs.get(u), unit) for c, u, unit in fields)
        if any(not _value_columns(typed[target], f.attribute, f.unit_property) for f in requested):
            return "missing_unit"
        label = rows[target]["name"]
        path = " → ".join(_end(rows[h.relation], h.direction) for h in hops)
        route = f"沿“{path}”" if path else ""
        want = "名单" if listing else "的" + "、".join(rows[f]["name"] for f, _, _ in fields)
        observed = moment(intent.as_of, zone).removeprefix(f"{spec.day.value} ")
        question = (
            f"用{rows[owner]['name']}的“{rows[identifier]['name']}”末段匹配短号 {ref.mention.text}，"
            f"{route}逐笔查{label}{want}吗？\n"
            f"业务日 {spec.day.value}，{rows[rights[owner].plant]['name']} {intent.plant}，观察时点 {observed}。"
        )
        return RowPlan(
            typed[owner], where, columns[owner.ref], ref.mention.text, spec.separator, steps, columns,
            requested, permissions, display, label, question, basis,
        )
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError):
        return "incomplete"
