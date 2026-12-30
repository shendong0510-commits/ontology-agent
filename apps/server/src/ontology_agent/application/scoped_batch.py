"""用本次核准的发布口径逐键核量。原关联保留未决报告，独立补证只影响确已查证的那一笔。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

from ontology_agent.adapters.platform import DefinitionDetail, MeasureItem, RereadResult
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap, assess_lines
from ontology_agent.domain.event_window import EventPlantScope, EventReviewCutoff, event_instant, valid_plant_scope

from .anchored_quantity import AnchoredEvidence, BatchEvidence, QueryGroup, verify_anchored_quantities
from .grounding import DefinitionSession, InitialTask
from .measure_binding import BatchBinding, bind_batch_measure, current_measure
from .scoped_empty import ScopedEmptyRead, filterable, scoped_empty_reads


def _owner(session: DefinitionSession) -> tuple:
    """复核会话可重新签发原件，不能更换任务、授权、应用、本体或发布。"""
    sdk, view = session.access, session.view
    authorization = view.authorization if isinstance(view, InitialTask) else view.scope.access
    return view.task_id, authorization, sdk._application, sdk._ontology, sdk.release, sdk.time_zone


def _same_detail(current: DefinitionDetail | None, original: DefinitionDetail | None) -> bool:
    return (type(current) is type(original) is DefinitionDetail
            and same_record(replace(current, request_id=original.request_id), original))


def _batch(items: tuple[AnchoredEvidence, ...]) -> BatchEvidence:
    return BatchEvidence(items, tuple(dict.fromkeys(reason for item in items for reason in item.gaps)))


def _withdraw(entry: AnchoredEvidence, index: int) -> AnchoredEvidence:
    """基准只依赖第一组。撤掉后续失效来源时保留已核实的原件及基准。"""
    return replace(
        entry, total=None, unit=None, difference=None, balance=None, decisions=(),
        deductions=tuple((name, None) for name, _ in entry.deductions),
        sources=entry.sources[:index], gaps=(*entry.gaps, "source_changed"),
    )


def _empty(item: AnchoredEvidence, proof: QueryGroup) -> AnchoredEvidence:
    """只有独立空集已核准时才撤去关联未决。仍由原核算器检查空集政策、单位及差额精度。"""
    rule = item.rule
    base = replace(item, sources=(*item.sources, proof), gaps=tuple(g for g in item.gaps if g != "detail_unresolved"))
    try:
        return assess_lines(
            base, (), {}, amount=rule.amount.ref.ref, unit=rule.unit.ref.ref, fixed_unit=None,
            conditions=rule.conditions, parent_subject_key=None, parent_conditions=rule.parent_conditions,
            observed=event_instant(item.as_of), empty_means_zero=rule.empty_means_zero,
            deductions=tuple(name for name, _ in base.deductions),
        )
    except QuantityGap as gap:
        return replace(base, gaps=(*base.gaps, str(gap)))


class BatchRecord:
    """仅留原件值及共享引用，不保留访问。复核必须另给当前授权会话和受信历史回查入口。"""

    def __init__(self, batch: ScopedBatch):
        self._evidence = batch.verify()
        if not batch._current():
            raise QuantityGap("stale")
        self._owner = _owner(batch._session)
        self._item = deepcopy(batch._item)
        self._definitions = deepcopy(batch._binding.definitions)
        self._partition = deepcopy(batch._partition)
        self._scope = batch._scope

    def review(
        self, session: DefinitionSession, item: MeasureItem, *, plant_scope: EventPlantScope,
        partition: DefinitionDetail | None, reread: Callable[..., RereadResult],
    ) -> BatchEvidence:
        """调用方提供本次独立委托和预算。每组只回查一次，失败后不再读取依赖该组的下游。"""
        stale = BatchEvidence(gaps=("stale",))
        try:
            binding = bind_batch_measure(session, item)
        except QuantityGap:
            return stale
        if (
            self._owner != _owner(session) or self._scope != plant_scope
            or not same_record(replace(item, request_id=self._item.request_id), self._item)
            or not all(_same_detail(session.details.get(d.ref), d) for d in self._definitions)
        ):
            return stale
        can_prove = _same_detail(partition, self._partition) and filterable(session, partition)
        verified = {}

        def check(group: QueryGroup) -> bool | None:
            """False 限于当前原件，None 表示本次委托失效，必须停止后续回查。"""
            original = group.result
            if original.receipt in verified:
                return verified[original.receipt]
            if not current_measure(session, item):
                return None
            if group.where is not None and (not can_prove or not filterable(session, partition)):
                return False
            try:
                result = reread(deepcopy(original), linked=group.around is not None)
            except Exception:
                # 委托或传输异常只能让该原件失效，不能改派一次新的业务查询。
                result = None
            if type(result) is RereadResult and result.stop == "denied":
                return None
            valid = (
                type(result) is RereadResult and result.stop is None and result.requests == 1 + len(original.pages)
                and result.request_ids == original.request_ids
                and same_record(result.row_scope, original.pages[-1].row_scope)
            )
            verified[original.receipt] = valid
            return valid

        items = []
        for entry in self._evidence.items:
            for index, group in enumerate(entry.sources):
                approved = check(group)
                if approved:
                    continue
                if not index or approved is None:
                    return stale
                entry = _withdraw(entry, index)
                break
            items.append(entry)
        if self._owner != _owner(session) or not binding.current(session, item):
            return stale
        if can_prove and not filterable(session, partition):
            items = [_withdraw(e, -1) if e.sources and e.sources[-1].where else e for e in items]
        return deepcopy(_batch(tuple(items))) if items else self._evidence


class ScopedBatch:
    """当前访问内的补证候选与已核量值。查询按图的实际选择逐次派发，核验和留档都不发请求。"""

    def __init__(
        self, session: DefinitionSession, item: MeasureItem, plant_scope: EventPlantScope,
        partition: DefinitionDetail | None, binding: BatchBinding, base: BatchEvidence, reads: tuple[ScopedEmptyRead, ...],
        current: Callable[[], bool],
    ):
        self._session, self._item, self._scope, self._partition = session, item, plant_scope, partition
        self._binding, self._base, self._reads, self._current = binding, base, reads, current

    @property
    def reads(self) -> tuple[ScopedEmptyRead, ...]:
        # 每个候选只差主体键，共同的声明和权限每轮核一次，实际派发仍单独复核。
        pending = tuple(r for r in self._reads if not r.attempted)
        return pending if pending and pending[0].available else ()

    def verify(self) -> BatchEvidence:
        """重核本次许可，只让已签发读法的独立原件改变相应主体的未决状态。"""
        if not self._current():
            return BatchEvidence(gaps=("stale",))
        if not filterable(self._session, self._partition):
            return deepcopy(self._base)
        proofs = {r.key: r._confirmed for r in self._reads if r._confirmed is not None}
        if not proofs:
            return deepcopy(self._base)
        items = tuple(_empty(item, proofs[item.key]) if item.key in proofs else item for item in self._base.items)
        return deepcopy(_batch(items))

    def record(self) -> BatchRecord:
        """冻结本次已获准交付的结果。查看时复验原件，不携带读法和连接。"""
        return BatchRecord(self)


def prepare_scoped_batch(
    session: DefinitionSession, item: MeasureItem, keys: tuple[str | int, ...], *, as_of: str,
    subject: QueryGroup, details: QueryGroup, plant_scope: EventPlantScope, partition: DefinitionDetail | None,
    parents: QueryGroup | None = None, review_cutoff: EventReviewCutoff | None = None,
) -> ScopedBatch:
    """交接图已派发的原始组。目标分区列由受信应用独立核准，缺失时只保留原有证据。"""
    if not plant_scope or not valid_plant_scope(plant_scope):
        raise QuantityGap("invalid_scope")
    binding = bind_batch_measure(session, item)
    base = verify_anchored_quantities(
        session, binding.rule, keys, as_of=as_of, subject=subject, details=details, parents=parents,
        review_cutoff=review_cutoff, plant_scope=plant_scope,
    )
    eligible = {entry.key for entry in base.items if "detail_unresolved" in entry.gaps and len(entry.sources) == 2}
    owner = _owner(session)

    def current() -> bool:
        return _owner(session) == owner and binding.current(session, item)

    reads = ()
    if eligible and partition is not None:
        options = scoped_empty_reads(
            session, subject, details, foreign_key=binding.rule.detail_subject_key, partition=partition,
            as_of=as_of, plant_scope=plant_scope, review_cutoff=review_cutoff, current=current,
            others=(parents,) if parents else (),
        )
        reads = tuple(r for r in options if r.key in eligible)
    return ScopedBatch(session, item, plant_scope, partition, binding, base, reads, current)
