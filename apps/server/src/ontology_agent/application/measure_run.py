"""同一次局部提议交给原只读图。按目标核准依赖，先合并确认仍有歧义的条件，再核验各组原件。"""

from collections.abc import Callable
from copy import deepcopy
from secrets import token_urlsafe

from ontology_agent.adapters.models.available import OPEN_VERSIONS
from ontology_agent.adapters.models.protocol import COMPLETE_VERSIONS, DISCOVERY_VERSIONS, EXECUTABLE_VERSIONS
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.graph import build_read_graph
from ontology_agent.domain.event_window import EventPlantScope, EventReviewCutoff
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import verify_anchored_quantity
from .batch_plan import prepare_batch
from .batch_reads import group_count
from .batch_review import BatchReport
from .composed_plan import prepare_composed
from .composed_review import ComposedReport
from .discovery_binding import missing_comparison
from .event_delivery import DeliveryAccess
from .fact_requests import valid_requests
from .first_lookup import FirstLookup
from .gap_plan import main_goals, prepare_gaps
from .gap_review import GapReport, auxiliary
from .goal_intake import _consistent
from .ground_claims import pending_claim
from .group_reads import GroupReads
from .group_review import GroupReport, directory_signature
from .local_names import MeasureResultRef
from .measure_plan import prepare_measure, single_measure
from .measure_review import MeasureReport
from .object_plan import ObjectPlan, ValuePolicy, prepare_values
from .object_review import ObjectReport
from .object_values import allowed, facts
from .path_comparison import branches
from .path_plan import PathPlan, PathPolicy, prepare_paths
from .path_review import PathReport
from .property_delivery import PropertyReport
from .published_event import EventIntent
from .row_filter_plan import FilterChoices, prepare_filter
from .row_plan import RowPlan, prepare_rows
from .row_review import RowReport
from .row_snapshot import prepare_row_snapshot
from .scoped_value import ScopedValue, prepare_scoped, scoped_fact, scoped_owner
from .scoped_value_review import ScopedValueReport
from .snapshot_time import bind_snapshot
from .successor_plan import SuccessorPlan, prepare_successors
from .successor_review import SuccessorReport, auxiliary_rows
from .workspace_confirmation import Confirm, MeaningQuestion, MeasurePrompt, RelatedSelection
from .workspace_goals import ProposedGroups
from .workspace_restatement import Restatement
from .workspace_scope import ScopeGrant


