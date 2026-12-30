"""把同一时间规则的筛选条件绑定到业务日内的对象集合。这里只核实定义和规则，确认后才可读行。"""

import re
from dataclasses import dataclass
from datetime import date, time, timedelta

from ontology_agent.adapters.models.protocol import OBJECT_VERSIONS
from ontology_agent.adapters.platform import Condition, DefinitionDetail, ObjectType, RuleResult, get_rule
from ontology_agent.adapters.platform._objects import key_type, property_name
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.adapters.platform.row_verdicts import _dependencies
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.evidence.row_verdicts import RowCondition
from ontology_agent.agent.grounding import usable, valid_mention
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.semantic_binding import local_instant
from ontology_agent.agent.grounding.window_rule import applies_at, time_comparisons, time_inputs
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .goal_intake import _consistent, _primary, _uncovered
from .local_goals import valid_dependencies
from .measure_binding import step
from .measure_goals import MeasureWords
from .measure_plan import _EXTRA_ACTION, _NOW, _one
from .name_proposal import NameBasis
from .object_plan import moment
from .path_plan import PathAccess, PathPolicy, _DAY, _end, _observation, _permissions
from .proposed_scope import _labels
from .published_event import EventIntent
from .related_choice import matches_type, proposed_route, related_routes, role_names
from .row_plan import RowPlan, _CONNECTOR, identity_columns, row_scope
from .verdict_goal import _predicate
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False, kw_only=True)
class FilterPlan(RowPlan):
    """按 owner 的同一批实键调用规则。clock 只供复核日范围和输入一致性，不能当作可见身份。"""

    rule: RuleResult
    inputs: dict[str, tuple[str, str]]
    conditions: tuple[RowCondition, ...]
    match: str
    clock: DefinitionDetail
    clock_input: str

    def signature(self) -> tuple:
        """跨访问只比较稳定读法。目录摘要之外还要锁定规则正文、条件、方向和实际投影。"""
        return (
            self.proposal, self.rule.rule, self.conditions, self.match, self.clock.ref, self.clock_input,
            tuple((c.property.ref, c.op, c.value) for c in self.where),
            tuple((h.link.ref, h.direction, h.api_name, h.target.detail.ref) for h in self.steps),
            tuple(d.ref for d in self.select),
            tuple((name, tuple(d.ref for d in columns)) for name, columns in self.columns.items()),
        )


@dataclass(frozen=True, repr=False)
class FilterChoices:
    """本次访问共同签发的全部候选。只有选择通过复核后才交出一份可执行计划。"""

    question: str
    display: tuple[DefinitionRef, ...]
    permissions: tuple[tuple[DefinitionRef, PathAccess], ...]
    options: tuple[tuple[str, FilterPlan], ...]


_ANY = re.compile(r"或者?|任一|至少一项")
_ALL = re.compile(r"并且|而且|且|同时|全部")
_JOIN = re.compile(rf"(?:{_CONNECTOR.pattern}|{_NOW}|{_ANY.pattern}|{_ALL.pattern}|但(?:是)?|却|并|还|在|按)++")
_RESTRICT = re.compile(r"[<>≤≥=只仅限除昨明每最另]|等于|大于|小于|至少|至多|之前|之后|以上|以下|上午|下午|多少")


