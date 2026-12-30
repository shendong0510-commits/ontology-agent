"""把同一份规则原件逐键接回原集合。执行和历史查看共用实键、日期范围和三值判断核验。"""

from dataclasses import dataclass

from ontology_agent.adapters.platform import VerdictResult
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.evidence.row_verdicts import RowVerdict, verify_row_verdicts
from ontology_agent.domain.event_window import event_instant

from .anchored_quantity import QueryGroup
from .published_event import EventIntent
from .row_filter_plan import FilterPlan
from .row_reads import RowName, RowReads
from .successor_reads import column


@dataclass(frozen=True, repr=False)
class FilteredRow:
    """一笔判断始终属于原来的主体键。多个主体指向同一个对象也不合并各自的真假。"""

    verdict: RowVerdict
    path: tuple[RowName, ...]
    gap: str
    clock: str


class FilterReads(RowReads):
    """先核完整日范围，再一次调用全部实键。没有键就没有函数或关联读取。"""

    def __init__(self, plan: FilterPlan, intent: EventIntent):
        super().__init__(plan, intent)
        self.origins = {}
        self.original: VerdictResult | None = None
        self.verdicts = ()

    @property
    def pending_keys(self) -> tuple[str | int, ...]:
        return tuple(self.origins) if self.original is None else ()

    def accept(self, group: QueryGroup) -> None:
        """重新核对实际用于分日的列。另一个规则输入允许为空，不能拿它缩小集合。"""
        if self.pending_keys:
            raise QuantityGap("verdict_incomplete")
        super().accept(group)
        if len(self.groups) == 1:
            if len(self.records) > 50:
                raise QuantityGap("filter_limit")
            _, start, end = self.plan.where
            lower, upper = event_instant(start.value), event_instant(end.value)
            for key, props in self.records.items():
                raw = props[column(self.plan.clock)]
                value = event_instant(raw)
                if not value or not lower <= value < upper:
                    raise QuantityGap("scope_mismatch")
                self.origins[key] = raw

    def verify(self, result: VerdictResult) -> None:
        """回执按请求键集复算。逐键比对范围列与同一清单中函数实际取到的输入。"""
        keys, plan = self.pending_keys, self.plan
        page = self.groups[0].result.pages[0]
        body = result.body
        if (
            result.stop or not keys or not body or len(result.request_ids) != 1
            or not same_record(result._saved, (result.request_ids[0], body))
            or (body["release"], body["dataSnapshot"]) != (page.release, page.data_snapshot)
            or body["request"]["keys"] != list(keys)
            or body["request"]["arguments"] != {plan.rule.rule["appliesAt"]: self.intent.as_of}
            or body["function"] != {k: plan.rule.rule[k] for k in ("id", "version")}
        ):
            raise QuantityGap("verdict_incomplete")
        verified = verify_row_verdicts(
            body["items"], keys=keys, observed=event_instant(self.intent.as_of), parameter=plan.rule.rule["appliesAt"],
            fields=plan.inputs, conditions=plan.conditions, match=plan.match,
        )
        if isinstance(verified, str):
            raise QuantityGap(verified)
        for row in body["items"]:
            raw = row["inputs"][plan.clock_input].get("value")
            if event_instant(raw) != event_instant(self.origins[row["key"]]):
                raise QuantityGap("verdict_mismatch")
        self.original, self.verdicts = result, verified

    def filtered(self) -> tuple[FilteredRow, ...]:
        """逐跳读到的对象按来源键与判断相连。关联为空或未核实仍保留该笔判断。"""
        if self.pending_keys:
            raise QuantityGap("verdict_incomplete")
        paths = {}
        for item in self.outcomes():
            for path in item.routes:
                if not path[0].label or path[0].key in paths:
                    raise QuantityGap("values_distinction")
                paths[path[0].key] = path, item.gap
        if paths.keys() != self.origins.keys():
            raise QuantityGap("incomplete")
        if self.original:
            used = {s for g in self.groups for s in (g.result.receipt, *g.result.request_ids)}
            if not used.isdisjoint((self.original.body["receipt"], *self.original.request_ids)):
                raise QuantityGap("incomplete")
        return tuple(FilteredRow(row, *paths[row.key], self.origins[row.key]) for row in self.verdicts)
