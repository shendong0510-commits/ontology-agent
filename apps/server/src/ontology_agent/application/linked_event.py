"""从本轮精确查找或业务日范围确定唯一起点。一步关联沿用原清单，原件留在受权任务内。"""

from asyncio import CancelledError
from collections.abc import Callable
from dataclasses import replace

from ontology_agent.adapters.platform import DefinitionDetail, LookupPage, ObjectResult
from ontology_agent.agent import evidence
from ontology_agent.agent.graph import Progress, build_read_graph
from ontology_agent.agent.tools.selection import valid_event_window
from ontology_agent.domain.event_window import (
    EventClaim, EventLink, EventObservation, EventPlantScope, EventReviewCutoff, EventRow, EventTarget,
    WindowRule, event_instant,
)
from ontology_agent.domain.reading import Claim, ReadRequest

from .first_lookup import FirstLookup, LookupInput
from .grounding import LocatedDefinitions, LocatedLinks
from .linked_read import (
    LinkedRead, Projection, bind_origin, coverage_gap as _gap, linked_columns, linked_rows, linked_view,
)
from .range_lookup import RangeInput
from .read_diagnostics import capture, observe_stage


class LinkedEventRun(LinkedRead[EventClaim]):
    """独占本轮查找会话。使用 prepare_linked_event 核准读法后交给原图的异步入口。"""

    @staticmethod
    def _observe(request: ReadRequest, result: ObjectResult, integer: bool) -> EventObservation:
        """只对整组已核实的页取行。中止时保留实际收到的标识，不能从首查借一张回执。"""
        target = request.target
        base = EventObservation(request, target.scope, "complete", result.receipt, result.request_ids)
        if result.stop:
            if result.stop in ("contract", "unavailable", "invalidated"):
                return replace(base, coverage="stale")
            return replace(base, coverage="incomplete" if result.stop in ("limit", "budget") else "read_failed")

        base = replace(base, data_version=result.pages[0].data_version)
        observed = event_instant(target.as_of)
        for page in result.pages:
            # PA07 已否决被扣留的主键和选列。其他列不参与比较，也不能据此推断空值。
            if gap := _gap(
                page, observed, target.object_type, target.link.target_type,
                review_cutoff=target.review_cutoff, plant_scope=target.plant_scope,
            ):
                return replace(base, coverage=gap)
            if gaps := page.missing_keys or page.unlinked:
                if gaps[0]["reason"] == "unresolved":
                    return replace(base, coverage="unresolved")
                return replace(base, coverage="missing_start" if page.missing_keys else "unlinked")

        return replace(base, rows=linked_rows(EventRow, target, result, integer))

    async def ainvoke(self) -> Progress:
        """执行原只读图一次。启用排查时旁读判定分类，仍只返回图的进度字段。"""
        graph = build_read_graph(self, asynchronous=True)
        if self._session._diagnostics is None:
            return await graph.ainvoke({})
        state: Progress = {}
        status = "failed"
        try:
            async for kind, item in graph.astream({}, stream_mode=["custom", "values"]):
                if kind == "values":
                    state = item
                elif kind == "custom":
                    capture(self._session, lambda d: d._event(item))
            status = state["status"]
            return state
        except CancelledError:
            status = "cancelled"
            raise
        finally:
            capture(self._session, lambda d: d._decided(self, status))

    @property
    def stop(self) -> str | None:
        """图未交付时按本次读取原件区分请求中止与证据缺口，不依赖可选的排查事件。"""
        if self._result and self._result.stop:
            return self._result.stop
        view = self.current()
        if view.observation is None or self._claim is not None:
            return None
        # 与登记一样，只在现有观察上复核。核验通过仍可能登记失败，保留图的原停止状态。
        _, reason = evidence.assess_event(view, view.candidates[0], view.options[0], pending_revision=None)
        return None if reason == "verified" else reason

    def record_claim(self, revision: str, claim: Claim | EventClaim) -> bool:
        """只登记当前尝试能核准的状态。正常重入不创建第二份结论。"""
        view = self.current()
        if (
            view is not self._view or view.revision != revision
            or not isinstance(claim, EventClaim) or claim.observation is not view.observation
        ):
            return False
        verified, _ = evidence.assess_event(view, view.candidates[0], view.options[0], pending_revision=None)
        if claim != verified:
            return False
        self._claim = self._claim or claim
        return True


