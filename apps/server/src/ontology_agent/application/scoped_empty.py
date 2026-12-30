"""从已核实的正向直连查询提取未决键。执行端获准后才能在同一访问中逐键查证分区空集。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime

from ontology_agent.adapters.platform import Condition, DefinitionDetail, ObjectResult, ObjectType, query_objects
from ontology_agent.adapters.platform._objects import key_type, key_value, verified
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.domain.event_window import (
    EventPlantScope, EventReviewCutoff, event_instant, valid_plant_scope, valid_review,
)

from .anchored_quantity import QueryGroup, _link_rule, _require
from .grounding import DefinitionSession
from .range_lookup import watermark_gap
from .scoped_event import covers_plant


def filterable(session: DefinitionSession, prop: DefinitionDetail | None) -> bool:
    """重核筛选列原件。即使标识不变，列被替换或失去可筛资格也不能再用旧的空集。"""
    try:
        return (type(prop) is DefinitionDetail and session.details.get(prop.ref) is prop
                and verified(session.access, prop, "property").get("filterable") is True)
    except (ReadFailure, KeyError):
        return False


@dataclass(frozen=True, repr=False)
class _Scope:
    """分区、观察时点和清单共同限定一次补证。各表参与读取的源不同，不跨组比较数据版本。"""

    session: DefinitionSession
    plant: EventPlantScope
    observed: datetime
    cutoff: EventReviewCutoff | None

    def through(self, result: ObjectResult, *types: str) -> datetime:
        """复用历史原件检查页序、逐页缺项和组内版本。目标水位用绝对时刻，延迟秒数可变。"""
        access = self.session.access
        _original(result, len(types) == 2)
        _require(result.receipt in access._directory.receipts, "invalid_receipt")
        stamps = set()
        for page in result.pages:
            _require(page.release == access.release and page.data_snapshot == access.data_snapshot
                     and not page.issues and not page.withheld and covers_plant(page, self.plant, *types), "incomplete")
            for mark in page.freshness:
                if gap := watermark_gap(mark, self.observed, self.cutoff):
                    raise ValueError(gap)
                if mark["objectType"] == types[-1]:
                    stamps.add(event_instant(mark["coveredThrough"]))
        _require(len(stamps) == 1, "watermark_conflict")
        return stamps.pop()


class ScopedEmptyRead:
    """一次已绑定的目标直查。调用方只能指定预算，不能自行拼接请求、替换键或补交空页。"""

    def __init__(
        self, scope: _Scope, target: ObjectType, select: tuple[DefinitionDetail, ...],
        where: tuple[Condition, ...], through: datetime, used: set[str], current: Callable[[], bool],
    ):
        self._scope, self._target, self._select, self._where = scope, target, select, where
        self._through, self._used, self._current = through, used, current
        self._attempted = False
        self._confirmed: QueryGroup | None = None

    @property
    def key(self) -> str | int:
        return self._where[0].value

    @property
    def attempted(self) -> bool:
        return self._attempted

    def _authorized(self) -> bool:
        session = self._scope.session
        return not session.check() and self._current() and all(filterable(session, c.property) for c in self._where)

    @property
    def available(self) -> bool:
        session = self._scope.session
        return (not self._attempted and session.access.remaining > 0
                and session.view.reads_left > 0 and self._authorized())

    @property
    def confirmed(self) -> QueryGroup | None:
        """只交付本次固定双等值查询的完整空页。副本不具备再次派发资格。"""
        return deepcopy(self._confirmed) if self._authorized() else None

    async def read(self, *, max_pages: int, max_rows: int) -> ObjectResult | None:
        """图决定是否派发。返回仅用于追查实际读取，是否核准看 confirmed。未派发返回 None。"""
        if not self.available or any(type(n) is not int or n < 1 for n in (max_pages, max_rows)):
            return None
        self._attempted = True
        session = self._scope.session
        result = await query_objects(
            session.access, self._target, select=self._select, where=self._where,
            max_pages=max_pages, max_rows=max_rows,
        )
        if not self._authorized():
            return None
        # 即使补查失败，它使用过的请求号也不能再算作另一键的独立证据。
        refs = {result.receipt, *result.request_ids}
        fresh = self._used.isdisjoint(refs)
        self._used.update(refs)
        if fresh and result.pages and all(not p.items and not p.missing_keys and not p.unlinked for p in result.pages):
            try:
                if self._scope.through(result, self._target.name) == self._through:
                    self._confirmed = deepcopy(QueryGroup(self._target, None, self._select, result, where=self._where))
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        return result


def scoped_empty_reads(
    session: DefinitionSession, subject: QueryGroup, linked: QueryGroup, *, foreign_key: DefinitionDetail,
    partition: DefinitionDetail, plant_scope: EventPlantScope, as_of: str, current: Callable[[], bool],
    review_cutoff: EventReviewCutoff | None = None, others: tuple[QueryGroup, ...] = (),
) -> tuple[ScopedEmptyRead, ...]:
    """复用已核实的主体、整组关联与受信外键绑定。只处理同一分区内主体已命中的未关联报告。"""
    try:
        access, start, step = session.access, subject.start, linked.around
        observed = event_instant(as_of)
        if (
            session.check() or not current() or not plant_scope or not valid_plant_scope(plant_scope)
            or not observed or not valid_review(review_cutoff, observed)
            or subject.where is not None or subject.around is not None or linked.where is not None
            # 正向一对一和一对多都由目标上的标量外键证明归属。反向与多对多不能借此证明空集。
            or linked.start != start or not step or step.link.definition["cardinality"] not in ("one-to-one", "one-to-many")
            or not filterable(session, partition) or partition.definition["baseType"] != "string"
            or not filterable(session, foreign_key) or not any(prop is foreign_key for prop in linked.select)
        ):
            return ()
        _link_rule(session, start, step, "forward")
        kind = key_type(access, start)
        if key_type(access, linked.start) != kind or foreign_key.definition["baseType"] != kind:
            return ()
        select = (step.target.primary_key, foreign_key, partition)
        _projection(access, step.target, select)
        scope = _Scope(session, plant_scope, observed, review_cutoff)
        scope.through(subject.result, start.name)
        through = scope.through(linked.result, start.name, step.target.name)
        report = linked.result.pages[0].gap_report
        if (not report or report.source != start.name or report.target != step.target.name
                or report.foreign or report.key_type != kind):
            return ()
        hits = {key_value(kind, row["key"]) for page in subject.result.pages for row in page.items}
        # missingKeys 也可能写 unresolved，只有 unlinked 的原始报告才表示这条关系待核。
        requested = {key_value(kind, key) for key in linked.keys}
        unresolved = {key_value(kind, entry["key"]) for page in linked.result.pages
                      for entry in page.unlinked if entry["reason"] == "unresolved"}
        if not unresolved <= requested:
            return ()
        used = {ref for group in (subject, linked, *others)
                for ref in (group.result.receipt, *group.result.request_ids)}
        reads = []
        for raw in subject.keys:
            key = key_value(kind, raw)
            if key is not None and key in hits and key in unresolved:
                where = (Condition(foreign_key, "eq", key), Condition(partition, "eq", plant_scope.plant))
                _filters(access, step.target, where)
                reads.append(ScopedEmptyRead(scope, step.target, select, where, through, used, current))
                unresolved.remove(key)
        return tuple(reads)
    except (ReadFailure, ValueError, KeyError, TypeError, AttributeError):
        return ()
