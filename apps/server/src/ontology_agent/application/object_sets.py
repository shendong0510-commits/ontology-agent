"""在一次只读任务内签发对象集。每一跳只使用前一组核实的实键，保留原始请求、页组及来路。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace

from ontology_agent.adapters.platform import (
    CatalogRef, Condition, DefinitionDetail, LinkStep, ObjectType, query_objects,
)
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .definition_checks import consistent_definitions
from .event_delivery import DeliveryAccess
from .fact_paths import directed_steps
from .first_lookup import FirstLookup
from .gap_reads import linked
from .measure_binding import step
from .measure_lookup import check_pages, key
from .object_plan import ValueAccess, ValuePolicy
from .path_plan import PathPolicy
from .post_filter import (
    FilterBinding, Key, PostFilter, SetRow, UnknownRow, direct_rows, linked_rows, partition, verified_filters,
)
from .published_event import EventIntent
from .read_diagnostics import read_group
from .set_filters import SetFilter
from .set_scope import ColumnPolicy, SetPermit, SetPlan, plan_set
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class ObjectSet:
    """仅服务端持有的核实结果。展示只使用核准的列，不能把平台键或整组原件作为模型上下文。"""

    owner: ObjectType
    columns: tuple[DefinitionDetail, ...]
    rows: tuple[SetRow, ...]
    groups: tuple[QueryGroup, ...]
    parent: ObjectSet | None
    via: LinkStep | None
    display: tuple[DefinitionDetail, ...]
    where: tuple[SetFilter, ...]
    conditions: tuple[Condition, ...]
    gaps: tuple[tuple[Key, str], ...]
    permits_used: tuple[SetPermit, ...]
    post_filters: tuple[PostFilter, ...] = ()
    subset_keys: tuple[Key, ...] | None = None
    filter_plans: tuple[FilterBinding, ...] = ()

    @property
    def keys(self) -> tuple[Key, ...]:
        return tuple(row.key for row in self.rows)

    @property
    def label(self) -> str:
        return self.owner.detail.definition["name"]

    @property
    def unlinked(self) -> tuple[Key, ...]:
        return tuple(k for k, _ in self.gaps)

    @property
    def unknown(self) -> tuple[UnknownRow, ...]:
        """本层各次筛选的未决记录。后续只查命中键，不能因原行未再出现而抹掉缺口。"""
        return tuple(row for step in self.post_filters for row in step.unknown)

    @property
    def unknown_keys(self) -> tuple[Key, ...]:
        return tuple(row.key for row in self.unknown)

    @property
    def has_unknown(self) -> bool:
        """后续某层没有命中，也不能消除沿途未能核实的记录。"""
        return any(step.unknown for step in self.post_filters) or bool(self.parent and self.parent.has_unknown)

    def restrict(self, keys: tuple[Key, ...]) -> ObjectSet:
        """按原序缩小已命中的范围。供签发与回看共用，调用方负责核实该选择的来源。"""
        if type(keys) is not tuple or any(type(k) not in (str, int) for k in keys) or not set(keys) <= set(self.keys):
            raise QuantityGap("wrong_keys")
        wanted = set(keys)
        if len(wanted) == len(self.rows):
            return self
        kept = tuple(r for r in self.rows if r.key in wanted)
        return replace(self, rows=kept, subset_keys=tuple(r.key for r in kept))

    def permits(
        self, access: DeliveryAccess, scope: ScopeGrant, path_policy: PathPolicy | None,
        value_policy: ValuePolicy | None, allow_column: ColumnPolicy | None = None,
    ) -> bool:
        """回看必须提供当前授权。只复查这条依赖链，其他探索分支不参与。"""
        return bool(self.permits_used) and all(
            p.permits(access, scope, path_policy, value_policy, allow_column) for p in self.permits_used
        )

    def ancestors(self, ancestor: ObjectSet) -> dict[Key, tuple[Key, ...]]:
        """从每个终点实键反查指定上游。分支独立查到同类型同键，不代表两组有来源关系。"""
        current = self
        result = {k: (k,) for k in self.keys}
        while current:
            if (
                current.owner == ancestor.owner and current.parent is ancestor.parent and ancestor.groups
                and len(current.groups) >= len(ancestor.groups)
                and all(a is b for a, b in zip(current.groups, ancestor.groups))
                and set(current.keys) <= set(ancestor.keys)
            ):
                return result
            parents = {row.key: row.origins for row in current.rows}
            result = {
                end: tuple(dict.fromkeys(k for via in origins for k in parents[via]))
                for end, origins in result.items()
            }
            current = current.parent
        return {}


class ObjectSets:
    """一个已开目录的独占会话。普通对象集、核量与判断共用请求、页行和回看额度。"""

    # 仅行动访问按受信范围登记实时供数类型，普通读取仍逐源严格遵守业务截止。
    live_types: frozenset[str] = frozenset()

    def __init__(
        self, session: FirstLookup, access: DeliveryAccess, intent: EventIntent, scope: ScopeGrant,
        path_policy: PathPolicy | None, value_policy: ValuePolicy | None, check: Callable[[], str | None],
        history: int, *, allow_column: ColumnPolicy | None = None,
    ):
        self.session, self.access, self.intent, self.scope = session, access, intent, scope
        self.path_policy, self.value_policy, self.allow_column = path_policy, value_policy, allow_column
        self._check = check
        self.history, self.pages, self.remaining_rows = history, intent.max_pages, intent.max_rows
        self._reads = session.view.reads_left
        self._directory = session.directory
        self._snapshot = session.access.data_snapshot
        self._signature = dict(session.access.catalog).get("query_objects")
        self._catalog = dict(zip(self._directory.refs, deepcopy(self._directory.items), strict=True))
        self._refs = {
            DefinitionRef(*r): r for r, d in self._catalog.items() if usable(d.get("status"), session.allow_trial)
        }
        self._rows = {r: self._catalog[original] for r, original in self._refs.items()}
        self._issued: dict[int, ObjectSet] = {}
        self._originals: dict[int, QueryGroup] = {}

    def check(self) -> str | None:
        """核对任务、目录和授权条件。首次读取以后的清单只在实际派发成功时更新。"""
        session, access = self.session, self.access
        task, sdk = session.view, session.access
        if stop := self._check() or session.check():
            return stop
        if (
            type(self.scope) is not ScopeGrant or not self.scope.same_terms(self.intent)
            or self.scope.context.get("asOf") != self.intent.as_of or not session.directory_zone(task.zone)
            or (task.task_id, task.authorization) != (access.owner.run_id, access.authorization)
            or (sdk._application, sdk._ontology) != (access.owner.application, access.owner.ontology)
        ):
            return "missing_scope"
        if (
            session.directory is not self._directory or self._directory.stop
            or sdk.data_snapshot != self._snapshot or not self._signature
            or dict(sdk.catalog).get("query_objects") != self._signature
            or not same_record(tuple(self._catalog.values()), tuple(self._directory.items))
        ):
            return "stale"
        return consistent_definitions(session, self._catalog, session.details)

    async def verify(self, refs: tuple[CatalogRef, ...]) -> str | None:
        """合并补取新列和必要定义。重复 requires 不得替换旧组仍在引用的签发原件。"""
        if stop := self.check():
            return stop
        prior = self.session.details.copy()
        if stop := await self.session.verify(refs):
            return stop
        changed = any(set(doc.related) != set(self.session.details[r].related) for r, doc in prior.items())
        self.session.details.update(prior)
        return "conflict" if changed else self.check()

    def limits(self) -> tuple[int, int]:
        """每组除重读所有页外还要复核一次回执。两项任一为零时调用方不得发请求。"""
        if type(self.history) is not int or self._reads <= 0:
            return 0, 0
        pages = min(self.pages, self.session.access.remaining, self.history - 1)
        return (pages, self.remaining_rows) if pages > 0 and self.remaining_rows > 0 else (0, 0)

    def charge(self, pages: int, rows: int) -> None:
        """共用适配器的调用方按实际派发扣一次。未签发完整组、无法计行时用派发前上限。"""
        self._reads -= 1
        self.pages -= pages
        self.remaining_rows -= rows
        self.history -= pages + 1
        if self._snapshot is None:
            self._snapshot = self.session.access.data_snapshot

    async def query(
        self, start: ObjectType, *, keys: tuple[Key, ...] | None, select: tuple[DefinitionDetail, ...],
        around: LinkStep | None = None, where: tuple[Condition, ...] | None = None,
    ) -> QueryGroup | str:
        """只供已核准参数的本地执行器使用。调用方还要按用途核实分区、覆盖和起止键。"""
        if stop := self.check():
            return stop
        if keys is not None and not keys:
            return "wrong_keys"
        if keys and len(keys) > 500:
            # PA06/07 的单次起点键上限，不能截前一段再声称覆盖全组。
            return "limit"
        pages, count = self.limits()
        if not pages:
            return "budget"
        sdk = self.session.access
        result = await read_group(self.session, "linked" if around else "lookup", query_objects(
            sdk, start, select=select, keys=keys, around=around, where=where, page_size=self.intent.page_size,
            max_pages=pages, max_rows=count,
        ))
        if result.pages:
            self.charge(len(result.pages), sum(len(p.items) for p in result.pages))
        elif result.request_ids:
            # 缺页不会交出前几页的行数，不能让重试重新取得一份完整行额。
            self.charge(pages, count)
        if stop := self.check() or result.stop:
            return stop
        try:
            _original(result, around is not None)
            first = result.pages[0]
            if (
                result.receipt not in sdk._directory.receipts
                or (first.release, first.data_snapshot) != (sdk.release, sdk.data_snapshot)
            ):
                return "stale"
        except (AttributeError, KeyError, TypeError, ValueError):
            return "incomplete"
        return QueryGroup(start, keys, select, result, around, where)

    def _issue(self, result: ObjectSet) -> ObjectSet:
        """登记本次签发身份和独立底稿，复用上游时不重复复制整条链。"""
        for group in result.groups:
            if id(group) not in self._originals:
                self._originals[id(group)] = deepcopy(group)
        self._issued[id(result)] = result
        return result

    def _source(self, source: ObjectSet) -> str | None:
        if self._issued.get(id(source)) is not source:
            return "stale"
        if not source.permits(self.access, self.scope, self.path_policy, self.value_policy, self.allow_column):
            return "not_authorized"
        if any(
            not same_record(self._originals.get(id(g)), g)
            or g.result.receipt not in self.session.access._directory.receipts
            or g.result.pages[0].data_snapshot != self._snapshot for g in source.groups
        ):
            return "stale"
        if not verified_filters(source):
            return "stale"
        return None

    def subset(self, source: ObjectSet, keys: tuple[Key, ...]) -> ObjectSet | str:
        """仅供服务端按已核判断提取子集，模型不得传入业务键。空子集保留原件且不能退回全表。"""
        if stop := self.check() or self._source(source):
            return stop
        try:
            return self._issue(source.restrict(keys))
        except QuantityGap as exc:
            return str(exc)

    async def read(
        self, source: DefinitionRef | ObjectSet, via: tuple[DefinitionRef, ...] = (),
        select: tuple[DefinitionRef, ...] = (), where: tuple[SetFilter, ...] = (), *, by_owner: bool = False,
        keep_empty_origin: bool = False, root_keys: tuple[Key, ...] | None = None,
        inherited: tuple[SetFilter, ...] = (),
    ) -> ObjectSet | str:
        """先核整条路线。只有服务端接续入口可在新起点绑定原实键或已复核的条件，两者互斥。"""
        try:
            if stop := self.check():
                return stop
            if any(type(v) is not tuple for v in (via, select, where, inherited)):
                return "invalid_request"
            prior = source if type(source) is ObjectSet else None
            if root_keys is not None and (prior or inherited or type(root_keys) is not tuple or not root_keys):
                return "invalidated"
            if prior and inherited:
                return "invalid_request"
            if prior and (stop := self._source(prior)):
                return stop
            if prior and not (via or select or where):
                return prior
            origin = DefinitionRef(*prior.owner.detail.ref) if prior else source
            if type(origin) is not DefinitionRef or origin.kind != "objectType" or origin not in self._rows:
                return "invalid_field"
            edges = {(h.start, h.relation): h for h in directed_steps(self._rows)} if via else {}
            route = []
            current = origin
            for ref in via:
                hop = edges.get((current, ref))
                if not hop:
                    return "invalid_link"
                route.append(hop)
                current = hop.end

            # 原接口只接收终点列。模型也可在一次路径里指明起点和中间限定。
            # 逐列按发布归属绑定，先核完所有层的权限和条件再派发，不能把起点筛选误作终点筛选。
            owners = [origin, *(hop.end for hop in route)]
            fields = [[] for _ in owners]
            predicates = [[] for _ in owners]

            def position(field: DefinitionRef) -> int:
                if not by_owner or not route:
                    return -1
                owner = self._rows.get(field, {}).get("objectType")
                indexes = [i for i, item in enumerate(owners) if item.ref == owner]
                if not indexes:
                    raise QuantityGap("invalid_field")
                if len(indexes) > 1:
                    raise QuantityGap("ambiguous")
                return indexes[0]

            for column in select:
                fields[position(column)].append(column)
            for term in (*inherited, *where):
                predicates[position(term.field)].append(term)
            # 已有来源不需补列或加条件时，直接沿它已核实的键继续。
            offset = int(bool(prior and route and not fields[0] and not predicates[0]))
            levels = [None, *route][offset:]
            plans = [
                plan_set(
                    self.session, self._catalog, self._rows, self.access, self.intent, self.scope, self.path_policy,
                    self.value_policy, self.allow_column, owners[i], tuple(fields[i]), tuple(predicates[i]),
                    linked=bool(hop), inherited=inherited,
                )
                for i, hop in enumerate(levels, offset)
            ]
            if prior and not prior.keys and not prior.has_unknown:
                return "unlinked" if prior.unlinked else "no_matches"
            required = 0 if prior and not prior.keys else len(levels)
            if (required and prior and not offset
                    and set(plans[0].columns) <= {DefinitionRef(*d.ref) for d in prior.columns}):
                required -= 1
            if required and (
                not self.limits()[0] or min(self._reads, self.pages, self.history // 2, self.session.access.remaining)
                < required
            ):
                return "budget"
            needed = {self._refs[r] for plan in plans for r in plan.required()} | {self._refs[r] for r in via}
            if stop := await self.verify(tuple(r for r in self._catalog if r in needed)):
                return stop
            docs = {DefinitionRef(*r): d for r, d in self.session.details.items()}
            permits = tuple(p.permit for p in plans)
            start, previous = (prior.owner, prior.permits_used[-1]) if prior else (None, None)
            pending = []
            for hop, plan in zip(levels, plans, strict=True):
                owner, columns, terms = plan.bind(self.session, docs, fixed=root_keys is not None and not hop)
                edge = step(self.session, start, owner, docs[hop.relation], hop.direction) if hop else None
                if hop and plan.permit.global_rows and isinstance(previous.right, ValueAccess):
                    if hop.end not in previous.right.global_targets:
                        return "not_authorized"
                if not hop and not prior and root_keys is None and not terms:
                    # 平台要求起点有键或已核准的条件，不能为文本包含伪造一个全范围谓词。
                    return "missing_input"
                pending.append((plan, owner, columns, terms, edge, tuple(docs[r] for r in plan.display)))
                start, previous = owner, plan.permit

            for i, args in enumerate(pending):
                if stop := self._current(prior, permits):
                    return stop
                # 没有可继续派发的实键，只能交出实际查到的这一层。不能臆造空终点或发无键查询。
                if prior and not prior.keys and prior.has_unknown:
                    return prior
                fixed = root_keys if i == 0 else None
                try:
                    result = await self._read_level(prior, *args, tuple(predicates[i + offset]), fixed)
                except (ReadFailure, AttributeError, KeyError, OverflowError, TypeError, ValueError):
                    if fixed is not None:
                        return "invalidated"
                    raise
                if isinstance(result, str):
                    # 固定批次首组有缺口就不能继续派发，尤其不能在同一批提议中退回按类型查全量。
                    return "invalidated" if fixed is not None else result
                if stop := self._current(prior, permits):
                    return stop
                prior = self._issue(result)
                if (keep_empty_origin and route and isinstance(source, ObjectSet) and i + offset == 0
                        and predicates[0] and not prior.keys):
                    # 仅起点的附加条件筛空才保留名单。沿途有缺失来源时仍须报告未关联。
                    node = prior
                    while node and not node.gaps:
                        node = node.parent
                    return "unlinked" if node else prior
            return prior
        except QuantityGap as exc:
            return str(exc)
        except ReadFailure as exc:
            return exc.stop
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            return "incomplete"

    def _current(self, source: ObjectSet | None, permits: tuple[SetPermit, ...]) -> str | None:
        """每次跨过等待都复核相关读权，变化时不交出行、也不派发后继。"""
        if stop := self.check() or (source and self._source(source)):
            return stop
        if any(not p.permits(
            self.access, self.scope, self.path_policy, self.value_policy, self.allow_column,
        ) for p in permits):
            return "not_authorized"
        return None

    async def _read_level(
        self, source: ObjectSet | None, plan: SetPlan, owner: ObjectType, columns: tuple[DefinitionDetail, ...],
        terms: tuple[Condition, ...], edge: LinkStep | None, display: tuple[DefinitionDetail, ...],
        where: tuple[SetFilter, ...], root_keys: tuple[Key, ...] | None = None,
    ) -> ObjectSet | str:
        """直读、按键补列和沿边读取共用同一套页组检查。查到空集后绝不改发无键查询。"""
        extend = source is not None and edge is None
        if extend:
            columns = tuple({d.ref: d for d in (*source.columns, *columns)}.values()) if plan.columns else source.columns
        if source and not source.keys:
            return "unlinked" if source.unlinked else "no_matches"
        groups = source.groups if source else ()
        rights = (*source.permits_used, plan.permit) if source else (plan.permit,)
        reuse = extend and columns == source.columns
        if reuse:
            found, gaps = source.rows, source.gaps
        else:
            # where 只约束请求起点。重取一组键时也保留旧范围，新条件在完整取回后才能排除原有键。
            actual = source.conditions if source else terms
            group = await self.query(
                source.owner if source else owner, keys=source.keys if source else root_keys, select=columns,
                around=edge, where=actual or None,
            )
            if isinstance(group, str):
                return group
            if source and (stop := self._source(source)):
                return stop
            found, gaps = self._collect(source, plan, group)
            groups = (*groups, group)

        # 关联页的范围限制须先独立核实。按键补列沿用已核的范围，不用新条件改写原始请求。
        filters = source.post_filters if extend else ()
        plans = source.filter_plans if extend else ()
        selected = source.subset_keys if reuse else None
        if (edge and plan.restrictions) or plan.predicates:
            binding = FilterBinding(groups[-1], plan, where, selected, edge is not None)
            found, applied = partition(found, binding, len(groups) - 1)
            filters = (*filters, applied)
            plans = (*plans, binding)
            selected = None
        return ObjectSet(
            owner, columns, found, groups, source.parent if extend else source, source.via if extend else edge,
            display, source.where + where if extend else where, source.conditions if extend else terms, gaps, rights,
            filters, selected, plans,
        )

    def _collect(
        self, source: ObjectSet | None, plan: SetPlan, group: QueryGroup,
    ) -> tuple[tuple[SetRow, ...], tuple[tuple[Key, str], ...]]:
        """从整组原件提取唯一键与直接来路。未关联有独立报告，漏回起点键或数据冲突则不签发。"""
        permits = (source.permits_used[-1], plan.permit) if source else (plan.permit,)
        rights = {p.owner.ref: p for p in permits}
        stamps = [
            (name, self.scope.context[stamp.field]) for name in rights if (stamp := self.scope.snapshot_for(name))
        ]
        if len(stamps) > 1:
            raise QuantityGap("snapshot_required")
        snapshot = stamps[0] if stamps else None
        if group.around:
            request = group.start, group.select, group.keys, group.around
            hits = linked(group, request, self.intent, rights, source.groups, snapshot=snapshot, where=group.where,
                          live_types=self.live_types)
            gaps = tuple(
                (key(group.start, m["key"]), m["reason"]) for p in group.result.pages for m in p.unlinked
            )
            return linked_rows(hits), gaps

        global_types = frozenset(name for name, p in rights.items() if p.global_rows)
        check_pages(group, self.intent, global_types=global_types, snapshot=snapshot, live_types=self.live_types)
        return direct_rows(group, source.rows if source else None), source.gaps if source else ()
