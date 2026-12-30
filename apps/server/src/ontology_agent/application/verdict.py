"""由同一只读图核实单键判断。键来自已核准的原话或完整范围命中，不能由提议提供。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from secrets import token_urlsafe

from ontology_agent.adapters.platform import (
    DefinitionDetail, ObjectType, RuleResult, VerdictResult, call_verdict, get_rule, query_objects,
)
from ontology_agent.adapters.platform._objects import key_type, key_value, property_name
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.verdict import Verdict, verify_verdict
from ontology_agent.agent.graph import build_read_graph
from ontology_agent.agent.grounding import link_ends
from ontology_agent.agent.grounding.window_rule import applies_at, time_comparisons, time_inputs
from ontology_agent.domain.event_window import EventReviewCutoff, event_instant
from ontology_agent.domain.property_reads import PropertyOption, PropertyRequest, PropertyView
from ontology_agent.domain.selection import DefinitionRef

from .bound_verdict import Background, VerdictChain, VerdictRange, approved, prepare_verdict_range, requirements
from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .goal_intake import _consistent, _primary
from .grounding import DefinitionSession, LinkCandidate
from .published_event import EventIntent
from .range_lookup import watermark_gap
from .verdict_goal import BoundVerdict
from .workspace_confirmation import Confirm, MeaningPrompt, MeaningQuestion
from .workspace_goals import KeyedVerdict


@dataclass(frozen=True, repr=False)
class VerdictProof:
    """原执行的完整依据。脱离访问时复制底稿，不保存连接、调用许可或用户凭据。"""

    as_of: str
    cutoff: EventReviewCutoff | None
    owner: ObjectType
    key: str | int
    definitions: tuple[DefinitionDetail, ...]
    policy: RuleResult
    original: VerdictResult
    verdict: Verdict
    max_bytes: int
    zone: str
    signature: str
    output: str
    chain: VerdictChain | None
    # 原始有向边供展示逐项核对，不能从“条件不成立”反推两个时刻的先后。
    comparisons: tuple[tuple[str, str, str], ...]


class _VerdictRun:
    """用实际缺口提供一个合法动作。每组先记尝试，整组通过后下一轮才能取得新键。"""

    def __init__(
        self, session: DefinitionSession, check: Callable[[], str | None], owner: ObjectType,
        key: str | int | None, policy: RuleResult, as_of: str, assess: Callable[[dict], Verdict | str],
        output: str, scope: VerdictRange | None, intent: EventIntent | None, pages: int,
    ):
        self.session, self.check, self.owner, self.key = session, check, owner, key
        self.policy, self.as_of, self.assess = policy, as_of, assess
        self.output, self.scope, self.intent = output, scope, intent
        self.pages, self.rows = pages, intent.max_rows if scope else 0
        self.signature = dict(session.access.catalog)["call_function"]
        self.checked = tuple((DefinitionRef(*d.ref), d.request_id) for d in session.details.values())
        self.ref = token_urlsafe(12)
        self.attempted = set()
        self.lookup = self.origin = self.linked = self.snapshot = None
        self.original = None
        self.verdict = None
        self.stop = None

    def current(self) -> PropertyView:
        """每次回流重核清单、发布及总额度。没有剩余额度核实完整判断时不先读半组。"""
        access, task = self.session.access, self.session.view
        groups = int(self.key is None) + int(bool(self.scope and self.scope.link and self.lookup is None))
        tool = "query_objects" if groups else "call_function"
        signatures = dict(access.catalog)
        reads = task.reads_left - len(self.attempted)
        if not self.stop:
            self.stop = self.check()
        if access.data_snapshot != self.snapshot or signatures.get("call_function") != self.signature:
            self.stop = self.stop or "stale"
        if not self.stop and self.original is None:
            if tool not in signatures:
                self.stop = "verdict_unavailable"
            elif min(reads, access.remaining) <= groups or min(self.pages, self.rows) < groups:
                self.stop = "budget"
        ref = self.ref
        label = "核实范围内的对象" if self.lookup is None else "核实所指记录"
        option = PropertyOption(ref, self.policy.rule["outputs"][self.output]["label"],
                                label if groups else "核实所选判断", self.checked)
        return PropertyView(
            f"{task.revision}/{len(self.attempted)}", task.question, self.as_of, access.data_snapshot,
            signatures.get(tool), reads, access.remaining, frozenset(self.attempted),
            () if self.stop or self.original is not None else (option,),
            (ref,) if self.verdict else (), () if self.verdict else (ref,), self.stop,
        )

    async def _objects(self) -> None:
        """只沿当前命中的键和原筛选继续。上一组未核完、空组或多笔都不能进入函数。"""
        access, plan = self.session.access, self.scope
        origin = self.lookup is None
        reserve = int(origin and plan.link is not None)
        result = await query_objects(
            access, plan.query.object_type, where=plan.query.where,
            keys=None if origin else (self.origin,), around=None if origin else plan.link,
            select=plan.query.select if origin else (*dict(plan.inputs).values(), *plan.extras),
            max_pages=min(self.pages, access.remaining - 1) - reserve, max_rows=self.rows - reserve,
            page_size=self.intent.page_size,
        )
        self.stop = result.stop or self.check()
        if self.stop:
            return
        self.snapshot = access.data_snapshot
        self.pages -= len(result.pages)
        self.rows -= sum(len(p.items) for p in result.pages)
        if origin:
            self.lookup = result
            self.origin, self.stop = plan.locate(result)
            if not plan.link:
                self.key = self.origin
        else:
            self.linked = result
            self.key, self.stop = plan.endpoint(self.origin, result)
        self.ref = token_urlsafe(12)

    async def adispatch(self, request: PropertyRequest) -> bool:
        """请求只能带图刚核准的引用。实参只取本次原件和已授权观察时点。"""
        if self.current().resolve(request.option_ref) != request:
            return False
        self.attempted.add(request.option_ref)
        if self.key is None:
            await self._objects()
            return True
        self.original = await call_verdict(
            self.session.access, self.policy, self.owner, self.key, {self.policy.rule["appliesAt"]: self.as_of},
            output=self.output,
        )
        self.snapshot = self.session.access.data_snapshot
        self.stop = self.original.stop or self.check()
        if not self.stop:
            result = self.assess(self.original.body)
            if isinstance(result, Verdict):
                # 同一清单内，判断取用的原值必须与实际关联行一致。允许时区字形不同。
                if self.linked:
                    row, = (row for page in self.linked.pages for row in page.items)
                    inputs = self.original.body["items"][0]["inputs"]
                    if any(
                        event_instant(row["properties"][field.ref.ref.partition(".")[2]]) != event_instant(inputs[name]["value"])
                        for name, field in self.scope.inputs
                    ):
                        self.stop = "verdict_mismatch"
                        return True
                self.verdict = result
            else:
                self.stop = result
        return True


async def run_verdict(
    session: DefinitionSession, goal: KeyedVerdict | BoundVerdict, as_of: str, cutoff: EventReviewCutoff | None,
    allowed: Callable[[], bool], *, intent: EventIntent | None, max_pages: int, history_limit: int,
    reader: DeliveryAccess, background: Background | None,
    pending: MeaningQuestion | None = None, confirm: Confirm | None = None, begin: Callable[[], bool] | None = None,
) -> VerdictProof | MeaningQuestion | str:
    """在同一完整目录内合批取齐范围、类型和函数定义。先核表达式和全部资格，再让图按需取数。"""
    access, words = session.access, goal.words
    header, observed = words.rows[goal.function], words.intake.observed_at
    originals = {}
    scope = None
    choice = goal.choice if isinstance(goal, BoundVerdict) else None
    if pending and (not choice or not confirm or pending.candidate != choice.proposal):
        return "meaning_changed"

    def check() -> str | None:
        if allowed() is not True or pending and not pending.approved(confirm):
            return "not_authorized"
        if scope and any(
            not approved(background, reader, DefinitionRef(*d.ref), d.definition["role"], "read")
            for d in scope.extras
        ):
            return "not_authorized"
        return words.check() or _consistent(session, words.rows, originals)

    if stop := check():
        return stop
    if not {"get_rule", "call_function"} <= dict(access.catalog).keys():
        return "verdict_unavailable"
    if (
        header.get("implementation") != {"kind": "expression"} or applies_at(header, observed) is not True
        or not (columns := time_inputs(header))
    ):
        return "verdict_unsupported"
    props = {ref.ref: ref for ref in words.rows if ref.kind == "property"}
    if not set(columns.values()) <= props.keys():
        return "workspace_definitions"
    primary = _primary(words.rows[goal.owner], props)
    if not primary or not words.rows[goal.owner].get("name") or not words.rows[primary].get("name"):
        return "workspace_definitions"
    required = {goal.owner, primary, goal.function, *(props[name] for name in columns.values())}
    output = prepared = None
    if isinstance(goal, BoundVerdict):
        output = goal.output.key
        groups = 1 + int(goal.relation is not None)
        if (
            type(intent) is not EventIntent or intent.error() or intent.as_of != as_of
            or intent.review_cutoff != cutoff or not isinstance(session, FirstLookup)
        ):
            return "missing_scope"
        if "query_objects" not in dict(access.catalog):
            return "verdict_unavailable"
        if type(history_limit) is not int:
            return "budget"
        # 每组回看还有一张回执，单键判断另需两次请求。未留足核实整条链的预算就不读。
        max_pages = min(max_pages, intent.max_pages, history_limit - groups - 2)
        if min(max_pages, intent.max_rows) < groups or session.view.reads_left <= groups:
            return "budget"
        if choice:
            if not confirm:
                return "origin_ambiguous"
            # 先为全部竞争路径保留必需的定义额度，再决定是否还有余量带上背景列。
            for alternative in choice.alternatives:
                required.update(alternative)
        prepared = requirements(session, goal, intent, required, props, reader, background)
        if isinstance(prepared, str):
            return prepared
    elif goal.primary is not primary:
        return "stale"
    if stop := check():
        return stop
    if stop := await session.verify(tuple(ref for ref in words.rows if ref in required)):
        return stop
    originals.update(session.details)
    if stop := check():
        return stop
    owner = ObjectType(originals[goal.owner], originals[primary])
    function = originals[goal.function]
    fields = {}
    try:
        kind = key_type(access, owner)
        if choice:
            if not function.definition.get("name"):
                return "workspace_definitions"
            for start, link, pk in ((goal.start, goal.relation, prepared[1]), *choice.alternatives):
                key_type(access, ObjectType(originals[start], originals[pk]))
                if not {start, goal.owner} <= set(originals[link].requires):
                    return "workspace_definitions"
                detail = originals[link]
                ends = link_ends(detail.definition, start.ref, goal.owner.ref, None)
                if not ends or session.check_outgoing(LinkCandidate(start, goal.owner, link, *ends[0], detail.request_id)):
                    return "origin_relation"
        key = None if prepared else key_value(kind, goal.reference.text)
        if (not prepared and key is None) or goal.owner not in function.requires:
            return "workspace_conditions"
        for name, column in columns.items():
            detail = originals[props[column]]
            property_name(access, owner, detail)
            doc = detail.definition
            role = doc.get("role")
            if (
                detail.ref not in function.requires or doc.get("baseType") != "timestamp"
                or role not in ("actualTime", "plannedTime", "deadline") or not doc.get("name", "").strip()
            ):
                return "verdict_unsupported"
            # 有显式计划配对时，它也须是本对象上已核实的依赖，不能借另一对象的时间解释实际值。
            if "plannedTimeOf" in doc:
                planned = props.get(doc["plannedTimeOf"])
                if (
                    role != "actualTime" or planned not in detail.requires
                    or originals[planned].definition.get("role") != "plannedTime"
                    or originals[planned].definition.get("baseType") != "timestamp"
                ):
                    return "workspace_definitions"
                property_name(access, owner, originals[planned])
            fields[name] = doc["name"], role
    except ReadFailure as error:
        return error.stop
    if access.remaining < 2:
        return "budget"
    policy = await get_rule(access, function)
    if stop := policy.stop or check():
        return stop
    comparisons = time_comparisons(policy.rule, columns, output=output)
    if not comparisons:
        return "verdict_unsupported"
    if prepared:
        used = {name for left, right, _ in comparisons for name in (left, right)}
        dependencies = {name: originals[props[col]] for name, col in columns.items() if name in used}
        try:
            scope = prepare_verdict_range(session, goal, prepared, owner, dependencies)
        except ReadFailure as error:
            return error.stop
        if isinstance(scope, str):
            return scope
    else:
        output, = policy.rule["outputs"]

    if choice:
        # 此时规则、实际输出、适用时间和完整范围均已核实。确认前不实例化读图，不保存连接和旧授权。
        prompt = MeaningPrompt(
            originals[goal.start].definition["name"], goal.reference.text,
            choice.proposal.goals[0].focus.mention.text, owner.detail.definition["name"],
            function.definition["name"], scope.query.spec.day.value, intent.plant, words.intake.question,
            tuple(DefinitionRef(*r) for r in sorted(originals) if originals[r] not in scope.extras), goal.output,
        )
        signature = (
            goal.start, goal.relation, choice.alternatives, policy.rule,
            {r: (d.definition, frozenset(d.requires)) for r, d in originals.items()},
        )
        if not pending:
            if access.remaining < access.requests + groups + 1:
                return "budget"
            item = MeaningQuestion(
                reader, prompt, choice.proposal, (signature, max_pages), intent, access.remaining, session.view.reads_left,
            )
            if not item.approved(confirm):
                return "not_authorized"
            return check() or item
        if (
            pending.prompt != prompt or not same_record(pending.basis[0], signature)
            or max_pages > pending.basis[1] or check() or not begin or not begin()
        ):
            return "meaning_changed"

    def assess(body: dict) -> Verdict | str:
        if body["dataSnapshot"] != access.data_snapshot or body["release"] != access.release:
            return "stale"
        if scope and body["rowScope"] != [{"objectType": owner.name, "rows": "plants", "plants": [intent.plant]}]:
            return "scope_mismatch"
        if watermark_gap(body["freshness"][0], observed, cutoff):
            return "verdict_watermark"
        return verify_verdict(
            body["items"][0], observed=observed, parameter=policy.rule["appliesAt"], output=output,
            fields=fields, comparisons=comparisons,
        )

    run = _VerdictRun(session, check, owner, key, policy, as_of, assess, output, scope, intent, max_pages)
    state = await build_read_graph(run, asynchronous=True).ainvoke({})
    if stop := run.stop or check():
        return stop
    if state["status"] != "answered" or not run.verdict:
        return "verdict_mismatch"
    chain = scope.chain(run.lookup, run.origin, run.linked) if scope else None
    return deepcopy(VerdictProof(
        as_of, cutoff, owner, run.key, tuple(originals.values()), policy, run.original,
        run.verdict, session.max_bytes, access.time_zone, run.signature, output, chain, comparisons,
    ))
