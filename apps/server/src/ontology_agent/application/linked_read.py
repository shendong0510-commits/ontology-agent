"""一次性交接首读的整组依据，核准同一清单上的一步关联。事件与明细共用派发和在途记账。"""

from abc import ABC, abstractmethod
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from secrets import token_urlsafe
from typing import Literal

from ontology_agent.adapters.platform import DefinitionDetail, LinkStep, ObjectPage, ObjectResult, ObjectType, query_objects
from ontology_agent.agent import grounding, tools
from ontology_agent.agent.grounding.entity_linking import EntityLink
from ontology_agent.domain.entities import EntityLookup, RangeBasis
from ontology_agent.domain.event_window import (
    EventGap, EventObservation, EventPlantScope, EventReviewCutoff, EventRow, EventTarget,
)
from ontology_agent.domain.link_basis import LinkBasis
from ontology_agent.domain.quantities import QuantityObservation, QuantityOutput, QuantityRow, QuantityTarget
from ontology_agent.domain.reading import GroundingStop, ReadOption, ReadRequest, View
from ontology_agent.domain.temporal import TimeCondition

from .first_lookup import FirstLookup
from .grounding import LocatedDefinitions, LocatedLinks
from .range_lookup import RangeInput, watermark_gap
from .read_diagnostics import read_group
from .scoped_event import covers_plant, link_basis


def coverage_gap(
    page: ObjectPage, observed: datetime, start: str, end: str | None = None, *,
    review_cutoff: EventReviewCutoff | None = None, plant_scope: EventPlantScope | None = None,
) -> EventGap | None:
    """单厂事件逐端核实等集。其余读取仍要求终点和中间类型全部可见。"""
    if plant_scope is not None:
        types = (start, end) if end else (start,)
        if not covers_plant(page, plant_scope, *types):
            return "restricted"
    else:
        for scope in page.row_scope:
            name = scope["objectType"]
            visible_start = name == start and name != end and scope["rows"] == "plants"
            if scope["rows"] != "all" and not visible_start:
                return "restricted"
    if page.issues:
        return "unresolved"
    if any(watermark_gap(water, observed, review_cutoff) for water in page.freshness):
        return "unknown_freshness"
    return None


def bind_origin(
    session: FirstLookup, lookup: EntityLookup | None, observed: datetime, as_of: str,
) -> tuple[EntityLink, TimeCondition | None, str, RangeBasis | None] | str:
    """先核实整组覆盖，再按原条件消歧。返回唯一行的出处、业务时刻、所在页版本及范围依据。"""
    query = session.query
    if lookup is None:
        return "stale" if session.check() else "unverified"
    if lookup.coverage != "complete":
        # 分区或水位不足时没有签发依据，即使原话另带钟点也必须先停在覆盖缺口。
        return "incomplete"
    task = query.task
    result = session.result
    basis = None
    clock = None
    if isinstance(query, RangeInput):
        basis = lookup.evidence.basis if lookup.evidence else None
        if (
            basis is None or basis.task_id != task.task_id or basis.revision != task.revision
            or basis.request_ids != result.request_ids or lookup.source != result.receipt
        ):
            return "unverified"
        # 关联取证沿用实际时刻的严格格式，逐页检查带偏移水位。
        if any(coverage_gap(
            page, observed, query.object_type.name, review_cutoff=basis.review_cutoff, plant_scope=basis.plant_scope,
        ) for page in result.pages):
            return "incomplete"
        clock = query.time

    bound = grounding.bind_lookup(lookup, scope=lookup.scope, question=task.question, as_of=as_of, clock=clock)
    if isinstance(bound, str):
        return bound
    selected, condition = bound
    hit = selected.candidate.match
    return selected, condition, result.pages[hit.page - 1].data_version, basis


@dataclass(frozen=True, repr=False)
class LinkBinding:
    """签发原件只留在本次访问内。取列、派发和重入时都按原来的核准方式复核。"""

    destination: LocatedDefinitions
    links: LocatedLinks
    explicit: bool

    def check(self, session: FirstLookup, pending: RangeInput | None = None) -> str | None:
        """范围派发前只认本次访问已签发的关系。交接后始终以实际发出的首读为准。"""
        if pending is not None and (pending.task is not session.view or session.query is not None):
            return "stale"
        start = (pending if pending is not None else session.query).target
        if self.explicit:
            return None if session.owns_link(self.links, start, self.destination) else "stale"
        if not session.owns(start) or not session.owns(self.destination):
            return "stale"
        return session.check_outgoing(self.links.candidates[0])


type Projection = tuple[LinkStep, tuple[DefinitionDetail, ...], LinkBinding]


