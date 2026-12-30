"""沿本次定位结果按键核量。保留筛选和排除的整组依据，补证只使用 E13 签发的未决读法。"""

from typing import TYPE_CHECKING

from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap, index_lines
from ontology_agent.domain.event_window import EventPlantScope
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import AnchoredEvidence, QueryGroup, _rows
from .first_lookup import FirstLookup
from .measure_lookup import _matches, check_pages, key, rows
from .published_event import EventIntent
from .scoped_batch import ScopedBatch, prepare_scoped_batch

if TYPE_CHECKING:
    from .batch_plan import BatchPlan


def group_count(plan: BatchPlan) -> int:
    """定位、按键重读、明细为三组。短号另查完整分区，未决补证不占据主查询的保留额度。"""
    return 3 + sum(1 + bool(u.identifier) for u in plan.upstream) + int(plan.binding.rule.parent_link is not None)


def _keys(found: dict) -> tuple:
    """没有实际键时由上层停止。超过平台批量限制也不能裁掉一部分继续。"""
    if not found or len(found) > 500:
        raise QuantityGap("budget" if found else "batch_incomplete")
    return tuple(found)


class Location:
    """逐项核实同一批候选。工作台派发和历史回看都用这些原页恢复实际键与关联条件。"""

    def __init__(self, plan: BatchPlan, intent: EventIntent):
        self.plan, self.intent = plan, intent
        self.owner = plan.binding.rule.subject
        self.groups: list[QueryGroup] = []
        self.found: dict = {}
        self.related: list[dict] = []
        # 两种起点即使返回同一名称也未必是同一对象，后续只能按实际终点键对照。
        self.target_keys: list[dict] = []
        self.code = None
        self.due = self.owner, plan.lookup_select, None, None, plan.where

    def shared_target(self, index: int):
        """只用通过所有条件的主体。原页还含被其他条件排除的行，不能将它们的终点混入。"""
        if self.due or not self.found:
            return None
        targets = {self.target_keys[index][pk] for pk in self.found}
        return next(iter(targets)) if len(targets) == 1 else None

    def accept(self, group: QueryGroup) -> None:
        """完整原件决定下一组参数。未知名称、缺关联或多个归属不能按不匹配排除。"""
        start, select, keys, link, where = self.due
        if not same_record(group, QueryGroup(start, keys or (), select, group.result, link, where)):
            raise QuantityGap("batch_incomplete")
        try:
            _original(group.result, link is not None)
        except ValueError as error:
            raise QuantityGap("batch_incomplete") from error
        if link and any(page.unlinked for page in group.result.pages):
            raise QuantityGap("batch_link")
        global_rows = link and dict(self.plan.permissions)[DefinitionRef(*link.target.detail.ref)].global_rows
        check_pages(group, self.intent, names=bool(global_rows))
        if not self.groups:
            for row in rows(group):
                pk = key(start, row["key"])
                matches = [_matches(term, row["properties"]) for term in self.plan.local]
                if False in matches:
                    continue
                if None in matches or pk in self.found:
                    raise QuantityGap("batch_incomplete")
                self.found[pk] = row["properties"]
        else:
            limit = self.plan.upstream[len(self.related)]
            if not link:
                # 一条关联返回的短号相同不能证明全日唯一。完整分区核准后，关联须指向同一键。
                self._code(group, limit)
            else:
                self._linked(group, limit)
        self.groups.append(group)
        self.due = None
        if self.found and len(self.related) < len(self.plan.upstream):
            limit = self.plan.upstream[len(self.related)]
            if limit.identifier and self.code is None:
                self.due = limit.link.target, limit.select, None, None, limit.identifier.where
            else:
                self.due = self.owner, limit.select, _keys(self.found), limit.link, self.plan.where

    def _code(self, group, limit):
        column = limit.identifier.column.ref.ref.partition(".")[2]
        for row in rows(group):
            value = row["properties"][column]
            if not isinstance(value, str) or not value.strip():
                raise QuantityGap("batch_identifier")
            _, marker, suffix = value.rpartition(limit.identifier.separator)
            if marker and suffix == limit.word.text:
                if self.code is not None:
                    raise QuantityGap("batch_identifier")
                self.code = key(group.start, row["key"]), value
        if self.code is None:
            self.found.clear()

    def _linked(self, group, limit):
        seen, accepted, targets = set(), {}, {}
        for row in rows(group):
            origin = key(group.start, row["from"])
            if origin in seen or origin not in self.found:
                raise QuantityGap("batch_link")
            seen.add(origin)
            props = row["properties"]
            if limit.identifier:
                name = limit.identifier.column.ref.ref.partition(".")[2]
                if key(limit.link.target, row["key"]) != self.code[0]:
                    continue
                if props[name] != self.code[1]:
                    raise QuantityGap("origin_changed")
            match = _matches(limit.text, props)
            if match is None:
                raise QuantityGap("batch_link")
            if match:
                accepted[origin] = props
                targets[origin] = key(limit.link.target, row["key"])
        if seen != self.found.keys():
            raise QuantityGap("batch_link")
        self.related.append(accepted)
        self.target_keys.append(targets)
        self.found = {pk: props for pk, props in self.found.items() if pk in accepted}
        self.code = None


