"""在一次原词提议和同一完整目录上比较原值、指名规则及需要确认的判断。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from ontology_agent.adapters.models.protocol import DISCOVERY_VERSIONS, PATH_VERSIONS
from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .discovery_goals import DiscoveryGoals
from .event_mentions import EventMentions, EventPurpose
from .filtered_goal import FilteredGoal, issue_filtered
from .filtered_property import FilterScope
from .first_lookup import FirstLookup
from .goal_intake import (
    _CLAUSE, _IDENTIFIER, _CheckedWords, _checked_words, _consistent, _issue_properties, _property_plan,
    _key_source, _matches, _primary, _uncovered, GoalIntake,
)
from .local_goals import LocalGoals, ProposedGoal
from .local_names import OutputRef
from .meaning_candidates import QUESTION, MeaningCandidate, Sources, suggested_rule
from .measure_goals import MeasureGoals, MeasureWords
from .object_plan import value_owner
from .workspace_scope import ScopeGrant
from .mention_proposals import MentionGrant, MentionInput
from .name_proposal import NameBasis, NameLoader, proposed_words
from .path_goals import PathGoals
from .proposed_scope import proposed_plan
from .scoped_value import scoped_owner
from .semantic_roles import EventBatch, Roles, RuleFocus, SemanticGrant, TypeRole, bind_semantics
from .value_mentions import ValueMention
from .verdict_goal import BoundVerdict, measure_competitor, verdict_goal
from .visible_mentions import VisibleNames


@dataclass(frozen=True, repr=False)
class NamedEvent:
    """已核实原词与一步关系。编号范围和规则正文仍须由同次访问的发布定义核准。"""

    mentions: EventMentions
    purpose: EventPurpose
    # 仅弱线索带候选，首次核实定义后必须等待选择。补答时用新访问重算，不得重提词。
    candidate: MeaningCandidate | None = None


@dataclass(frozen=True, repr=False)
class KeyedVerdict:
    """原话和目录唯一指向同一对象上的规则。尚未批准调用或取得任何业务值。"""

    words: _CheckedWords
    owner: CatalogRef
    primary: CatalogRef
    function: CatalogRef
    reference: Mention


@dataclass(frozen=True, repr=False)
class _EventPlan:
    """用于交接本次原件。指名规则没有弱线索。"""

    batch: EventBatch
    sources: Sources = frozenset()
    names: NameBasis | None = None


def _named(row: dict, word: Mention) -> bool:
    """只认正式名与发布别名，不把内部编号或说明片段当成明确指称。属性可以没有名称。"""
    return any(
        normalized(word.text) == normalized(name)
        for name in (row.get("name"), *row.get("aliases", ())) if name
    )


def _keyed_verdict(session: FirstLookup, words: _CheckedWords) -> KeyedVerdict | GoalIntake | None:
    """完整主键名须紧邻键值。先比较同名口径，再看本次能否执行，不能借工具缺失消歧。"""
    question, terms, rows = words.intake.question, words.intake.mentions, words.rows
    roles = {term.role: term.mention for term in terms}
    if len(terms) != 3 or roles.keys() != {"subject", "reference", "focus"}:
        return None
    focus, subject = roles["focus"], roles["subject"]
    matches = [
        ref for ref, row in rows.items() if ref.kind in ("function", "property", "objectType")
        and usable(row.get("status"), session.allow_trial) and _named(row, focus)
    ]
    rules = [ref for ref in matches if ref.kind == "function" and rows[ref].get("category") == "rule"]
    if not rules:
        return None
    types = [
        ref for ref, row in rows.items() if ref.kind == "objectType" and _named(row, subject)
        and usable(row.get("status"), session.allow_trial)
    ]
    if not any(rows[rule].get("objectType") == owner.ref for rule in rules for owner in types):
        return None
    if len(types) != 1 or len(matches) != 1:
        return words.stopped("clarify", focus)
    owner, = types
    rule, = rules
    key = _primary(rows[owner], {ref.ref: ref for ref in rows if ref.kind == "property"})
    if key is None or not all(rows[ref].get("name", "").strip() for ref in (owner, rule, key)):
        return words.stopped("incomplete", focus)
    labels = {rows[key]["name"], *rows[key].get("aliases", ())}
    clauses = list(_CLAUSE.finditer(question))
    if len(clauses) != 1:
        return words.stopped("unsupported")
    start, end = clauses[0].span()
    marker = _key_source(question, start, end, terms, labels)
    if not marker or _matches(session, rows, marker, owner).refs != (key,):
        return words.stopped("missing_condition", roles["reference"])
    # _key_source 已限定名称与原值之间只能是空白或单个连接符（如“编号为 42”）。
    reference = roles["reference"]
    begin = min(marker.start, reference.start)
    finish = max(marker.start + len(marker.text), reference.start + len(reference.text))
    key_phrase = Mention(begin, question[begin:finish])
    if gaps := _uncovered(question, start, end, [subject, focus, key_phrase], QUESTION):
        return words.stopped("unsupported", *gaps)
    return KeyedVerdict(words, owner, key, rule, reference)


def _event_plan(
    session: FirstLookup, words: _CheckedWords, suggest: bool, *, version: str = "mention-proposals.v3",
) -> _EventPlan | GoalIntake | None:
    """从规则声明核对主体。原话另提到终点时也须一致，不能借路径可用性代选同名项。"""
    terms, question = words.intake.mentions, words.intake.question
    references = [t.mention for t in terms if t.role == "reference"]
    if len(references) != 1 or not _IDENTIFIER.fullmatch(references[0].text):
        return None
    if len(terms) not in (3, 4) or any(t.role not in ("subject", "reference", "focus") for t in terms):
        return None
    clauses = list(_CLAUSE.finditer(question))
    if len(clauses) != 1:
        return None
    rows = words.rows
    rules = [
        (t, ref) for t in terms if t.role == "focus" for ref, row in rows.items()
        if ref.kind == "function" and row.get("category") == "rule"
        and _named(row, t.mention)
        and usable(row["status"], session.allow_trial)
    ]
    sources = frozenset()
    if not rules:
        if suggest is not True or len(terms) != 3 or {t.role for t in terms} != {"subject", "reference", "focus"}:
            return None
        focus = next(t for t in terms if t.role == "focus")
        choice = suggested_rule(session, words, focus.mention)
        if choice is None or isinstance(choice, GoalIntake):
            return choice
        rule, sources = choice
        rules.append((focus, rule))
    if gaps := _uncovered(question, *clauses[0].span(), [t.mention for t in terms], QUESTION):
        return words.stopped("unsupported", *gaps)
    if len(rules) != 1:
        return words.stopped("clarify", *(t.mention for t, _ in rules))
    focus, rule = rules[0]
    types = {
        ref.ref: ref for ref, row in rows.items()
        if ref.kind == "objectType" and usable(row["status"], session.allow_trial)
    }
    owner = rows[rule].get("objectType")
    target = types.get(owner) if type(owner) is str else None
    if target is None:
        return words.stopped("incomplete", focus.mention)

    # 不预设出发端。两处类型词可换序，显式的终点也可以是另一处 focus。
    objects = [t for t in terms if t is not focus and t.role != "reference"]
    end_word = None
    if len(objects) == 2:
        matching = [t for t in objects if _named(rows[target], t.mention)]
        if len(matching) != 1:
            return words.stopped("clarify" if matching else "no_match", *(t.mention for t in objects))
        end_word = matching[0]
        objects.remove(end_word)
    subject, = objects
    if subject.role != "subject":
        return words.stopped("unsupported", subject.mention)
    starts = [ref for ref in types.values() if _named(rows[ref], subject.mention)]
    if len(starts) != 1:
        return words.stopped("clarify" if starts else "no_match", subject.mention)
    start, = starts
    if start is target or not rows[start].get("scopedIdentifier"):
        return words.stopped("incomplete", references[0])
    # 命中别名也必须有可显示的正式名称，不能向用户回退到内部标识。
    if any(type(name) is not str or not name.strip() for name in (
        rows[start].get("name"), rows[target].get("name"), rows[rule].get("name"),
    )):
        return words.stopped("incomplete", focus.mention)
    if not sources and not end_word and any(
        ref != rule and ref.kind in ("objectType", "property", "function")
        and usable(row["status"], session.allow_trial) and _named(row, focus.mention)
        for ref, row in rows.items()
    ):
        # 正式别名与其他口径同名时，不能因为缺了主键标记就默认用户问规则。
        return words.stopped("clarify", focus.mention)

    # 反向才可查的另一条边仍是独立解释，指名规则和口语都不能仅凭可执行性代选方向。
    links = session._link_rows(start, target)
    if isinstance(links, str):
        return words.stopped(links, focus.mention)
    if len(links.items) > 1:
        return words.stopped("limit" if len(links.items) > session.max_candidates else "clarify", focus.mention)

    roles = Roles(
        "核对建议的判断" if sources else "核实指名规则", f"{version}@{focus.mention.start}",
        start=TypeRole(subject.mention),
        target=TypeRole(end_word.mention) if end_word else None,
    )
    selected = RuleFocus(focus.mention, rule, start, target, words.intake.observed_at)
    return _EventPlan(EventBatch(references[0], roles, selected), sources)


async def _issue_event(
    session: FirstLookup, grant: MentionGrant, words: _CheckedWords, plan: _EventPlan,
) -> NamedEvent | GoalIntake:
    """保留原值提议的实时核权回调，再附加本次用途和已核定两端的原件检查。"""
    batch = plan.batch
    roles = batch.roles
    purpose = EventPurpose(grant.task, roles.purpose, roles.source, True)
    originals = {}

    def check() -> str | None:
        return (
            words.check() or purpose.check(session.view, roles.purpose, roles.source)
            or _consistent(session, words.rows, originals)
        )

    if stop := check():
        return words.stopped(stop)
    session._proposal = batch, grant.kinds, check
    binding = await bind_semantics(session, batch, SemanticGrant(grant.task, roles, True))
    if binding.reason != "bound":
        return words.stopped(binding.reason, batch.focus.mention)
    originals.update(session.details)
    if stop := binding.check():
        return words.stopped(stop)
    candidate = None
    if plan.sources or plan.names:
        candidate = MeaningCandidate.capture(
            session, words, batch.focus, batch.instance, plan.sources, binding.options[0].value, plan.names,
        )
    return NamedEvent(EventMentions(binding, batch.instance), purpose, candidate)


async def _proposed_event(
    session: FirstLookup, grant: MentionGrant, words: _CheckedWords, basis: NameBasis,
) -> GoalIntake | NamedEvent:
    """首问和接受后都从完整目录排查竞争。即使只剩一项，首次也不得直接执行。"""
    choice = proposed_plan(session, words, basis.phrases)
    if isinstance(choice, GoalIntake):
        return choice
    roles = Roles("核对建议的判断", f"approved-names@{choice.focus.start}", start=TypeRole(choice.subject))
    focus = RuleFocus(choice.focus, choice.rule, choice.start, choice.target, words.intake.observed_at, proposed=True)
    plan = _EventPlan(EventBatch(choice.reference, roles, focus), names=basis)
    return await _issue_event(session, grant, words, plan)


def _read_competitor(session: FirstLookup, words: _CheckedWords, focus: Mention) -> bool:
    """未获外发许可的查询、规则和输出仍可能解释所求。属性归属及同名列由原值核验器另核。"""
    for ref, row in words.rows.items():
        if not usable(row.get("status"), session.allow_trial) or ref.kind not in ("query", "function"):
            continue
        if _named(row, focus):
            return True
        if ref.kind == "function" and any(
            field.get("label") and normalized(field["label"]) == normalized(focus.text)
            for field in row.get("outputs", {}).values()
        ):
            return True
    return False


@dataclass(frozen=True, repr=False)
class ProposedGroups:
    """一次提议移交完整目标组。实际业务依赖和分组读取资格仍须在工作台核准。"""

    words: MeasureWords
    basis: NameBasis


def _verdict(
    session: FirstLookup, words: _CheckedWords, basis: NameBasis, goal: ProposedGoal,
) -> GoalIntake | BoundVerdict | ProposedGroups:
    """先按当前声明区分单对象判断和按规则问集合，再由各自的核验器核实方向与输入。"""
    focus = goal.focus.mention
    discovery = basis.version in DISCOVERY_VERSIONS
    if measure_competitor(words, basis, focus, judge=discovery):
        return words.stopped("verdict_conflict" if discovery else "clarify", focus)
    if discovery and isinstance(words, MeasureWords) and isinstance(goal.target, OutputRef):
        from .successor_goals import asks_collection

        ref = goal.target.function
        header = words.rows.get(CatalogRef(ref.kind, ref.ref, ref.version), {})
        if usable(header.get("status"), session.allow_trial) and asks_collection(goal, header, basis.version):
            return ProposedGroups(words, basis)
    result = verdict_goal(session, words, goal, discovery=basis if discovery else None)
    if discovery and isinstance(result, GoalIntake):
        if result.reason in ("unsupported", "clarify"):
            return words.stopped("verdict_conflict" if result.reason == "clarify" else "verdict_conditions", focus)
        return result
    if isinstance(result, BoundVerdict) and basis.version in PATH_VERSIONS:
        if bool(result.relation) != bool(goal.paths):
            return words.stopped("invalid_proposal", goal.focus.mention)
        if result.relation and not discovery:
            # 发现提议已逐条核准方向与两端。旧提议只允许一条路径。
            step, = goal.paths[0].steps
            if (step.start, step.relation, step.end) != (
                DefinitionRef(*result.start), DefinitionRef(*result.relation), DefinitionRef(*result.owner),
            ):
                return words.stopped("invalid_proposal", goal.focus.mention)
    return result


def grouped_verdict(session: FirstLookup, group: ProposedGroups) -> BoundVerdict | GoalIntake | ProposedGroups:
    """首问和补答按同一原问与当前定义分流。判据已带集合时仍需按组核实输入。"""
    basis = group.basis
    if basis.version not in DISCOVERY_VERSIONS or basis.combine != "separate" or len(basis.goals) != 1:
        return group
    goal, = basis.goals
    if goal.operation != "judge" or goal.expected is not None:
        return group
    return _verdict(session, group.words, basis, goal)


async def _local_intake(
    session: FirstLookup, words: _CheckedWords, basis: NameBasis, filters: FilterScope | None, require_range: bool,
) -> GoalIntake | BoundVerdict | ProposedGroups:
    """同一批目标先核清所求。只支持一个独立判断时，不得截取混合问题中的某一项。"""
    if stop := words.check():
        return words.stopped(stop)
    for goal in basis.goals:
        focus = goal.focus.mention
        if goal.gap != "none":
            return words.stopped("clarify" if goal.gap == "ambiguous" else "unsupported", focus)
        if goal.operation == "judge" and len(basis.goals) == 1:
            return _verdict(session, words, basis, goal)
        if goal.operation != "read":
            return words.stopped("unsupported", focus)
        if measure_competitor(words, basis, focus) or _read_competitor(session, words, focus):
            return words.stopped("clarify", focus)

    # 先按完整原话独立核定目标，不能用模型选中的列、端点或候选数替代原有消歧。
    plan = _property_plan(session, words)
    if isinstance(plan, GoalIntake):
        # 未指明主键时，原问的编号可由本端声明限定。不能把短号转成全局键或退到普通筛选。
        if isinstance(words, MeasureWords) and scoped_owner(words, basis):
            return ProposedGroups(words, basis)
        if plan.reason != "unsupported" or filters is None and not require_range:
            return plan
        result = await issue_filtered(session, words, None if require_range else filters)
        if result is None:
            return plan
    else:
        if require_range and not plan.choice:
            return words.stopped("unscoped")
        result = await _issue_properties(session, words, plan)
    if result.reason != "bound":
        return result
    actual = {g.focus.mention: g for g in result.current() or ()}
    if len(actual) != len(basis.goals):
        return words.stopped("invalid_proposal")
    for expected in basis.goals:
        fact = actual.get(expected.focus.mention)
        if fact is None or DefinitionRef(*fact.attribute.ref) != expected.target:
            return words.stopped("invalid_proposal")
        support = {fact.subject.mention}
        relation = None
        if isinstance(fact, FilteredGoal):
            support.update(condition.word.mention for condition in fact.conditions)
            if fact.link:
                relation = DefinitionRef(*fact.link.link.ref)
                support.add(fact.related)
                if expected.paths and fact.link.direction != expected.paths[0].steps[0].direction:
                    return words.stopped("invalid_proposal")
        else:
            support.add(fact.reference.mention)
        if relation != expected.relation or support != {p.mention for p in expected.support}:
            return words.stopped("invalid_proposal")
    return result


async def intake_workspace_goals(
    session: FirstLookup, grant: MentionGrant, model: Callable[[MentionInput], Awaitable[object]],
    *, observed_at: datetime, confirmed: tuple[ValueMention, ...] = (), suggest: bool = False,
    filters: FilterScope | None = None, events: bool = True, require_range: bool = False,
    names: NameLoader | None = None, measures: bool = False, scope: ScopeGrant | None = None,
) -> GoalIntake | NamedEvent | KeyedVerdict | BoundVerdict | ProposedGroups:
    """共用一次提议。只授权属性时不核规则，条件许可也不能补充事件用途。"""
    if events and (type(grant.kinds) is not tuple or not all(k in grant.kinds for k in ("function", "linkType"))):
        return GoalIntake("not_authorized", grant.task.question, observed_at, confirmed)
    basis = None
    if names is not None:
        # 离线回放只获准提出澄清。新版同一批原词先独立核对确指，不向旧提词端口补发。
        live = type(names) in (VisibleNames, LocalGoals, MeasureGoals, PathGoals, DiscoveryGoals)
        if confirmed or not isinstance(session, FirstLookup) or not live and not (events and suggest):
            return GoalIntake("not_authorized", grant.task.question, observed_at, confirmed)
        result = await proposed_words(session, grant, observed_at, load=names)
        if isinstance(result, GoalIntake):
            return result
        words, basis = result
        if type(names) in (PathGoals, DiscoveryGoals) and not basis.single_step:
            # 保留全部路径和组合方式。旧核验器不能拆出其中一个原值或把比较当作核量。
            return ProposedGroups(words, basis)
        if isinstance(words, MeasureWords) and len(basis.goals) == 1:
            goal, = basis.goals
            if goal.operation == "measure" and goal.gap == "none" and (measures or basis.version in DISCOVERY_VERSIONS):
                return ProposedGroups(words, basis)
            # 先按读操作和原目标列确定来源。没有当前许可时不能降到不带快照的老读法。
            if scope and (owner := value_owner(words, basis)) and scope.snapshot_for(owner.ref):
                return ProposedGroups(words, basis)
        if type(names) in (LocalGoals, MeasureGoals, PathGoals, DiscoveryGoals):
            return await _local_intake(session, words, basis, filters, require_range)
        if not live:
            return await _proposed_event(session, grant, words, basis)
    else:
        words = await _checked_words(session, grant, model, observed_at=observed_at, confirmed=confirmed)
        if isinstance(words, GoalIntake):
            return words
    properties = _property_plan(session, words)
    if events and (direct := _keyed_verdict(session, words)) is not None:
        if not isinstance(properties, GoalIntake):
            return words.stopped("clarify")
        return direct
    event = None
    if events:
        event = _event_plan(
            session, words, basis is None and suggest is True and isinstance(properties, GoalIntake),
            version="mention-proposals.v4" if basis else "mention-proposals.v3",
        )
    if isinstance(event, _EventPlan):
        if not isinstance(properties, GoalIntake):
            return words.stopped("clarify", event.batch.focus.mention)
        return await _issue_event(session, grant, words, event)
    # 只对没有形成按键或规则计划的原词核对等值限定，不因已选读法缺少详情或资格改查范围。
    weak = (
        basis is not None and events and suggest is True
        and isinstance(properties, GoalIntake) and properties.reason in ("unsupported", "no_match")
        and (event is None or event.reason == "no_match")
    )
    if (
        (filters is not None or require_range) and isinstance(properties, GoalIntake) and properties.reason == "unsupported"
        and (event is None or event.reason == "unsupported")
    ):
        before = session.access.requests
        if result := await issue_filtered(session, words, None if require_range else filters):
            # 仅当目录里没有形成等值读取且未尝试取证，才可继续看同一批口语候选。
            if not weak or result.reason != "unsupported" or session.access.requests != before:
                return result
    if weak:
        return await _proposed_event(session, grant, words, basis)
    if isinstance(properties, GoalIntake) or event and event.reason == "clarify":
        return event or properties
    # 到这里才排除了竞争的判断。缺少范围能力不能用来替用户决定问题含义。
    if require_range and not properties.choice:
        return words.stopped("unscoped")
    return await _issue_properties(session, words, properties)


async def recheck_workspace_goals(
    session: FirstLookup, grant: MentionGrant, candidate: MeaningCandidate,
    *, observed_at: datetime, confirmed: tuple[ValueMention, ...] = (),
) -> GoalIntake | NamedEvent:
    """接受后只核准原候选。新增竞争、变为确指或失去原有依据时都不改走其他读取。"""
    task, access = grant.task, session.access
    if type(grant.kinds) is not tuple or not all(k in grant.kinds for k in ("function", "linkType")):
        return GoalIntake("not_authorized", task.question, observed_at, confirmed)
    if (
        type(candidate) is not MeaningCandidate or candidate.task_id != task.task_id
        or candidate.revision != task.revision or candidate.authorization != task.authorization
        or candidate.application != access._application or candidate.ontology != access._ontology
        or candidate.question != task.question or candidate.observed_at != observed_at
        or candidate.confirmed != confirmed or candidate.trial is not session.allow_trial
    ):
        return GoalIntake("stale", task.question, observed_at, confirmed)
    if candidate.names is not None:
        checked = await proposed_words(session, grant, observed_at, retained=candidate.names)
        if isinstance(checked, GoalIntake):
            return checked
        result = await _proposed_event(session, grant, *checked)
        if isinstance(result, NamedEvent) and result.candidate != candidate:
            return GoalIntake("stale", task.question, observed_at, confirmed)
        return result
    words = await _checked_words(
        session, grant, None, observed_at=observed_at, confirmed=confirmed, retained=candidate.terms,
    )
    if isinstance(words, GoalIntake):
        return words
    if candidate.release != access.release or candidate.zone != access.time_zone:
        return words.stopped("stale")
    if not isinstance(_property_plan(session, words), GoalIntake):
        return words.stopped("stale")
    event = _event_plan(session, words, True)
    if not isinstance(event, _EventPlan) or event.sources != candidate.sources or not event.sources:
        return words.stopped("stale")
    result = await _issue_event(session, grant, words, event)
    if isinstance(result, NamedEvent) and result.candidate != candidate:
        return words.stopped("stale")
    return result
