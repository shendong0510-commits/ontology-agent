"""在主项核实后按实有正差额键查询。保留每次原始读取，首读和回看使用同一套归属核对。"""

from dataclasses import dataclass, field

from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .gap_evidence import GapEvidence, ParentGap, verify_gap
from .gap_plan import GapPlan, comparison_columns
from .measure_lookup import check_pages, key
from .path_names import single_valued
from .resource_context import located_names, references, resources
from .scoped_empty import scoped_empty_reads
from .successor_reads import column


@dataclass
class GapRecords:
    """与主项单独保存。关联组、逐键空集补证和辅助组有各自的预算与失效范围。"""

    parent: QueryGroup | None = None
    empty: dict = field(default_factory=dict)
    related: QueryGroup | None = None
    stop: str | None = None
    context: dict[str, QueryGroup] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)


def positive(items):
    return {i.key: i for i in items if i.difference is not None and i.difference > 0}


def needs_check(row: ParentGap) -> bool:
    """只有资格成立且计入量已达到基准的分笔可以结清。未知留待核查，不能倒推差额。"""
    return not (row.eligible and row.difference is not None and row.difference <= 0)


def pending_keys(checked) -> tuple:
    """每个已核归属的键只传一次。空证明、缺证和冲突均不会产生新键。"""
    return tuple(dict.fromkeys(p.key for item in checked.values() for p in item.parents if needs_check(p)))


def target_keys(hits) -> tuple:
    return tuple(dict.fromkeys(k for rows in hits.values() for k in rows))


def linked(
    group: QueryGroup, request: tuple, intent, rights, previous, *, snapshot=None, where=None, live_types=frozenset(),
) -> dict:
    """只用这次派发和同清单的整组结果。按起点和终点分别去重，不能按标题合并同名记录。"""
    start, select, keys, link = request
    # 从按日筛选的起点出发时，首跳仍须与原范围相同；下一级只沿实际返回的键读取。
    if not keys or not same_record(group, QueryGroup(start, keys, select, group.result, link, where)):
        raise QuantityGap("wrong_origin")
    try:
        _original(group.result, True)
    except (KeyError, ValueError, TypeError) as error:
        raise QuantityGap("incomplete") from error
    check_pages(group, intent, global_types=frozenset(k for k, p in rights.items() if p.global_rows),
                snapshot=snapshot, live_types=live_types)
    original = previous[0].result.pages[0]
    used = {s for g in previous for s in (g.result.receipt, *g.result.request_ids)}
    if not used.isdisjoint((group.result.receipt, *group.result.request_ids)):
        raise QuantityGap("conflict")
    target = link.target
    names = {column(c) for c in select}
    result, seen, gaps = {}, {}, set()
    for page in group.result.pages:
        if (page.release, page.data_snapshot) != (original.release, original.data_snapshot):
            raise QuantityGap("stale")
        for row in page.items:
            source, pk = key(start, row["from"]), key(target, row["key"])
            props = row["properties"]
            if (
                row["objectType"] != target.name or props.keys() != names or source in gaps
                or not same_record(seen.setdefault(pk, props), props)
            ):
                raise QuantityGap("conflict")
            result.setdefault(source, {})[pk] = props
        for missing in page.unlinked:
            source = key(start, missing["key"])
            if source in result or source in gaps:
                raise QuantityGap("conflict")
            gaps.add(source)
    if set(keys) != result.keys() | gaps or (
        single_valued(link.link.definition, link.direction) and any(len(v) != 1 for v in result.values())
    ):
        raise QuantityGap("wrong_origin")
    return result


def compare(plan: GapPlan, items, facts, empty, comparison) -> dict:
    """未关联报告不能代替同分区空集证明。没有独立基准的许可时只交付主体口径的事实。"""
    base = unit = None
    if comparison:
        amount, scale = comparison_columns(comparison, plan.parent)
        base, unit = column(amount), column(scale)
    return {
        pk: verify_gap(item, facts.get(pk, {}), baseline=base, unit=unit)
        if pk in facts or pk in empty else GapEvidence(gap="unresolved")
        for pk, item in items.items()
    }


def sources(plan: GapPlan, items, checked) -> tuple:
    """只传实际核准的起点。缺项或归属冲突的上级不能用于下一跳。"""
    if not plan.parent:
        return tuple(items)
    return tuple(dict.fromkeys(p.key for report in checked.values() for p in report.parents))