async def linked_columns(
    session: FirstLookup, destination: LocatedDefinitions, *, link: str, direction: Literal["forward", "reverse"],
    api_name: str, target_type: str, names: tuple[str, ...], one_to_many: bool = False,
    selected_link: LocatedLinks | None = None, pending: RangeInput | None = None,
) -> Projection | str:
    """只在未选择时枚举全部关系。已签发的选择仍须与本次两端、口径及实际出站方向相符。"""
    query = pending if pending is not None else session.query
    if selected_link is None:
        if pending is not None:
            return "stale"
        links = await session.link(query.target, destination)
        if links.reason != "bound":
            return links.reason
    else:
        links = selected_link
    binding = LinkBinding(destination, links, selected_link is not None)
    if stop := binding.check(session, pending):
        return stop
    path, = links.candidates
    if (path.link.ref, path.direction, path.api_name, path.target.ref) != (
        link, direction, api_name, target_type,
    ):
        return "invalid_link"

    # 主键和选列按完整标识同批核对。不能把另一类型的同名属性移到终点。
    headers = dict(zip(session.directory.refs, session.directory.items, strict=True))
    relation = session.details[path.link]
    if one_to_many and any(row.get("cardinality") != "one-to-many" for row in (headers[path.link], relation.definition)):
        return "invalid_link"
    properties = {ref.ref: ref for ref in headers if ref.kind == "property"}
    for ref in (path.start, path.target):
        if headers[ref].get("primaryKey") != session.details[ref].definition.get("primaryKey"):
            return "stale"
    owner = session.details[path.target]
    key = owner.definition.get("primaryKey", {}).get("property")
    if not all(isinstance(name, str) and name.strip() == name and name and "." not in name for name in names):
        return "invalid_field"
    required = (key, *(f"{path.target.ref}.{name}" for name in names))
    if len(set(required)) != len(required) or not all(name in properties for name in required):
        return "invalid_field"
    refs = tuple(properties[name] for name in required)
    if stop := await session.verify(refs) or binding.check(session, pending):
        return stop
    pk = session.details[refs[0]]
    columns = tuple(session.details[ref] for ref in refs[1:])
    # 起点键来自本次首读的定义准备。目录已停用、详情却可用时也不能派发。
    origin_key = query.object_type.primary_key
    for detail in (origin_key, pk, *columns):
        row = detail.definition
        header = headers[detail.ref]
        if any(row.get(k) != header.get(k) for k in ("status", "objectType", "baseType", "role", "plannedTimeOf")):
            return "stale"
        expected = path.start if detail is origin_key else path.target
        if (
            detail.ref.ref.partition(".")[0] != expected.ref or row.get("objectType") != expected.ref
            or expected not in detail.requires
        ):
            return "invalid_field"
    if pk.definition.get("baseType") not in ("string", "integer"):
        return "missing_key"
    return LinkStep(ObjectType(owner, pk), relation, direction, api_name, session.allow_trial), columns, binding


def linked_view(
    session: FirstLookup, target: EventTarget | QuantityTarget, reads_left: int, output: QuantityOutput | None = None,
) -> View | str:
    """同一访问只有一个已核准读法。明细另用目录实际列与规则所需列交叉核对。"""
    task, catalog = session.query.task, session.access.catalog
    if isinstance(target, EventTarget):
        grain, description = target.link.grain, "读取已核准的关联时间"
    else:
        grain, description = target.rule.grain, "读取已核准的关联明细"
    option = ReadOption(
        token_urlsafe(12), "query_objects", description, target, target.scope,
        dict(catalog).get("query_objects", ""), True, "rows", grain, True, quantity=output,
    )
    view = View(
        task.revision, target.scope, task.question, (target,), (option,), reads_left, catalog=catalog,
        required_grain=grain, task_id=task.task_id,
    )
    return tools.eligible(view, target)[1] or view


def linked_rows[Row: (EventRow, QuantityRow)](
    row_type: type[Row], target: EventTarget | QuantityTarget, result: ObjectResult, integer: bool,
) -> tuple[Row, ...]:
    """按两端各自的主键声明解释整数文本。字符串键必须保留前导零。"""
    return tuple(
        row_type(
            int(row["from"]) if type(target.key) is int else row["from"],
            int(row["key"]) if integer else row["key"], row["objectType"], tuple(row["properties"].items()),
            page.page, page.request_id, page.receipt,
        )
        for page in result.pages for row in page.items
    )