class BatchReads:
    """在原图的读取动作中推进一份口径。每次只交出当前缺少的下一组，核量始终交给原核验器。"""

    def __init__(self, session: FirstLookup, plan: BatchPlan, intent: EventIntent):
        self.session, self.plan, self.intent = session, plan, intent
        self.plant = EventPlantScope(intent.plant, intent.plant_source, intent.plant_version, "plant")
        self.location = Location(plan, intent)
        self.due = self.location.due
        self.subject = self.details = None
        self.work: ScopedBatch | None = None
        self.probes: list[QueryGroup] = []
        self.unchecked = set()

    def _parent_keys(self) -> tuple:
        """核实明细来源和外键后才读上级。空组不读上级，原件缺口由 E13 逐笔保留。"""
        rule = self.plan.binding.rule
        if not rule.parent_link:
            return ()
        evidence = AnchoredEvidence(
            rule=rule, as_of=self.intent.as_of, plant_scope=self.plant,
            review_cutoff=self.intent.review_cutoff, sources=(self.subject,),
        )
        try:
            lines, _ = _rows(self.session, evidence, self.details, rule.subject,
                              set(self.location.found), rule.detail_link)
            foreign = rule.detail_subject_key.ref.ref.partition(".")[2]
            if any(key(rule.subject, dict(row.properties)[foreign]) != row.origin for row in lines):
                return ()
            return tuple(index_lines(lines, by_origin=False))
        except QuantityGap:
            return ()

    def accept(self, group: QueryGroup) -> None:
        """不从定位页制造核算原件。按最终键无筛选地重读，要求键与重合列原值全部一致。"""
        binding, location = self.plan.binding, self.location
        rule = binding.rule
        if location.due:
            location.accept(group)
            self.due = location.due
            if not self.due and location.found:
                self.due = rule.subject, binding.subject_select, _keys(location.found)
            return
        keys = _keys(location.found)
        if self.subject is None:
            check_pages(group, self.intent)
            seen = set()
            for row in rows(group):
                pk = key(group.start, row["key"])
                if pk in seen or pk not in location.found or any(
                    not same_record(value, location.found[pk][name]) for name, value in row["properties"].items()
                ):
                    raise QuantityGap("origin_changed")
                seen.add(pk)
            if seen != location.found.keys():
                raise QuantityGap("origin_changed")
            self.subject = group
            self.due = rule.subject, binding.detail_select, keys, rule.detail_link
            return
        parent = None
        if self.details is None:
            self.details = group
            if parent_keys := self._parent_keys():
                if len(parent_keys) > 500:
                    raise QuantityGap("budget")
                self.due = rule.detail_link.target, binding.parent_select, parent_keys, rule.parent_link
                return
        else:
            parent = group
        self.due = None
        partition = dict(self.plan.permissions)[DefinitionRef(*rule.detail_link.target.detail.ref)].plant
        column = next((d for ref, d in self.session.details.items() if DefinitionRef(*ref) == partition), None)
        self.work = prepare_scoped_batch(
            self.session, self.plan.item, keys, as_of=self.intent.as_of, subject=self.subject,
            details=self.details, parents=parent, plant_scope=self.plant, partition=column,
            review_cutoff=self.intent.review_cutoff,
        )