class GapReads:
    """沿用主图当前委托和剩余额度。没有正差额或不能补证时不生成无键请求。"""

    def __init__(self, plan: GapPlan, check, allowed):
        self.plan, self.check = plan, check
        self.allowed = allowed
        self.records = GapRecords()
        self.items = None
        self.probes = ()
        self.checked = {}
        self.due = None
        self.current = None
        self.states = ()
        self.names, self.shared = {}, {}

    def skip(self, reason):
        """外层读取各自保留失败原因。事件和组织互不依赖。"""
        if self.current:
            self.records.skipped[self.current.role.kind] = reason
        else:
            self.records.stop = reason

    def _context(self, capacity):
        """只有核准的单值端实键才能触发它的事件和组织。权限变化不能借上层许可继续下查。"""
        data = self.records
        for read in self.plan.reads:
            kind = read.role.kind
            if kind in data.context or kind in data.skipped:
                continue
            keys = pending_keys(self.checked) if kind == "state" else self.states
            if kind == "name":
                if self.plan.reuse_name is not None:
                    facts = located_names(self.batch.location, self.plan.reuse_name, self.items)
                    self.names, self.shared = references(read, self.items, facts)
                    continue
                keys = tuple(self.items)
            elif kind == "resource":
                keys = tuple(dict.fromkeys(k for k, _ in self.shared))
            if not keys:
                continue
            if capacity < 1 or len(keys) > 500:
                data.skipped[kind] = "budget"
            elif not self.allowed(read.start, read.link):
                data.skipped[kind] = "denied"
            else:
                self.current = read
                return read.request(keys)
        return None

    def next(self, batch, capacity):
        """多次查看同一动作不会消耗预算。父键要等完整的主体差额核实后才能固定。"""
        data, plan = self.records, self.plan
        self.due = None
        self.current = None
        if self.items is None:
            self.batch = batch
            self.items = positive(batch.work.verify().items)
        if not self.items or data.stop:
            return None
        if plan.parent and not data.parent:
            rule = plan.batch.binding.rule
            due = rule.subject, plan.parent, tuple(self.items), rule.parent_owner_link
        elif pending := next((q for q in self.probes if not q.attempted and q.available), None):
            due = pending
        elif plan.extra and not data.related and "related" not in data.skipped:
            keys = sources(plan, self.items, self.checked)
            if not keys:
                return None
            start = plan.batch.binding.rule.parent_owner_link.target if plan.parent else plan.batch.binding.rule.subject
            if self.allowed(start, plan.extra):
                due = start, plan.columns, keys, plan.extra
            else:
                data.skipped["related"] = "denied"
                if not (due := self._context(capacity)):
                    return None
        elif not (due := self._context(capacity)):
            return None
        if capacity < 1 or isinstance(due, tuple) and len(due[2]) > 500:
            data.stop = "budget"
            return None
        self.due = due
        return due

    def accept(self, group: QueryGroup, previous):
        """从主体向上取完整集合。先核对实际页和重复回执，再对未决键申请独立空集证明。"""
        batch, plan, data = self.batch, self.plan, self.records
        rights = {ref.ref: right for ref, right in plan.batch.permissions}
        if data.parent:
            previous = (*previous, data.parent, *data.empty.values(), *data.context.values())
            if data.related:
                previous = (*previous, data.related)
        if self.current and not self.allowed(self.current.start, self.current.link):
            raise QuantityGap("denied")
        if group.around is plan.extra and plan.extra and not self.allowed(group.start, plan.extra):
            data.skipped["related"] = "denied"
            return
        resource = plan.resource if self.current and self.current.role.kind == "resource" else None
        stamp = (resource.role.hop.end.ref, resource.at) if resource else None
        facts = linked(group, self.due, batch.intent, rights, previous, snapshot=stamp)
        if self.current:
            kind = self.current.role.kind
            if kind == "state":
                self.states = target_keys(facts)
            elif kind == "name":
                self.names, self.shared = references(self.current, self.items, facts)
            elif resource:
                resources(resource, self.current, facts, self.shared, self.names, batch.intent.plant)
            data.context[kind] = group
            return
        if not plan.parent or data.parent:
            data.related = group
            return
        self.checked = compare(plan, self.items, facts, {}, plan.comparison)
        data.parent = group
        rule = plan.batch.binding.rule
        partition = rights[rule.parent_owner_link.target.name].plant
        field = next((d for ref, d in batch.session.details.items() if DefinitionRef(*ref) == partition), None)
        self.probes = scoped_empty_reads(
            batch.session, batch.subject, group, foreign_key=rule.parent_subject_key, partition=field,
            plant_scope=batch.plant, as_of=batch.intent.as_of, review_cutoff=batch.intent.review_cutoff,
            current=lambda: not self.check(), others=previous,
        )