class LinkedRead[ClaimT](ABC):
    """独占首读会话，沿原图异步派发一步关联。原件和尝试账留在本次受权任务内。"""

    def __init__(
        self, session: FirstLookup, view: View, step: LinkStep, columns: tuple[DefinitionDetail, ...],
        binding: LinkBinding, *, max_pages: int, max_rows: int, page_size: int | None,
        range_basis: RangeBasis | None = None,
    ):
        self._session = session
        self._binding = binding
        # 目标和唯一合格读法共同持有实际关系。无论从请求还是回执重入都不能换选。
        target = replace(view.candidates[0], link_basis=link_basis(binding.links))
        self._view = replace(view, candidates=(target,), options=(replace(view.options[0], target=target),))
        self._step = step
        self._columns = columns
        self._range_basis = range_basis
        self._limits = dict(max_pages=max_pages, max_rows=max_rows, page_size=page_size)
        self._claim: ClaimT | None = None
        self._result: ObjectResult | None = None

    @property
    def range_basis(self) -> RangeBasis | None:
        """运行端凭原范围的请求标识回查首读页。精确查找和已失效任务不提供范围依据。"""
        return self._range_basis if self.current() is self._view else None

    @property
    def link_basis(self) -> LinkBasis | None:
        """当前任务可沿关系版本和详情请求追查原话限定或补答。"""
        return self._view.candidates[0].link_basis if self.current() is self._view else None

    @property
    def result(self) -> ObjectResult | None:
        """运行端可回查每页或中止位置，读取副本不能改变下一次核验。"""
        if self._result and self.current() is not self._view:
            # 协议拒绝仍可核实中止位置，不能由此取回失效访问的回执与页。
            return replace(self._result, request_ids=(), receipt=None, pages=None) if self._result.stop else None
        return deepcopy(self._result)

    @property
    def claim(self) -> ClaimT | None:
        """撤权或更正后不再提供原断言。"""
        return self._claim if self.current() is self._view else None

    def current(self) -> View:
        """同任务的进度可以推进。换任务、授权、发布、目录或清单后必须重新定位。"""
        view, access, step = self._view, self._session.access, self._step
        path, = self._binding.links.candidates
        target, = view.candidates
        query = self._session.query
        cutoff = query.review_cutoff if isinstance(query, RangeInput) else None
        scope = target.plant_scope if isinstance(target, EventTarget) else None
        if (
            self._binding.check(self._session) or access.data_snapshot != view.scope.snapshot
            or str(access.release) != view.scope.release or access.catalog != view.catalog
            or cutoff != (self._range_basis.review_cutoff if self._range_basis else None)
            or cutoff != (target.review_cutoff if isinstance(target, EventTarget) else None)
            or not self._session.owns_plant_scope(scope)
            or scope != (self._range_basis.plant_scope if self._range_basis else None)
            or scope is not None and (
                query.scope_link != self._range_basis.scope_link or query.scope_link != target.link_basis
                or target.link_basis != link_basis(self._binding.links)
            )
            # 即便另一条关系也允许查询，也不能替换已核定的出站端和详情。
            or step.link.ref is not path.link or step.target.detail.ref is not path.target
            or (step.direction, step.api_name, step.link.request_id) != (path.direction, path.api_name, path.detail_source)
        ):
            # 旧授权仅保留图识别终态所需的任务种类和尝试账，不再交出观察和核准关系。
            if isinstance(target, EventTarget):
                target = replace(target, link_basis=None, review_cutoff=None, plant_scope=None)
            else:
                target = replace(target, link_basis=None)
            return replace(
                view, grounding=GroundingStop("stale"), candidates=(target,), options=(), observation=None, previous=(),
                event_request=replace(view.event_request, target=target) if view.event_request else None,
                quantity_requests=tuple(replace(r, target=target) for r in view.quantity_requests),
            )
        return view

    @staticmethod
    @abstractmethod
    def _observe(request: ReadRequest, result: ObjectResult, integer: bool) -> EventObservation | QuantityObservation:
        """各类任务按自己的覆盖要求解释已核齐的页组。"""
        ...

    async def adispatch(self, request: ReadRequest) -> bool:
        """终核绑定后先扣一次逻辑额度，再由平台逐页扣 SDK 额度。重入不能越过在途尝试。"""
        view = self.current()
        target, = view.candidates
        if (
            view is not self._view or view.reads_left <= 0 or view.event_request is not None or view.quantity_requests
            or request.target is not target or request != tools.resolve(view, target, request.option_ref)
        ):
            return False
        event = isinstance(target, EventTarget)
        self._view = replace(
            view, revision=token_urlsafe(12), attempted=frozenset({request.option_ref}),
            event_request=request if event else None, quantity_requests=() if event else (request,),
            reads_left=view.reads_left - 1,
        )
        integer = self._step.target.primary_key.definition.get("baseType") == "integer"
        self._result = await read_group(self._session, "linked", query_objects(
            self._session.access, self._session.query.object_type, keys=(target.key,),
            select=self._columns, around=self._step, **self._limits,
        ))
        if self.current() is not self._view:
            return False
        observation = self._observe(request, self._result, integer)
        self._view = replace(self._view, revision=token_urlsafe(12), observation=observation)
        return True