async def grouped_read(
    session: FirstLookup, goal: ProposedGroups, access: DeliveryAccess, as_of: str, intent: EventIntent | None,
    cutoff: EventReviewCutoff | None, allow_measure: Callable[[], bool] | None, pages: int, history: int,
    pending: MeaningQuestion | Restatement | None, confirm: Confirm | None, can_ask: bool, begin: Callable[[], bool],
    *, scope: ScopeGrant | None, policy: ValuePolicy | None, path_policy: PathPolicy | None = None,
    allow_verdict: Callable[[], bool] | None = None, selection: RelatedSelection | None = None,
) -> GroupReport | PropertyReport | MeaningQuestion:
    """等待时只保留稳定目标和原题。一次确认必须重新核准全部定义、口径和剩余读取资格。"""
    words, basis = goal.words, goal.basis
    goal_id = pending.goal_id if pending else token_urlsafe(16)
    if not valid_requests(basis):
        return PropertyReport.gap(access, as_of, "invalid_proposal", goal_id=goal_id)

    # 协议版本只约束提议能表达什么。执行资格取决于整组操作，不能用首项代替余下目标。
    operations = {g.operation for g in basis.goals}
    # 只有带期望值的判断才在集合上筛选，单个“否”也不能落入普通单笔判断。
    filtering = any(g.expected is not None for g in basis.goals)
    continuing = not filtering and (
        basis.version in DISCOVERY_VERSIONS and "judge" in operations
        and operations <= {"judge", "collect", "read", "unknown"}
        and (
            # 单笔判断已由 grouped_verdict 接走。单项判据也可能直接要求列出符合条件的对象。
            len(basis.goals) == 1 and basis.version in EXECUTABLE_VERSIONS or "collect" in operations
            or any(g.intent in ("detail", "related") for g in basis.goals)
            # 未解次问可以随单项判断进入核验。是否存在能确认的角色和记录由当前目录决定。
            or basis.version in OPEN_VERSIONS and operations == {"judge", "unknown"}
        )
    )
    comparing = operations == {"compare"} and not any(g.claims for g in basis.goals)
    values = (
        operations == {"read"} and len(basis.goals) == 1 and not basis.goals[0].claims
        and len(basis.goals[0].paths) <= 1 and all(len(p.steps) == 1 for p in basis.goals[0].paths)
    )
    direct = single_measure(basis)
    primary = main_goals(words, basis)
    follow = None
    # 基准和快照都可能是原值。显式配对只进入整组核准，差额解释仍需核对原话和用户确认。
    paired = (
        basis.version in COMPLETE_VERSIONS and operations == {"read"} and len(basis.goals) == 2
        and any(g.intent == "pair" for g in basis.goals)
    ) or (
        not values and operations in ({"read"}, {"read", "unknown"}, {"measure", "read", "unknown"})
        and any(isinstance(r, MeasureResultRef) and r.part == "difference"
                for g in basis.goals for r in g.focus.candidates)
    )
    batch = not direct and basis.version in DISCOVERY_VERSIONS and (
        "measure" in operations and operations <= {"measure", "read"} or pending_claim(basis.goals)
        or paired or primary is not None
    )
    # 只合并独立的列。已声明的量对、判断所用的集合和附属追问保留原来各自的依赖关系。
    rows = (
        not batch and basis.version in DISCOVERY_VERSIONS and basis.combine == "separate"
        and operations in ({"collect"}, {"read"})
        and all(not g.intent and not g.claims and g.target in g.focus.candidates for g in basis.goals)
        and (operations == {"collect"} or len(basis.goals) > 1 or basis.paths)
    )
    snapshots = {d["objectType"] for r, d in words.rows.items() if rows and scope and r.kind == "property"
                 and scope.snapshot_for(d["objectType"]) and any(g.target == DefinitionRef(*r) for g in basis.goals)}
    rows = rows and not (values and snapshots)
    composition = None

    def gap(reason: str) -> PropertyReport:
        if continuing or filtering:
            if filtering and reason in ("budget", "limit"):
                reason = "filter_budget"
            elif filtering and reason in ("clarify", "invalid_link"):
                reason = "filter_target"
            elif reason in ("clarify", "invalid_link", "invalid_proposal"):
                reason = "workspace_ambiguity"
            elif reason in ("unsupported", "invalid_mention", "missing_scope"):
                reason = "workspace_conditions"
            elif reason in ("contract", "incomplete", "scope_mismatch", "data_issue", "wrong_origin"):
                reason = "verdict_incomplete"
            elif reason in ("early_watermark", "unknown_watermark", "late_watermark", "pending_update",
                            "lagging", "measure_watermark"):
                reason = "verdict_watermark"
        elif comparing:
            if reason in ("clarify", "invalid_link", "invalid_proposal"):
                reason = "path_ambiguous"
            elif reason in ("invalid_time", "missing_scope", "invalid_day"):
                reason = "path_scope"
            elif reason == "unsupported":
                reason = "path_conditions"
            elif reason in ("incomplete", "unverified", "wrong_origin", "contract", "data_issue"):
                reason = "path_incomplete"
        elif values or rows:
            if reason in ("wrong_origin", "incomplete", "uncertain_measure", "measure_watermark"):
                reason = "values_incomplete"
            elif reason == "unsupported":
                reason = "workspace_conditions"
            elif reason == "clarify":
                reason = "workspace_ambiguity"
        elif batch and reason in ("incomplete", "contract", "wrong_origin", "scope_mismatch", "data_issue"):
            reason = "batch_incomplete"
        elif batch and reason in ("missing_scope", "invalid_day", "invalid_time", "invalid_range", "invalid_clock"):
            reason = "batch_scope"
        elif reason in ("invalid_condition", "invalid_parent", "invalid_measure", "invalid_link", "incomplete"):
            reason = "measure_incomplete"
        elif reason == "unsupported":
            reason = "measure_conditions"
        elif reason == "clarify":
            reason = "measure_ambiguity"
        return PropertyReport.gap(access, as_of, reason, goal_id=goal_id)

    if (
        not (comparing or values or direct or batch or continuing or filtering or rows)
        or (comparing or batch or continuing or filtering) and path_policy is None
    ):
        return PropertyReport.gap(access, as_of, "unsupported", goal_id=goal_id)
    if (
        type(intent) is not EventIntent or intent.error() or intent.as_of != as_of or intent.review_cutoff != cutoff
        or not isinstance(session, FirstLookup)
    ):
        return gap("missing_scope")
    if "query_objects" not in dict(session.access.catalog):
        return gap("unavailable")
    if continuing or filtering:
        if not allow_verdict or allow_verdict() is not True:
            return gap("not_authorized")
        if "call_function" not in dict(session.access.catalog):
            return gap("verdict_unavailable")
        prepare = prepare_filter if filtering else prepare_successors
        plan = await prepare(session, words, basis, intent, scope, access, path_policy)
    elif comparing:
        plan = await prepare_paths(session, words, basis, intent, scope, access, path_policy)
    elif rows:
        if snapshots:
            plan = await prepare_row_snapshot(session, words, basis, intent, scope, access, policy)
        else:
            plan = await prepare_rows(session, words, basis, intent, scope, access, path_policy)
    elif values and (owner := scoped_owner(words, basis)) and (not scope or scope.ordinary(owner.ref)):
        plan = await prepare_scoped(session, words, basis, owner, intent, scope, access, path_policy)
    elif values:
        if scope is None or policy is None:
            return gap("not_authorized")
        plan = await prepare_values(session, words, basis, scope, access, policy)
    else:
        if not allow_measure or allow_measure() is not True:
            return gap("not_authorized")
        if batch:
            # 口径内的基准和扣减仍读原来的明细。另一类型的快照才有独立时点与读取资格。
            snapshots = {row["objectType"] for ref, row in words.rows.items() if ref.kind == "property"
                         and scope and scope.snapshot_for(row["objectType"]) and any(
                             g.operation == "read" and g.target == DefinitionRef(*ref) for g in basis.goals)}
            offered = missing_comparison(basis.goals, basis.version)
            if primary and not snapshots and not offered:
                follow = await prepare_gaps(session, words, basis, intent, scope, access, path_policy, primary,
                                            values=policy)
                if isinstance(follow, str):
                    return gap("meaning_changed" if isinstance(pending, MeaningQuestion) else follow)
                plan = follow.batch
            elif snapshots or paired or offered:
                if scope is None or (not snapshots and not offered):
                    return gap("snapshot_required")
                if not policy:
                    return gap("not_authorized")
                composition = await prepare_composed(session, words, basis, intent, scope, access, path_policy, policy)
                if isinstance(composition, str):
                    return gap("meaning_changed" if isinstance(pending, MeaningQuestion) else composition)
                plan, follow = composition.batch, composition.follow
            else:
                plan = await prepare_batch(session, words, basis, intent, scope, access, path_policy)
        else:
            plan = await prepare_measure(session, words, basis, intent, scope=scope)
    if isinstance(plan, str):
        return gap("meaning_changed" if isinstance(pending, MeaningQuestion) else plan)

    originals = dict(session.details)
    permission = binding = None
    paths = ()
    options = plan.options if isinstance(plan, FilterChoices) else ()
    if options:
        # 用户选择前及恢复时都须能承担最费额度的方案，不能只展示恰好查得起的关系。
        paths = plan.permissions
        groups = 2 + max(len(candidate.steps) for _, candidate in options)
        if min(pages, intent.max_pages) < groups:
            return gap("budget")
    elif isinstance(plan, SuccessorPlan):
        paths = plan.permissions
        # 定位、集合、判断是三组核心原件。后续关联按命中键和剩余额度决定。
        groups = 3
        if min(pages, intent.max_pages) < groups:
            return gap("budget")
    elif isinstance(plan, RowPlan):
        paths = plan.permissions
        groups = 1 + int(filtering) + (int(plan.snapshot.link is not None) if plan.snapshot else len(plan.steps))
        if min(pages, intent.max_pages) < groups:
            return gap("budget")
    elif isinstance(plan, ScopedValue):
        paths, groups = plan.permissions, 1
        if not pages:
            return gap("budget")
    elif batch or isinstance(plan, PathPlan):
        paths = plan.permissions
        groups = group_count(plan) if batch else 1 + len(branches(plan))
        if min(pages, intent.max_pages) < groups:
            return gap("budget")
    elif isinstance(plan, ObjectPlan):
        permission = (DefinitionRef(*plan.owner.detail.ref), plan.permission)
        groups = 1 + int(plan.link is not None)
    else:
        # 本次实际涉及的类型包括定位上游、明细和上级。无关声明不参与业务过滤。
        sources = [plan.rule.subject.name]
        sources.extend(link.target.name for link in (plan.link, plan.rule.detail_link, plan.rule.parent_link) if link)
        if scope and not scope.ordinary(*sources):
            return gap("snapshot_required")
        groups = 3 + int(plan.link is not None) + int(plan.rule.parent_link is not None)

    def check() -> str | None:
        if batch or isinstance(plan, (PathPlan, SuccessorPlan, ScopedValue, RowPlan, FilterChoices)):
            if any(path_policy(access, ref) != rights for ref, rights in paths):
                return "not_authorized"
            if isinstance(plan, RowPlan) and plan.snapshot and not allowed(plan.snapshot, access, policy):
                return "not_authorized"
            if (continuing or filtering) and allow_verdict() is not True:
                return "not_authorized"
            if batch:
                if allow_measure() is not True:
                    return "not_authorized"
                if not plan.binding.current(session, plan.item) or follow and not follow.current(session):
                    return "stale"
        elif isinstance(plan, ObjectPlan):
            if not allowed(plan, access, policy):
                return "not_authorized"
        elif allow_measure() is not True:
            return "not_authorized"
        elif words.measure(basis.goals[0].target) is not plan.item:
            return "stale"
        return words.check() or _consistent(session, words.rows, originals)

    value = composition.resource if composition else plan if isinstance(plan, ObjectPlan) else None
    if isinstance(plan, RowPlan):
        value = plan.snapshot
    if follow and follow.resource:
        resource = follow.resource
        permission = (resource.role.hop.end, resource.permission)
    if value:
        # words.check 经 session.current 重核原任务冻结的整组条件和授权。
        permission = (DefinitionRef(*value.owner.detail.ref), value.permission)
        binding = bind_snapshot(
            session, scope, value.owner, value.plant, access=access,
            current=lambda a: scope if a == access and allowed(value, a, policy) and not check() else None,
        )
        if not binding:
            return gap("snapshot_required")

    if stop := check():
        return gap(stop)
    sdk = session.access
    if (
        type(history) is not int or min(history // 2, session.view.reads_left, intent.max_rows, sdk.remaining) < groups
        or not intent.max_pages
    ):
        return gap("budget")
    question = composition.question if composition else plan.question
    if question or isinstance(pending, MeaningQuestion):
        # 完整改写已用掉本任务唯一一次补答，不能把新原话当作对本次口径的确认。
        if isinstance(pending, Restatement):
            return gap("confirmation_required")
        if confirm is None or not question:
            return gap("meaning_changed")
        show = tuple(dict.fromkeys((*plan.display, *value.display))) if composition else plan.display
        prompt = MeasurePrompt(question, show, permission, paths, requires_verdict=filtering,
                               labels=tuple(label for label, _ in options))
        # 提议已冻结目录、路径和组合方式。另核对详情依赖，防止同名换列或同版换方向。
        signature = {d.ref: (d.definition, frozenset(d.requires)) for d in originals.values()}
        if filtering:
            candidates = options or (("", plan),)
            signature = (signature, sdk.time_zone, tuple((label, item.signature()) for label, item in candidates))
        elif continuing:
            # 目录摘要不含分支正文。同版替换比较方向也必须使原确认失效。
            signature = (signature, plan.rule.rule)
        if not pending:
            if not can_ask:
                return gap("not_authorized")
            if sdk.remaining < sdk.requests + groups:
                return gap("budget")
            return MeaningQuestion(
                access, prompt, basis, (signature, pages), intent, sdk.remaining, session.view.reads_left, goal_id,
            )
        if (
            not isinstance(pending, MeaningQuestion) or pending.prompt != prompt
            or pending.basis[0] != signature or pages > pending.basis[1]
            or bool(options) != (selection is not None)
            or selection is not None and (
                pending.question_id != selection.question_id
                or dict(pending.choices).get(selection.choice_id) != selection.label
                or selection.label not in prompt.labels
            )
            or not pending.approved(confirm) or check() or not begin()
        ):
            return gap("meaning_changed")
        if options:
            # 已按原题重建并核准整组，再交给原单图执行唯一选中项。不用新目录的序号解释答复。
            plan = dict(options)[selection.label]
            paths, groups = plan.permissions, 2 + len(plan.steps)

    grants = dict(paths)

    def context_allowed(start, link):
        if follow and follow.resource and link.target.detail.ref.ref == follow.resource.role.hop.end.ref:
            return (policy(access, permission[0]) == permission[1]
                    and path_policy(access, follow.resource.role.hop.start) == grants[follow.resource.role.hop.start])
        refs = (DefinitionRef(*t.detail.ref) for t in (start, link.target))
        return all(path_policy(access, ref) == grants[ref] for ref in refs)

    if continuing and plan.supplements:
        # 仅用于关联补读的展示权失效不撤销已核主判断。规则参与类型仍由 check 全程核权。
        paths = tuple((r, p) for r, p in paths if r.ref in plan.related.types)
    elif follow and (follow.reads or follow.extra):
        # 只有确认完成后才按分支独立核权。与主项共用的类型仍要贯穿整次核量。
        ends = {read.role.hop.end for read in follow.reads}
        if follow.extra:
            ends.add(DefinitionRef(*follow.extra.target.detail.ref))
        common = {limit.link.target.name for limit in plan.upstream} | {
            r.ref for r in plan.item.requires if r.kind == "objectType"
        }
        paths = tuple((r, p) for r, p in paths if r not in ends or r.ref in common)

    run = GroupReads(session, plan, intent, check, groups, min(pages, intent.max_pages), history, binding,
                     composition=composition, follow=follow, context_allowed=context_allowed)
    # 补证组数取决于实际未决键，最多使用仍可派发且可回查的读取额度。
    limit = min(run.pages, session.view.reads_left, sdk.remaining, history // 2) if batch or continuing else groups
    state = await build_read_graph(run, asynchronous=True).ainvoke({}, {"recursion_limit": 2 * limit + 3})
    if stop := run.stop or check():
        return gap(stop)
    if state["status"] != "answered":
        if continuing or filtering:
            return gap("verdict_incomplete")
        if comparing:
            return gap("path_incomplete")
        return gap("values_incomplete" if values or rows else "measure_incomplete")
    header = (
        access, goal_id, pending is not None, session.max_bytes, sdk.time_zone, tuple(originals.values()),
        words.measures, directory_signature(words.rows),
    )
    if continuing:
        return deepcopy(SuccessorReport(
            *header, plan, intent, run.successors.groups, run.successors.skipped, auxiliary_rows(plan, words.rows),
        ))
    if isinstance(plan, RowPlan):
        try:
            return RowReport.issue(header, plan, intent, run.records, run.proof)
        except QuantityGap as error:
            return gap(str(error))
    if batch:
        process = run.batch
        ids = tuple(token_urlsafe(16) for _ in range(max(1, len(process.location.found))))
        record = process.work.record() if process.work else None
        # 主批按实际顺序编号。快照原件单独由 SnapshotEvidence 保存，不得重复预扣其回查额度。
        groups = tuple(g for stage, g in run.received.items() if isinstance(stage, int)) + tuple(process.probes)
        arguments = deepcopy((
            *header, plan, intent, process.plant, groups,
            len(process.location.groups), record, ids, frozenset(process.unchecked),
        ))
        extra = auxiliary(follow, words.rows) if follow else {}
        if composition:
            # 独立快照失去列权时撤回快照和覆盖判断。共同上游、名称列仍是定位的必要前提。
            extra.update({r: row for r, row in words.rows.items()
                          if r in (value.owner.detail.ref, value.link.link.ref)
                          or r.kind == "property" and row["objectType"] == value.owner.name})
        attachments = deepcopy(dict(follow=follow, records=run.follow.records if follow else None, auxiliary=extra))
        if composition:
            return ComposedReport(*arguments, composition.join, deepcopy(value), run.proof, run.value_gap,
                                  composition.expected, **attachments)
        if follow:
            return GapReport(*arguments, **attachments)
        return BatchReport(*arguments)
    if isinstance(plan, PathPlan):
        # 每个起点都保留自己的引用。实际组来自本次图内派发，不能重新拼出另一批对象。
        ids = tuple(token_urlsafe(16) for _ in range(max(1, len(run.index.maps[0]))))
        return deepcopy(PathReport(*header, plan, intent, tuple(run.index.groups), ids, run.index.outcomes()))
    if isinstance(plan, ScopedValue):
        group = run.received["lookup"]
        try:
            fact = scoped_fact(plan, intent, group)
        except QuantityGap as error:
            return gap(str(error))
        return deepcopy(ScopedValueReport(*header, plan, intent, group, fact))
    if isinstance(plan, ObjectPlan):
        try:
            verified = facts(plan, run.proof.groups)
        except QuantityGap as error:
            return gap(str(error))
        # 空集也是整组原件支持的陈述。每条引用各自签发，查看仍统一核验共同依赖。
        ids = tuple(token_urlsafe(16) for _ in range(max(1, len(verified))))
        return ObjectReport(*deepcopy(header), deepcopy(plan), run.proof, verified, ids)
    groups_read = run.received
    calculation = verify_anchored_quantity(
        session, plan.rule, run.selected.key, as_of=as_of, subject=groups_read["subject"],
        details=groups_read["details"], parents=groups_read.get("parents"), review_cutoff=cutoff,
        plant_scope=EventPlantScope(intent.plant, intent.plant_source, intent.plant_version, "plant"),
    )
    if stop := check():
        return gap(stop)
    if calculation.total is None or calculation.baseline is None or calculation.unit != calculation.baseline_unit:
        return gap("measure_incomplete")
    return deepcopy(MeasureReport(*header, plan, run.selected, groups_read, calculation))