def _coverage(question, basis, rows, types, route, clocks, day):
    """原词、共同范围和逻辑分别核实。口语谓词随正式输出确认，不能用它包住独立筛选或另一个问题。"""
    goals = basis.goals
    phrases = {*goals[0].support, *(g.focus for g in goals)}
    if phrases != set(basis.phrases) or any(
        not valid_mention(question, p.mention) or p.mention.expansions for p in phrases
    ):
        raise QuantityGap("invalid_proposal")
    names = {r: _labels(rows[r]) for r in types}
    for h in route:
        names[h.relation] = role_names(h, rows)
    times, targets, roles, middle = [], set(), set(), set()

    def stated(text, role="subject", hints=frozenset()):
        """只认原话中出现的限定。模型点选的路径不等于用户点名了那条关系。"""
        matched = {r for r, labels in names.items() if text in labels}
        if not matched and role == "subject":
            matched = {r for r in types if matches_type(text, names[r])}
            if route and types[-1] in matched and (not hints or types[-1] in hints):
                matched = {types[-1]}
        # 对象名和所选出站端完全同名时，提到这个对象仍不代表用户指定了关系。
        if route and role == "subject" and matched == {types[-1], route[-1].relation}:
            matched = {types[-1]}
        if role not in ("subject", "condition") or len(matched) != 1:
            raise QuantityGap("unsupported")
        ref, = matched
        if route and ref == types[-1]:
            if any(type(r) is not DefinitionRef or r.kind != "objectType"
                   or not matches_type(text, _labels(rows[r])) for r in hints):
                raise QuantityGap("unsupported")
            targets.add(text)
        elif not hints <= matched:
            raise QuantityGap("unsupported")
        elif ref.kind == "linkType":
            roles.add(text)
        elif ref != types[0]:
            middle.add(text)

    for p in goals[0].support:
        if _observation(p):
            continue
        if p.role == "time":
            times.append(p)
            continue
        stated(normalized(p.mention.text), p.role, p.candidates)

    # 同一宿主上的日范围提示可包含多列。只留下已发布函数的可筛直接输入，不能凭角色优先级选时刻。
    if len(times) != 1:
        raise QuantityGap("invalid_day")
    when, = times
    text = normalized(when.mention.text)
    hints = when.candidates
    if any(r.kind != "property" or rows[r].get("objectType") != types[0].ref
           or rows[r].get("baseType") != "timestamp" for r in hints):
        raise QuantityGap("invalid_time")
    spans = [p.mention for p in phrases]
    gaps = _uncovered(question, 0, len(question), spans, re.compile(r"\s*"))
    outside = " ".join((text, *(normalized(gap.text) for gap in gaps)))
    named = {r for r in clocks | hints if any(n in outside for n in _labels(rows[r]))}
    available = {r for r in clocks if rows[r].get("filterable") is True}
    if hints:
        available &= hints
    if len(named) > 1 or not named and len(available) > 1:
        raise QuantityGap("filter_clock")
    if not available:
        raise QuantityGap("invalid_time")
    clock = _one(list(named or available))
    if clock not in available:
        raise QuantityGap("invalid_time")
    # 如果用可能为空的实绩分日，缺这项的记录连判断都不会进入。须由原话明确这一用途。
    if len(clocks) > 1 and not named and rows[clock].get("role") == "actualTime":
        raise QuantityGap("filter_clock")
    pattern = re.compile("|".join(map(re.escape, sorted(_labels(rows[clock]), key=len, reverse=True))))
    term = pattern.sub("", text).strip().removeprefix("在")
    if not _DAY.fullmatch(term) and term != day:
        raise QuantityGap("invalid_day")

    # 只在真实名称外看组合词。引文折叠后仍要核对每一段未被解释的原话。
    def known_word(match):
        if match[0] not in clock_names:
            stated(match[0])
        return " "

    clock_names = _labels(rows[clock])
    labels = set.union(*names.values(), clock_names)
    known = re.compile("|".join(map(re.escape, sorted(labels, key=len, reverse=True))))
    join = " ".join(known.sub(known_word, normalized(g.text)) for g in gaps)
    # 名单简称可以没有单独的 subject。每段必须完整对应终点，不能把额外限定一同折叠。
    for word in filter(None, _JOIN.split(join)):
        if not route or targets and word not in targets or not matches_type(word, names[types[-1]]):
            raise QuantityGap("unsupported")
        targets.add(word)
    if "多少" in join:
        raise QuantityGap("unsupported")
    if (_ANY.search(join) and (len(goals) == 1 or goals[0].match_combine != "any")
            or len(goals) > 1 and _ALL.search(join) and goals[0].match_combine != "all"):
        raise QuantityGap("unsupported")

    for goal in goals:
        ref = goal.target
        outputs = rows[ref.function]["outputs"]
        item = outputs[ref.key]
        if goal.focus.role != "focus" or item.get("type") != "boolean" or item.get("label") != ref.label:
            raise QuantityGap("invalid_proposal")
        raw, label = _predicate(goal.focus.mention.text), _predicate(ref.label)
        if not raw or not label:
            raise QuantityGap("invalid_proposal")
        if any(key != ref.key and _predicate(v.get("label", "")) in (raw, label) for key, v in outputs.items()):
            raise QuantityGap("verdict_conflict")
        # 方向只来自明确的 expected，口语提法与所选输出一起写入确认。不按词头猜规则真假。
        if not goal.expected and raw == label:
            raise QuantityGap("unsupported")
        if raw != label and (
            _RESTRICT.search(raw) or _EXTRA_ACTION.search(raw) or any(c.isnumeric() for c in raw)
            or _ANY.search(raw) or _ALL.search(raw)
        ):
            raise QuantityGap("unsupported")
    return clock, related_routes(route, rows, targets, roles, middle)