def valid_event_columns(columns: tuple[DefinitionDetail, ...], *, require_pair: bool = False) -> bool:
    """按起点、终点、实际时刻核验。仅从发布规则推导时强制要求明确配对。"""
    _, end, actual = columns
    roles = (("plannedTime",), ("plannedTime", "deadline"), ("actualTime",))
    for field, allowed in zip(columns, roles, strict=True):
        row = field.definition
        if row.get("baseType") != "timestamp" or row.get("role") not in allowed:
            return False
        # 平台发布的实际时间配对使用完整属性 ID，且计划列应在其必要依赖内。
        if "plannedTimeOf" in row and (
            field is not actual or row["plannedTimeOf"] != end.ref.ref
            or end.ref not in field.requires or end.definition["role"] != "plannedTime"
        ):
            return False
    return not require_pair or "plannedTimeOf" in actual.definition


async def _projection(
    session: FirstLookup, destination: LocatedDefinitions, link: EventLink, selected_link: LocatedLinks | None,
    *, pending: RangeInput | None = None,
) -> Projection | str:
    """主键和三列都属于同一终点，实际时刻还须与指定计划列相符。"""
    projection = await linked_columns(
        session, destination, link=link.name, direction=link.direction, api_name=link.api_name,
        target_type=link.target_type, names=(link.start, link.end, link.actual), selected_link=selected_link,
        pending=pending,
    )
    if isinstance(projection, str):
        return projection
    return projection if valid_event_columns(projection[1]) else "invalid_field"


async def check_event_range(
    session: FirstLookup, destination: LocatedDefinitions, link: EventLink, rule: WindowRule,
    selected_link: LocatedLinks, query: RangeInput,
) -> str | None:
    """用已准备的起点和已签发的关系预核窗口。成功只表示可查范围，不签发图内读法。"""
    if not valid_event_window(link, rule, query.spec.as_of):
        return "no_eligible"
    projection = await _projection(session, destination, link, selected_link, pending=query)
    return projection if isinstance(projection, str) else None


@observe_stage("prepare")
async def prepare_linked_event(
    session: FirstLookup, destination: LocatedDefinitions, link: EventLink, rule: WindowRule, *,
    as_of: str, covers: Callable[[LookupInput, LookupPage], bool] | None = None, max_pages: int, max_rows: int,
    page_size: int | None = None, selected_link: LocatedLinks | None = None,
    review_cutoff: EventReviewCutoff | None = None, plant_scope: EventPlantScope | None = None,
) -> LinkedEventRun | str:
    """消费一次首查。精确查找须额外核权，业务日范围沿用原有覆盖判断与钟点。"""
    if session.check():
        return "stale"
    observed = event_instant(as_of)
    query = session.query
    if not isinstance(link, EventLink) or not isinstance(rule, WindowRule) or observed is None:
        return "unverified"

    if isinstance(query, RangeInput) and covers is None:
        lookup = session.handoff_range(as_of=as_of, review_cutoff=review_cutoff, plant_scope=plant_scope)
        if plant_scope is not None and not session.owns_link(selected_link, query.target, destination):
            return "invalid_link"
    elif isinstance(query, LookupInput) and callable(covers) and review_cutoff is None and plant_scope is None:
        def approved(origin: LookupInput, page: LookupPage) -> bool:
            """首查自身也要覆盖观察时点。额外授权检查只能收紧范围。"""
            key = origin.object_type.primary_key.ref.ref.partition(".")[2]
            return (
                _gap(page, observed, origin.object_type.name) is None
                and not any(item["property"] == key for item in page.withheld)
                and covers(origin, page) is True
            )

        lookup = session.handoff_exact(covers=approved)
    else:
        return "unverified"
    origin = bind_origin(session, lookup, observed, as_of)
    if isinstance(origin, str):
        return origin
    selected, condition, version, basis = origin
    task = query.task
    candidate = selected.candidate
    hit = candidate.match
    target = EventTarget(
        task.task_id, lookup.scope, candidate.ref, candidate.object_type, hit.key, as_of, selected.sources,
        hit.page, version, link, rule, condition=condition, review_cutoff=review_cutoff,
        plant_scope=replace(plant_scope) if plant_scope is not None else None,
        link_basis=basis.scope_link if basis else None,
    )
    # 沿用首查交接时的上限。随后补取详情和翻页扣 SDK 余额，不改写逻辑尝试账。
    reads_left = min(task.reads_left, session.access.remaining)
    if not reads_left:
        return "budget"
    view = linked_view(session, target, reads_left)
    if isinstance(view, str):
        return view
    # 范围首读已核过的详情由本次访问缓存。仍按实际清单和已选关系复核，不沿用读前的许可。
    projection = await _projection(session, destination, link, selected_link)
    if isinstance(projection, str):
        return projection
    return LinkedEventRun(
        session, view, *projection, max_pages=max_pages, max_rows=max_rows, page_size=page_size, range_basis=basis,
    )
