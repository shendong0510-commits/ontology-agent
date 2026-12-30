"""让原值、核量、关联判断和补读按实际键沿同一只读图推进。派发共用签名、额度和清单核对。"""

from collections.abc import Callable
from dataclasses import dataclass
from secrets import token_urlsafe

from ontology_agent.adapters.platform import (
    Condition, DefinitionDetail, LinkStep, ObjectType, call_related_verdict, call_row_verdicts, query_objects,
)
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import EventPlantScope
from ontology_agent.domain.property_reads import PropertyOption, PropertyRequest, PropertyView
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .batch_plan import BatchPlan
from .batch_reads import BatchReads
from .composed_plan import ComposedPlan
from .first_lookup import FirstLookup
from .gap_plan import GapPlan
from .gap_reads import GapReads
from .measure_lookup import check_pages, check_parents, detail_keys, key, locate, rows, unique
from .measure_plan import MeasurePlan
from .object_plan import ObjectPlan
from .object_values import candidates, global_target, selection
from .path_comparison import PathIndex
from .path_plan import PathPlan
from .published_event import EventIntent
from .row_filter import FilterReads
from .row_filter_plan import FilterPlan
from .row_plan import RowPlan
from .row_reads import RowReads
from .scoped_empty import ScopedEmptyRead
from .scoped_value import ScopedValue
from .snapshot_time import SnapshotBinding
from .successor_plan import SuccessorPlan
from .successor_reads import Invocation, Successors


@dataclass(frozen=True)
class _Read:
    """只有图内保留实际参数。外部选择只可引用本轮生成的一项动作。"""

    start: ObjectType
    select: tuple[DefinitionDetail, ...]
    # 独立的范围定位可省略 keys，包括按声明核实当日短号。空集合不能改成全范围。
    keys: tuple[str | int, ...] | None = None
    around: LinkStep | None = None
    where: tuple[Condition, ...] | None = None