def _inputs(sdk, owner, docs, columns):
    """角色和显式计划配对来自已签发的属性。实际时间即使为空，也仍是规则输入。"""
    inputs = {}
    for name, ref in columns.items():
        attr = docs[ref]
        property_name(sdk, owner, attr)
        role = attr.definition.get("role")
        if role not in ("actualTime", "plannedTime", "deadline"):
            raise QuantityGap("verdict_unsupported")
        if "plannedTimeOf" in attr.definition:
            planned = _one([d for d in docs.values() if d.ref.ref == attr.definition["plannedTimeOf"]])
            if (role != "actualTime" or planned.ref not in attr.requires or planned.definition.get("role") != "plannedTime"
                    or planned.definition.get("baseType") != "timestamp"):
                raise QuantityGap("workspace_definitions")
            property_name(sdk, owner, planned)
        inputs[name] = (attr.definition["name"], role)
    return inputs


async def prepare_filter(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, scope: ScopeGrant | None,
    access: DeliveryAccess, policy: PathPolicy | None,
) -> FilterPlan | FilterChoices | str:
    """共同核准业务日、分区、原始关系和所有布尔比较，保留原建议供补答时逐项复核。"""
    if stop := words.check():
        return stop
    task, sdk = session.view, session.access
    goals = basis.goals
    if (
        basis.version not in OBJECT_VERSIONS or basis.combine != "separate" or not goals or goals[0].expected is None
        or not valid_dependencies(goals)
    ):
        return "unsupported"
    if not policy or not {"objectType", "property", "function"} <= set(words.kinds) or (
        basis.paths and "linkType" not in words.kinds
    ):
        return "not_authorized"
    if not {"get_rule", "call_function", "query_objects"} <= dict(sdk.catalog).keys():
        return "verdict_unavailable"
    if not (zone := row_scope(session, words, intent, scope, access)):
        return "invalid_scope"
    try:
        refs = {DefinitionRef(*r): r for r, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
        rows = {r: words.rows[src] for r, src in refs.items()}
        fn = goals[0].target.function
        header = rows[fn]
        if (
            fn.kind != "function" or header.get("category") != "rule"
            or header.get("implementation") != {"kind": "expression"}
            or applies_at(header, words.intake.observed_at) is not True or not (sources := time_inputs(header))
        ):
            return "verdict_unsupported"
        props = {r.ref: r for r in rows if r.kind == "property"}
        columns = {name: props[col] for name, col in sources.items()}
        owner = _one([r for r in rows if r.kind == "objectType" and r.ref == header["objectType"]])
        proposed, route = proposed_route(basis, owner, rows)
        day = intent.business_date(zone.key)
        if not day or day != words.intake.observed_at.astimezone(zone).date().isoformat():
            return "invalid_day"
        # 分开换算两端，夏令时切换日并非恰好 24 小时。上界必须是次日零点且不含端点。
        start = local_instant(date.fromisoformat(day), time(), zone)
        end = local_instant(date.fromisoformat(day) + timedelta(days=1), time(), zone)
        if start is None or end is None:
            return "invalid_time"
        clock, choices = _coverage(task.question, basis, rows, (owner, *(h.end for h in route)), route,
                                   set(columns.values()), day)
        # 合并每条路径的必需定义，共用同一次详情签发和规则请求，不按候选逐项读目录。
        hops = tuple(dict.fromkeys(h for _, path in choices for h in path))
        types = tuple(dict.fromkeys((owner, *(h.end for h in hops))))
        if scope and not scope.ordinary(*(r.ref for r in types)):
            return "snapshot_required"
        permissions = _permissions(policy, access, types, rows)
        plant = permissions[0][1].plant
        keys = {r: _primary(rows[r], props) for r in types}
        if not all(keys.values()):
            return "missing_key"
        identity = identity_columns(permissions, rows, keys, props)
        if not all(identity.values()):
            return "not_authorized"
        display = tuple(dict.fromkeys((
            *types, plant, fn, *columns.values(), *(h.relation for h in hops),
            *(c for section in identity.values() for c in section),
        )))
        if any(not (rows[r].get("name") or "").strip() for r in display if r.kind != "linkType"):
            return "incomplete"
        required = {refs[r] for r in (*display, *keys.values())}
        if stop := words.check() or await session.verify(tuple(r for r in words.rows if r in required)):
            return stop
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        if permissions != _permissions(policy, access, types, rows):
            return "not_authorized"
        docs = {DefinitionRef(*r): d for r, d in session.details.items()}
        objects = {r: ObjectType(docs[r], docs[keys[r]]) for r in types}
        projection = {}
        for r in types:
            key_type(sdk, objects[r])
            projection[r.ref] = tuple(docs[c] for c in identity[r])
            _projection(sdk, objects[r], projection[r.ref])
        host = objects[owner]
        where = (Condition(docs[plant], "eq", intent.plant), Condition(docs[clock], "gte", start.isoformat()),
                 Condition(docs[clock], "lt", end.isoformat()))
        _filters(sdk, host, where)
        select = (*projection[owner.ref], docs[clock])
        _projection(sdk, host, select)
        checked = {h: step(session, objects[h.start], objects[h.end], docs[h.relation], h.direction)
                   for h in dict.fromkeys((*proposed, *hops))}
        inputs = _inputs(sdk, host, docs, columns)
        rule = await get_rule(sdk, docs[fn])
        if stop := rule.stop or words.check() or _consistent(session, words.rows, session.details):
            return stop
        if permissions != _permissions(policy, access, types, rows):
            return "not_authorized"
        _dependencies(sdk, rule, host)
        conditions = tuple(RowCondition(g.target.key, g.expected, time_comparisons(
            rule.rule, sources, output=g.target.key,
        )) for g in goals)
        if not all(c.comparisons for c in conditions):
            return "verdict_unsupported"
        match = goals[0].match_combine
        mode = "全部满足" if match == "all" else "任一满足"
        criteria = "，".join(
            (f"“{g.focus.mention.text}”按" if g.focus.mention.text != g.target.label else "")
            + f"“{g.target.label}”为{'是' if g.expected else '否'}" for g in goals
        )
        if len(choices) > 1:
            listing = "要列出哪一类关联对象？"
        else:
            label = rows[types[-1]]["name"]
            path = " → ".join(_end(rows[h.relation], h.direction) for h in route)
            listing = f"沿“{path}”列出{label}吗？" if route else f"列出{label}吗？"
        observed = moment(intent.as_of, zone).removeprefix(f"{day} ")
        question = (
            f"{rows[plant]['name']} {intent.plant}，按{rows[owner]['name']}的“{rows[clock]['name']}”"
            f"查 {day} 00:00（含）至次日 00:00（不含）的记录。\n"
            f"以 {observed} 的“{header['name']}”为准，{criteria}。"
            f"{'条件' + mode + '时，' if len(goals) > 1 else '符合时，'}{listing}"
        )

        def plan(label, path):
            """读取计划只留本选项的有向步骤、逐端投影和行权。其余选项不进入业务查询。"""
            endpoints = (owner, *(h.end for h in path))
            columns_read = {r.ref: projection[r.ref] for r in endpoints}
            rights = tuple((r, right) for r, right in permissions if r in endpoints)
            return FilterPlan(
                host, where, select, "", "", tuple(checked[h] for h in path), columns_read, (), rights,
                display, label, question, basis, rule=rule, inputs=inputs, conditions=conditions, match=match,
                clock=docs[clock], clock_input=next(n for n, c in columns.items() if c == clock),
            )

        if len(choices) == 1:
            return plan(label, route)
        return FilterChoices(question, display, permissions, tuple((name, plan(name, path)) for name, path in choices))
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return "incomplete"
