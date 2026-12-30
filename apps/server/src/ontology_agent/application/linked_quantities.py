"""按属性确定唯一起点。仅在一对多的终点能逐行证明全部资格时，沿首读清单核算明细。"""

from dataclasses import replace

from ontology_agent.adapters.platform import DefinitionDetail, LinkStep, ObjectResult
from ontology_agent.agent import evidence, tools
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.quantities import (
    AtOrBefore, Equals, QuantityClaim, QuantityObservation, QuantityOutput, QuantityRow, QuantityRule, QuantityTarget,
)
from ontology_agent.domain.reading import ReadRequest

from .first_lookup import FirstLookup
from .grounding import LocatedDefinitions, LocatedLinks
from .linked_read import LinkedRead, bind_origin, coverage_gap, linked_columns, linked_rows, linked_view
from .property_units import matches_unit


class LinkedQuantityRun(LinkedRead[QuantityClaim]):
    """一次尝试读取一组完整明细。中断后只保留尝试和平台给出的停止信息。"""

    @staticmethod
    def _observe(request: ReadRequest, result: ObjectResult, integer: bool) -> QuantityObservation:
        """PA07 已核实起止键、页序和扣留列。只认明确的无子项，空集能否计零仍由口径决定。"""
        target = request.target
        base = QuantityObservation(request, target.scope, "unknown", result.receipt, result.request_ids)
        if result.stop:
            return replace(base, coverage="stale") if result.stop in ("contract", "unavailable", "invalidated") else base

        base = replace(base, data_version=result.pages[0].data_version)
        observed = event_instant(target.as_of)
        empty = False
        for page in result.pages:
            if page.missing_keys or coverage_gap(page, observed, target.object_type, target.rule.object_type):
                return base
            for gap in page.unlinked:
                if gap["reason"] != "empty":
                    return base
                empty = True
        rows = linked_rows(QuantityRow, target, result, integer)
        if not rows and not empty:
            return base
        return replace(base, coverage="complete", rows=rows)

    def record_claim(self, revision: str, claim: QuantityClaim) -> bool:
        """只登记当前尝试可重新核准的结果。相同任务重入时保留第一次登记的断言。"""
        view = self.current()
        if (
            view is not self._view or view.revision != revision
            or not isinstance(claim, QuantityClaim) or claim.observation is not view.observation
        ):
            return False
        target, = view.candidates
        options, _ = tools.eligible(view, target)
        verified, _ = evidence.assess_quantity(view, target, options)
        if claim != verified:
            return False
        self._claim = self._claim or verified
        return True


def _output(
    session: FirstLookup, target: QuantityTarget, step: LinkStep, columns: tuple[DefinitionDetail, ...],
) -> QuantityOutput | None:
    """输出取自同版目录和详情。量值与单位的对应由受信规则提供，目录已声明的单位不能被覆盖。"""
    headers = dict(zip(session.directory.refs, session.directory.items, strict=True))
    owner, key = step.target.detail, step.target.primary_key
    for row in (headers[owner.ref], owner.definition):
        if row.get("grain", target.rule.grain) != target.rule.grain:
            return None
    # 起点要求时刻只用于定位。若平台已明确该列代表实际发生时刻，不能拿它代替要求时刻。
    clock = session.query.spec.clock_purpose.fields[0]
    roles = {row["role"] for row in (headers[clock], session.details[clock].definition) if "role" in row}
    if len(roles) > 1 or not roles <= {"plannedTime", "deadline"}:
        return None
    fields = []
    for field in columns:
        name = field.ref.ref.partition(".")[2]
        kind, role = field.definition.get("baseType"), field.definition.get("role")
        if name == target.rule.amount:
            if role not in (None, "quantity", "amount"):
                return None
            # 有显式声明时必须与当前规则一致。原来的逐行单位和资格核验仍然保留。
            if not matches_unit(
                field.definition, listed=headers[field.ref], fixed=target.unit,
                column=f"{target.rule.object_type}.{target.rule.unit}",
            ):
                return None
        elif name == target.rule.unit:
            if role not in (None, "code", "name"):
                return None
        elif kind == "timestamp":
            if role != "actualTime":
                return None
        elif role not in (None, "code", "name", "status"):
            return None
        fields.append((name, kind))
    return QuantityOutput(
        step.target.name, key.ref.ref.partition(".")[2], key.definition["baseType"], tuple(fields), True,
    )


async def prepare_linked_quantities(
    session: FirstLookup, destination: LocatedDefinitions, rule: QuantityRule, *,
    link: str, api_name: str, as_of: str, metric: str, unit: str, empty_means_zero: bool,
    max_pages: int, max_rows: int, page_size: int | None = None, selected_link: LocatedLinks | None = None,
) -> LinkedQuantityRun | str:
    """一次性交接带业务钟点的属性首读。核准一对多的出发端及完整选列，再交给原图派发。"""
    if session.check():
        return "stale"
    observed = event_instant(as_of)
    if (
        observed is None or not isinstance(rule, QuantityRule) or not rule.conditions
        or not all(isinstance(term, (Equals, AtOrBefore)) for term in rule.conditions)
    ):
        return "unverified"
    lookup = session.handoff_attributes(as_of=as_of)
    origin = bind_origin(session, lookup, observed, as_of)
    if isinstance(origin, str):
        return origin
    selected, condition, version, basis = origin
    if condition is None:
        return "unverified"
    task = session.query.task
    candidate = selected.candidate
    hit = candidate.match
    target = QuantityTarget(
        task.task_id, lookup.scope, candidate.ref, candidate.object_type, hit.key, selected.sources,
        hit.page, version, metric, as_of, unit, empty_means_zero, rule, condition,
    )
    reads_left = min(task.reads_left, session.access.remaining)
    if not reads_left:
        return "budget"
    projection = await linked_columns(
        session, destination, link=link, direction="forward", api_name=api_name, target_type=rule.object_type,
        names=tuple(name for name, _ in rule.columns), one_to_many=True, selected_link=selected_link,
    )
    if isinstance(projection, str):
        return projection
    step, columns, _ = projection
    output = _output(session, target, step, columns)
    if output is None:
        return "invalid_field"
    view = linked_view(session, target, reads_left, output)
    if isinstance(view, str):
        return view
    return LinkedQuantityRun(
        session, view, *projection, max_pages=max_pages, max_rows=max_rows, page_size=page_size, range_basis=basis,
    )