class GroupReads:
    """动作只由当前证据缺口生成。失败后不换清单、不补调模型、不改用另一条声明。"""

    def __init__(
        self, session: FirstLookup, plan: MeasurePlan | ObjectPlan | PathPlan | BatchPlan | SuccessorPlan | ScopedValue | RowPlan,
        intent: EventIntent, check: Callable[[], str | None],
        groups: int, max_pages: int, history: int, binding: SnapshotBinding | None,
        *, composition: ComposedPlan | None = None, follow: GapPlan | None = None,
        context_allowed: Callable[[ObjectType, LinkStep], bool],
    ):
        self.session, self.plan, self.intent, self.check = session, plan, intent, check
        self.pages, self.remaining_rows, self.history = max_pages, intent.max_rows, history
        self.groups = groups
        self.index = PathIndex(plan, intent) if isinstance(plan, PathPlan) else None
        self.batch = BatchReads(session, plan, intent) if isinstance(plan, BatchPlan) else None
        self.successors = (Successors(plan, intent, extra_allowed=lambda read: context_allowed(read.start, read.link))
                           if isinstance(plan, SuccessorPlan) else None)
        self.composition = composition
        self.follow = GapReads(follow, check, context_allowed) if follow else None
        self.values = composition.resource if composition else plan if isinstance(plan, ObjectPlan) else None
        self.records = None
        if isinstance(plan, FilterPlan):
            self.records = FilterReads(plan, intent)
        elif isinstance(plan, RowPlan):
            # 快照仍走原来的签发和回看。普通范围则按每跳的实键推导下一组。
            self.values = plan.snapshot
            self.records = None if self.values else RowReads(plan, intent)
        self.shared_pages = bool(self.index or self.batch or self.successors or isinstance(plan, RowPlan))
        self.value_gap = None
        self.binding, self.proof = binding, None
        self.signature = dict(session.access.catalog)["query_objects"]
        self.function = dict(session.access.catalog).get("call_function")
        self.checked = tuple((DefinitionRef(*d.ref), d.request_id) for d in session.details.values())
        self.received = {}
        self.attempted = set()
        self.snapshot = self.stop = self.selected = self.parents = self.candidates = None
        self.ref = token_urlsafe(12)

    def _next(self) -> _Read | ScopedEmptyRead | Invocation | None:
        """先核清全部候选再发主键。明细和上级读取不下推资格条件，保留未计入的原始事实。"""
        plan = self.plan
        if self.records:
            if isinstance(self.records, FilterReads) and (keys := self.records.pending_keys):
                return Invocation(keys)
            return _Read(*self.records.due) if self.records.due else None
        if self.successors:
            due = self.successors.due
            return _Read(*due) if isinstance(due, tuple) else due
        if self.batch:
            if self.batch.due:
                return _Read(*self.batch.due)
            capacity = min(self.pages, self.history // 2, self.remaining_rows, self.session.access.remaining,
                           self.session.view.reads_left - len(self.attempted))
            # 有多项差额也只访问一次快照。不能建立共同身份时，保留独立核量，不派发依赖读取。
            if self.composition and not self.value_gap:
                location = self.batch.location
                expected = self.composition.expected
                if expected and expected.check(location.found)[1]:
                    self.value_gap = "groups"
                elif location.shared_target(self.composition.join) is None:
                    self.value_gap = "identity" if self.batch.location.found else "empty"
                elif capacity < self._value_groups():
                    self.value_gap = "budget"
            # 合查两端可用时为其保留名额。剩下的额度只给有资格补证的未决键。
            if self.batch.work and (pending := self.batch.work.reads):
                if capacity > self._value_groups():
                    return pending[0]
                self.batch.unchecked.update(r.key for r in pending)
            # 快照核实完毕或已有具体缺口，再用余量跟进。两者只借用主项实键，不复用对方的结果。
            if self.follow and self.batch.work and not self._value_groups():
                due = self.follow.next(self.batch, capacity)
                return _Read(*due) if isinstance(due, tuple) else due
            if not self.values or self.value_gap:
                return None
        if self.index:
            return _Read(*self.index.due) if self.index.due else None
        if isinstance(plan, ScopedValue):
            # 一次范围读取取齐编号、目标和必要单位。末段唯一性只能在收齐末页后判定。
            return None if self.received else _Read(plan.owner, plan.select, where=plan.where)
        if self.values:
            plan = self.values
            if "lookup" not in self.received:
                return _Read(plan.owner, self.plan.select if isinstance(self.plan, RowPlan) else selection(plan))
            if plan.link and self.candidates and "names" not in self.received:
                return _Read(plan.owner, (plan.upstream.column,), tuple(self.candidates), plan.link)
            return None
        rule = plan.rule
        if "lookup" not in self.received:
            return _Read(rule.subject, plan.lookup_select, where=plan.where)
        if self.selected is None:
            return _Read(rule.subject, (plan.upstream.column,), tuple(self.candidates), plan.link, plan.where)
        if "subject" not in self.received:
            return _Read(rule.subject, plan.subject_select, (self.selected.key,))
        if "details" not in self.received:
            return _Read(rule.subject, plan.detail_select, (self.selected.key,), rule.detail_link)
        if self.parents and "parents" not in self.received:
            return _Read(rule.detail_link.target, plan.parent_select, tuple(self.parents), rule.parent_link)
        return None

    def _value_groups(self) -> int:
        if not self.values or self.value_gap:
            return 0
        if not self.proof:
            return 1 + int(self.values.link is not None)
        return int(bool(self.values.link and self.candidates and "names" not in self.received))

    def _required(self) -> int:
        if self.follow and self.follow.due:
            return 1
        if self.successors:
            return max(1, self.successors.required)
        if self.index:
            return len(self.index.pending)
        if self.values and (not self.batch or not self.batch.due):
            return self._value_groups()
        return self.groups - len(self.received)

    def current(self) -> PropertyView:
        """一组一个读名额。每个后续组至少预留一次 SDK、一个历史回执和一页重读。"""
        task, access = self.session.view, self.session.access
        self.stop = self.stop or self.check()
        signatures = dict(access.catalog)
        if access.data_snapshot != self.snapshot or signatures.get("query_objects") != self.signature:
            self.stop = self.stop or "stale"
        if (self.successors or isinstance(self.plan, FilterPlan)) and signatures.get("call_function") != self.function:
            self.stop = self.stop or "stale"
        reads = task.reads_left - len(self.attempted)
        action = None if self.stop else self._next()
        if action and not isinstance(action, ScopedEmptyRead):
            required = self._required()
            if (
                min(reads, access.remaining, self.remaining_rows, self.history // 2) < required
                or self.shared_pages and self.pages < required
                or isinstance(action, Invocation) and self.remaining_rows < len(action.keys)
            ):
                if self.successors and not self.successors.required:
                    # 额外关联不影响已核实的判断，不能因其额度不足撤下主项。
                    while self.successors.due:
                        self.successors.skip("budget")
                    action = None
                else:
                    self.stop = "budget"
        calling = isinstance(action, Invocation)
        description = "核实所需记录"
        if calling and isinstance(self.plan, FilterPlan):
            name = self.plan.owner.detail.definition["name"]
            rule = self.plan.rule.function.definition["name"]
            description = f"按“{rule}”核实 {len(action.keys)} 条{name}记录"
        elif calling:
            description = f"核实 {len(action.keys)} 笔记录的“{self.plan.label}”"
        elif isinstance(self.plan, RowPlan) and action:
            obj = action.around.target if action.around else action.start
            names = [c.definition["name"] for c in action.select if DefinitionRef(*c.ref) in self.plan.display]
            description = f"核实{obj.detail.definition['name']}" + ("的" + "、".join(names) if names else "的关联记录")
        elif self.follow and self.follow.due and action:
            if isinstance(action, ScopedEmptyRead):
                description = "核实是否没有关联记录"
            else:
                description = f"查询有缺口记录关联的{action.around.target.detail.definition['name']}"
        elif self.successors and action:
            obj = action.around.target if action.around else action.start
            description = f"查询{obj.detail.definition['name']}"
        option = PropertyOption(self.ref, self.plan.label, description, self.checked)
        done = not self.stop and action is None
        return PropertyView(
            f"{task.revision}/{len(self.attempted)}", task.question, self.intent.as_of, self.snapshot,
            self.function if calling else self.signature, reads, access.remaining, frozenset(self.attempted),
            (option,) if action and not self.stop else (), (self.ref,) if done else (), () if done else (self.ref,),
            self.stop,
        )

    def _accept(self, group: QueryGroup) -> str | int:
        """签发后续读取之前先检查上一步的键、范围与清单。按键再读不能替换定位时的原值。"""
        plan = self.plan
        if self.records:
            self.records.accept(group)
            return len(self.received)
        if self.successors:
            self.successors.accept(group)
            return len(self.received)
        if self.batch and self.batch.due:
            self.batch.accept(group)
            return len(self.received)
        if self.index:
            self.index.accept(group)
            return len(self.received)
        if isinstance(plan, ScopedValue):
            return "lookup"
        if self.values:
            if group.around:
                return "names"
            self.candidates = candidates(self.values, group)
            return "lookup"
        check_pages(group, self.intent, names=group.around is not None and group.around is plan.link)
        if "lookup" not in self.received:
            self.candidates = locate(plan, group)
            if not plan.link:
                self.selected = unique(plan, self.candidates, None)
            return "lookup"
        if self.selected is None:
            self.selected = unique(plan, self.candidates, group)
            return "names"
        if "subject" not in self.received:
            actual = tuple(rows(group))
            if (
                len(actual) != 1 or key(group.start, actual[0]["key"]) != self.selected.key
                or actual[0]["properties"] != self.selected.properties
            ):
                raise QuantityGap("origin_changed")
            return "subject"
        if "details" not in self.received:
            self.parents = detail_keys(plan, self.selected, group)
            return "details"
        check_parents(self.parents, group)
        return "parents"

    async def adispatch(self, request: PropertyRequest) -> bool:
        """先登记尝试再等待平台。任何一次返回后失权都不能交出下个键。"""
        if self.current().resolve(request.option_ref) != request:
            return False
        action = self._next()
        if action is None:
            # 选择和派发之间附加端可能刚失去权限，此时不能沿旧选项读行。
            return self.stop is None
        if isinstance(action, ScopedEmptyRead):
            self.attempted.add(request.option_ref)
            # E13 负责签发固定的外键和分区双等值请求。即使没有证成空集，也按实际消耗扣减。
            reserved = self._value_groups()
            result = await action.read(
                max_pages=min(self.pages - reserved, self.session.access.remaining - reserved,
                              self.history - 2 * reserved - 1),
                max_rows=self.remaining_rows - reserved,
            )
            self.stop = self.check()
            if result is not None:
                self._charge(result)
                if proof := action.confirmed:
                    if self.follow and self.follow.due:
                        self.follow.records.empty[action.key] = proof
                    else:
                        self.batch.probes.append(proof)
            elif not action.attempted:
                self.stop = self.stop or "stale"
            self.ref = token_urlsafe(12)
            return True
        if isinstance(action, Invocation):
            self.attempted.add(request.option_ref)
            await self._invoke(action)
            self.ref = token_urlsafe(12)
            return True
        snapshot = self.binding and action.start is self.values.owner
        if action.keys == () or (action.keys is None and self.received and not (self.batch and action.where or snapshot)):
            self.stop = "no_matches"
            return False
        self.attempted.add(request.option_ref)
        access = self.session.access
        reserve = self._required() - 1
        # 批量核量与比较的多项依赖共享总页限。原值和单笔核量沿用各自原有的单组页限。
        pages = self.pages - reserve if self.shared_pages else self.pages
        limits = dict(
            page_size=self.intent.page_size,
            max_pages=min(pages, access.remaining - reserve, self.history - 2 * reserve - 1),
            max_rows=self.remaining_rows - reserve,
        )
        if snapshot:
            # R16 在首组绑定分区和快照，关联必须用这次实际签发的证据，不能重新拼一份键集。
            proof = await self.binding.read(
                select=action.select, keys=action.keys, around=action.around, origin=self.proof,
                global_target=global_target(self.values), **limits,
            )
            if isinstance(proof, str):
                self.stop = self.check() or proof
                if self.stop in ("unverified", "wrong_keys", "invalid_link", "incomplete", "contract", "data_issue"):
                    self.stop = "values_link" if action.around else "values_incomplete"
                if self.composition and not self.check():
                    self.value_gap, self.stop = self.stop, None
                    if self.follow:
                        # 未签发的快照没有完整页数和行数，不再花费无法核准的余量。
                        self.follow.records.stop = self.value_gap
                    self.ref = token_urlsafe(12)
                return True
            self.proof = proof
            group = proof.groups[-1]
        else:
            result = await query_objects(
                access, action.start, select=action.select, keys=action.keys,
                around=action.around, where=action.where, **limits,
            )
            group = QueryGroup(action.start, action.keys or (), action.select, result, action.around, action.where)
        denied = self.check()
        self.stop = denied or group.result.stop
        if self.follow and self.follow.due and not denied:
            # 补查缺页、冲突或额度不足只影响相应后继。主项和此前已核实的原件仍可独立复查。
            if not group.result.stop:
                self._charge(group.result)
                try:
                    self.follow.accept(group, (*self.received.values(), *self.batch.probes))
                except QuantityGap as error:
                    self.follow.skip(str(error))
            else:
                # 未完整签发时没有可供核算的行数和页数，不再从这次委托申请其他读取。
                self.follow.skip(group.result.stop)
                self.follow.records.stop, self.stop = group.result.stop, None
            self.ref = token_urlsafe(12)
            return True
        if group.result.stop and self.successors and not self.successors.required and not denied:
            # 出错的读取没有可供回看的完整原件。保留前面核准的分支，不继续消耗不确定的页额。
            while self.successors.due:
                self.successors.skip("incomplete")
            self.stop = None
            self.ref = token_urlsafe(12)
            return True
        if not self.stop:
            self.snapshot = access.data_snapshot
            self._charge(group.result)
            try:
                stage = self._accept(group)
                self.received[stage] = group
            except QuantityGap as error:
                if snapshot and self.composition:
                    self.value_gap = str(error)
                elif self.successors and not self.successors.required and str(error) in (
                    "incomplete", "scope_mismatch", "measure_watermark",
                ):
                    # 一组补读缺页、行权不足或水位落后，不得覆盖同一清单上已经核准的其他事实。
                    self.successors.skip(str(error))
                else:
                    self.stop = str(error)
        self.ref = token_urlsafe(12)
        return True

    def _charge(self, result) -> None:
        """一个历史回执加各实际页。查到的空页同样占用页数和重读额度。"""
        self.remaining_rows -= sum(len(p.items) for p in result.pages)
        self.history -= len(result.pages) + 1
        if self.shared_pages:
            self.pages -= len(result.pages)

    async def _invoke(self, action: Invocation) -> None:
        """只对上一步签发的键调用一次规则。与查询共享页、行和回查预算。"""
        intent, plan = self.intent, self.plan
        scope = EventPlantScope(intent.plant, intent.plant_source, intent.plant_version, "plant")
        if isinstance(plan, FilterPlan):
            # 普通判断按键一次返回一页，不能拆批或对每项输出单独调用。
            result = await call_row_verdicts(
                self.session.access, plan.rule, plan.owner, action.keys,
                outputs=tuple(c.output for c in plan.conditions), as_of=intent.as_of,
                plant_scope=scope, review_cutoff=intent.review_cutoff,
            )
            if stop := self.check() or result.stop:
                self.stop = stop
                return
            self.remaining_rows -= len(action.keys)
            self.history -= 2
            self.pages -= 1
            try:
                self.records.verify(result)
                self.received["verdict"] = result
            except QuantityGap as error:
                self.stop = str(error)
            return
        result = await call_related_verdict(
            self.session.access, plan.rule, plan.collection.target, action.keys,
            dependencies=plan.related.dependencies, output=plan.related.output, duration=plan.related.duration,
            as_of=intent.as_of, time_roles=plan.time_roles, plant_scope=scope, review_cutoff=intent.review_cutoff,
            max_pages=min(self.pages, self.session.access.remaining, self.history - 1),
        )
        if stop := result.stop or self.check():
            self.stop = stop
            return
        self.remaining_rows -= len(action.keys)
        self.history -= 1 + len(result.pages)
        self.pages -= len(result.pages)
        try:
            self.successors.accept(result)
        except QuantityGap as error:
            self.stop = str(error)
