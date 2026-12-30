"""按已核实的主体键和正式口径取全明细。独立查空只解决相应键的未决关联。"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import DefinitionDetail, MeasureItem
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap, index_lines
from ontology_agent.domain.event_window import EventPlantScope
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import AnchoredEvidence, BatchEvidence, QueryGroup, _rows
from .measure_binding import BatchBinding, bind_batch_measure, current_measure
from .measure_lookup import check_pages, key, rows
from .scoped_batch import BatchRecord, prepare_scoped_batch

if TYPE_CHECKING:
    from .derive_facts import Derivations, Source


@dataclass(frozen=True, repr=False)
class Measured:
    """保存原口径、每笔计算、来源与独立查空底稿。不包含运行端、模型提议或平台连接。"""

    source: Source
    definition: MeasureItem
    binding: BatchBinding
    plant: EventPlantScope
    partition: DefinitionDetail | None
    evidence: BatchEvidence
    groups: tuple[QueryGroup, ...]
    record: BatchRecord | None

    @property
    def definitions(self) -> tuple[DefinitionDetail, ...]:
        docs = self.binding.definitions
        return (*docs, self.partition) if self.partition and self.partition not in docs else docs

    @property
    def gaps(self) -> tuple[str, ...]:
        return self.evidence.gaps

    def current(self, run: Derivations) -> None:
        """比较不能把同名或别次运行的计算并入本轮，也不能把改写过的量当成验过的值。"""
        grants = run.scoped(self.definition.requires)
        if (
            not self.binding.current(run.session, self.definition) or self.plant != run.plant
            or self.partition and grants[self.binding.rule.detail_link.target.name].plant != DefinitionRef(*self.partition.ref)
            or (self.record and not same_record(self.record._evidence, self.evidence))
            or tuple(item.key for item in self.evidence.items) != self.source.keys
        ):
            raise QuantityGap("stale")

    def review(self, session, definition: MeasureItem, *, reread) -> bool:
        """宿主已重新核实来源集合及本次授权。每份原页委托历史重读，失效的量不能参与对照。"""
        if self.record is None:
            return (
                not self.source.keys and not self.evidence.items and current_measure(session, definition)
                and same_record(replace(definition, request_id=self.definition.request_id), self.definition)
            )
        partition = session.details.get(self.partition.ref) if self.partition else None
        checked = self.record.review(
            session, definition, plant_scope=self.plant, partition=partition, reread=reread,
        )
        return same_record(checked, self.evidence)


def _subject(source: Source, binding: BatchBinding) -> QueryGroup | None:
    """原页若已按全部实键无筛选读取所需列，无须重复查询。范围筛选页不能改写成按键原件。"""
    group = source.group
    if (
        group and group.around is None and group.where is None and group.keys == source.keys
        and all(any(c is selected for selected in group.select) for c in binding.subject_select)
    ):
        return group
    return None


def _same_subject(run: Derivations, source: Source, group: QueryGroup) -> None:
    """对照已核的原值。缺键、重键、同键异值都不能作为另一批主体继续读取。"""
    check_pages(group, run.intent)
    previous, seen = source.records(), set()
    for row in rows(group):
        pk = key(source.owner, row["key"])
        if pk not in previous or pk in seen or any(
            not same_record(value, previous[pk][name])
            for name, value in row["properties"].items() if name in previous[pk]
        ):
            raise QuantityGap("origin_changed")
        seen.add(pk)
    if seen != previous.keys():
        raise QuantityGap("origin_changed")


def _parents(run, binding, subject, details, keys):
    """明细外键和实际出站主体一致后才能沿该行读上级。先核全批归属，再去重出站键。"""
    rule = binding.rule
    evidence = AnchoredEvidence(rule=rule, as_of=run.intent.as_of, review_cutoff=run.intent.review_cutoff,
                                plant_scope=run.plant, sources=(subject,))
    lines, _ = _rows(run.session, evidence, details, rule.subject, set(keys), rule.detail_link)
    field = rule.detail_subject_key.ref.ref.partition(".")[2]
    if any(key(rule.subject, dict(line.properties)[field]) != line.origin for line in lines):
        raise QuantityGap("wrong_subject")
    return tuple(index_lines(lines, by_origin=False))


async def measure(run: Derivations, source: Source, definition: MeasureItem) -> Measured | str:
    """声明先绑定到本次可见的定义，再按实际返回键派发。查询失败、未关联与已证空分别保留。"""
    session, catalog, sets = run.session, run.catalog, run.sets
    if not catalog.current(session) or not any(item is definition for item in catalog.items):
        return "invalid_measure"
    if definition.definition["measure"]["subject"] != source.owner.name:
        return "wrong_origin"
    keys = source.keys
    if len(keys) > 500:
        return "limit"
    grants = run.scoped(definition.requires)
    target = definition.definition["objectType"]
    partition = grants[target].plant
    refs = set(definition.requires)
    if partition:
        ref = next((r for r in session.directory.refs if DefinitionRef(*r) == partition), None)
        if not ref or ref.kind != "property" or ref.ref.partition(".")[0] != target:
            return "not_authorized"
        refs.add(ref)
    if stop := await sets.verify(tuple(r for r in session.directory.refs if r in refs)):
        return stop
    column = session.details[ref] if partition else None
    binding = bind_batch_measure(session, definition)
    rule = binding.rule

    def check():
        if run.scoped(definition.requires, source=source) != grants or not binding.current(session, definition):
            raise QuantityGap("stale")

    async def read(start, selected, requested, link=None):
        check()
        group = await sets.query(start, keys=requested, select=selected, around=link)
        check()
        if isinstance(group, str):
            raise QuantityGap(group)
        return group

    check()
    if rule.subject != source.owner:
        return "wrong_origin"
    if not keys:
        return Measured(source, definition, binding, run.plant, column, BatchEvidence(), (), None)
    subject = _subject(source, binding) or await read(rule.subject, binding.subject_select, keys)
    _same_subject(run, source, subject)
    details = await read(rule.subject, binding.detail_select, keys, rule.detail_link)
    parent = None
    if rule.parent_link:
        pks = _parents(run, binding, subject, details, keys)
        if pks and len(pks) <= 500:
            # 上级缺页时，已独立核实的基准和不依赖上级的主体仍可交付。
            result = await sets.query(rule.detail_link.target, keys=pks, select=binding.parent_select,
                                      around=rule.parent_link)
            check()
            if not isinstance(result, str):
                parent = result
    work = prepare_scoped_batch(
        session, definition, keys, as_of=run.intent.as_of, subject=subject, details=details, parents=parent,
        plant_scope=run.plant, partition=column, review_cutoff=run.intent.review_cutoff,
    )
    for option in work.reads:
        check()
        pages, count = sets.limits()
        if min(pages, count) < 1:
            break
        result = await option.read(max_pages=pages, max_rows=count)
        if result is None or not result.pages:
            sets.charge(pages, count)
            break
        sets.charge(len(result.pages), sum(len(p.items) for p in result.pages))
    check()
    evidence = work.verify()
    if tuple(entry.key for entry in evidence.items) != keys:
        return next(iter(evidence.gaps), "incomplete")
    # 一份明细页可供多笔共用。回看按回执计次，只纳入实际用于本次结果的原件。
    groups = {g.result.receipt: g for entry in evidence.items for g in entry.sources
              if g.result.receipt != source.group.result.receipt}
    return Measured(source, definition, binding, run.plant, column, evidence, tuple(groups.values()), work.record())
