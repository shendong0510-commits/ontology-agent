"""在同一读取图中按实际键推进。首读与历史回看共用原件核实和后继选择，不能凭名称连接。"""

from collections.abc import Callable
from dataclasses import dataclass

from ontology_agent.adapters.platform import LinkStep, ObjectType, RelatedVerdictResult
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import event_instant

from .anchored_quantity import QueryGroup
from .measure_lookup import check_pages, key
from .path_names import single_valued
from .path_plan import _end
from .published_event import EventIntent
from .successor_plan import ExtraRead, SuccessorPlan
from .verified_context import ContextName


type Key = str | int
type Record = QueryGroup | RelatedVerdictResult


@dataclass(frozen=True)
class Invocation:
    """一次判断必须覆盖原集合的全部键，禁止根据预期结果先删行。"""

    keys: tuple[Key, ...]


def column(detail) -> str:
    return detail.ref.ref.partition(".")[2]


def _require(valid: bool) -> None:
    if not valid:
        raise QuantityGap("verdict_incomplete")


class Successors:
    """按范围、已见记录和肯定结果逐步开放动作。后续对象按实际键去重，仍保留各自的来源。"""

    def __init__(
        self, plan: SuccessorPlan, intent: EventIntent, *, extra_allowed: Callable[[ExtraRead], bool] | None = None,
    ):
        self.plan, self.intent = plan, intent
        self.extra_allowed = extra_allowed
        self.permissions = {ref.ref: grant for ref, grant in plan.permissions}
        self.groups: dict[str, Record] = {}
        self.skipped: dict[str, str] = {}
        self.origin: dict[Key, dict] = {}
        self.members: dict[Key, dict] = {}
        self.items: dict[Key, dict] = {}
        self.positive: tuple[Key, ...] = ()
        # 每个判断主体对应的输入原件。最大值没有唯一来源时此处留空，不生成下游查询键。
        self.inputs: dict[str, dict[Key, tuple[Key, dict]]] = {}
        self.associations: dict[int, dict[Key, dict[Key, dict]]] = {}
        self.names: dict[Key, ContextName] = {}
        self.unlinked: dict[str, dict[Key, str]] = {}
        self._snapshot = None
        self._requests, self._receipts = set(), set()
        self._facts = {}
        self.stage = "origin"
        self._due = self._read(plan.owner)

    @property
    def due(self):
        """从选动作到收到原件之间都可能撤权。只跳过失权的补读，不让它撤销独立的主判断。"""
        while self._due is not None and self.stage.startswith("extra/") and self.extra_allowed:
            if self.extra_allowed(self.plan.supplements[int(self.stage.split("/")[1])]):
                break
            self.skip("denied")
        return self._due

    def _read(self, owner: ObjectType, keys=None, link: LinkStep | None = None):
        dest = link.target if link else owner
        where = self.plan.where if owner == self.plan.owner else None
        return owner, self.plan.columns[dest.name], keys, link, where

    @property
    def required(self) -> int:
        """核心三组共用最低额度。只有核实肯定结果后才为独立补读分配剩余额度。"""
        return {"origin": 3, "members": 2, "verdict": 1}.get(self.stage, 0)

    def _next(self):
        plan = self.plan
        if not self.origin:
            return None
        if "members" not in self.groups:
            self.stage = "members"
            return self._read(plan.owner, tuple(self.origin), plan.collection)
        if not self.members:
            return None
        if "verdict" not in self.groups:
            self.stage = "verdict"
            return Invocation(tuple(self.members))
        if not self.positive:
            return None
        for name, source in plan.inputs.items():
            self.stage = "input/" + name
            if name in self.inputs or self.stage in self.skipped:
                continue
            if not single_valued(source.link.link.definition, source.link.direction):
                self.skipped[self.stage] = "aggregate"
                continue
            if source.link.link.ref == plan.collection.link.ref and source.link.target == plan.owner:
                # 反向单值且同一条关系，范围页已经给出了输入，不重复读。
                self._input(name, {k: self.origin for k in self.positive})
                continue
            return self._read(plan.collection.target, self.positive, source.link)
        for i, extra in enumerate(plan.supplements):
            self.stage = f"extra/{i}"
            if i in self.associations or self.stage in self.skipped:
                continue
            sources = self.sources(extra.start)
            if not sources:
                self.skipped[self.stage] = "unverified"
                continue
            return self._read(extra.start, tuple(dict.fromkeys(sources.values())), extra.link)
        return None

    def sources(self, start: ObjectType) -> dict[Key, Key]:
        """从肯定主体反查授权起点。一个对象服务多笔时只需读取一次。"""
        if start == self.plan.collection.target:
            return {k: k for k in self.positive}
        matching = [name for name, src in self.plan.inputs.items() if src.link.target == start]
        if len(matching) != 1:
            return {}
        # 回包顺序可以与请求不同。按已核主体顺序派发，不能用返回位置连接两笔记录。
        values = self.inputs.get(matching[0], {})
        return {k: values[k][0] for k in self.positive if k in values}

    def _names(self, read: ExtraRead, linked: dict) -> dict[Key, ContextName]:
        """用判断键、已核参与端键和实际出站记录回接名称。缺值时仍以原记录指认该笔。"""
        field, = self.plan.columns[read.link.target.name]
        relation = read.label
        if read.start != self.plan.collection.target:
            via, = (item.link for item in self.plan.inputs.values() if item.link.target == read.start)
            relation = f"{_end(via.link.definition, via.direction)} → {relation}"
        result = {}
        for pk, start in self.sources(read.start).items():
            if not (rows := linked.get(start)):
                continue
            props, = rows.values()
            value = props[column(field)]
            if isinstance(value, str) and value.strip() and value.isprintable():
                result[pk] = ContextName(value, relation, ((field.definition["name"], value),))
        return result

    def skip(self, reason: str) -> None:
        """只跳过失去独立依据的附加读取。关键定位、集合或判断失效时不能留下依赖它的事实。"""
        _require(not self.required)
        self.skipped[self.stage] = reason
        self._due = self._next()

    def _input(self, name: str, found: dict) -> None:
        """只有实际键、等值条件与函数原始时刻都一致，才能展示这一笔的附带字段。"""
        source = self.plan.inputs[name]
        verified = {}
        for origin, rows in found.items():
            if not rows:
                continue
            _require(len(rows) == 1)
            pk, props = next(iter(rows.items()))
            if condition := source.condition:
                _require(same_record(props[column(condition.property)], condition.value))
            actual = event_instant(props[column(source.column)])
            issued = event_instant(self.items[origin]["inputs"][name]["value"])
            if not actual or actual != issued:
                raise QuantityGap("verdict_mismatch")
            verified[origin] = pk, props
        self.inputs[name] = verified

    def _identity(self, receipt, requests, release, snapshot):
        """一份证据只能属于同一数据清单。不同动作不可重放同一回执。"""
        if self._snapshot is None:
            self._snapshot = release, snapshot
        _require(self._snapshot == (release, snapshot) and receipt not in self._receipts
                 and self._requests.isdisjoint(requests))
        self._receipts.add(receipt)
        self._requests.update(requests)

    def _objects(self, group: QueryGroup) -> dict:
        start, select, keys, link, where = self._due
        _require(same_record(group, QueryGroup(start, keys or (), select, group.result, link, where)))
        target = link.target if link else start
        try:
            _original(group.result, bool(link))
        except (TypeError, ValueError, KeyError) as exc:
            raise QuantityGap("verdict_incomplete") from exc
        check_pages(group, self.intent, global_types=frozenset(k for k, p in self.permissions.items() if p.global_rows))
        names = {column(c) for c in select}
        first = group.result.pages[0]
        self._identity(group.result.receipt, group.result.request_ids, first.release, first.data_snapshot)
        result, gaps = {}, set()
        for page in group.result.pages:
            _require((page.release, page.data_snapshot) == self._snapshot)
            for row in page.items:
                pk = key(target, row["key"])
                origin = key(start, row["from"]) if link else pk
                props = row["properties"]
                _require(row["objectType"] == target.name and props.keys() == names)
                _require(pk not in result.setdefault(origin, {}) and origin not in gaps)
                _require(same_record(self._facts.setdefault((target.name, pk), props), props))
                result[origin][pk] = props
            for missing in page.unlinked:
                origin = key(start, missing["key"])
                _require(link and origin not in result and origin not in gaps)
                gaps.add(origin)
                self.unlinked.setdefault(self.stage, {})[origin] = missing["reason"]
                if self.stage == "members" and missing["reason"] == "unresolved":
                    self.skipped[self.stage] = "unresolved"
        if link:
            _require(set(keys) == result.keys() | gaps)
            if single_valued(link.link.definition, link.direction):
                _require(all(len(rows) <= 1 for rows in result.values()))
        return result

    def _verdict(self, result: RelatedVerdictResult):
        plan = self.plan
        _require(result.pages and not result.stop)
        first = result.pages[0]
        self._identity(first["receipt"], result.request_ids, first["release"], first["dataSnapshot"])
        missing = set()
        for page in result.pages:
            _require((page["release"], page["dataSnapshot"]) == self._snapshot)
            for row in page["items"]:
                pk = key(plan.collection.target, row["key"])
                _require(pk not in self.items and plan.related.check_item(row))
                self.items[pk] = row
            missing.update(key(plan.collection.target, r["key"]) for r in page["missingKeys"])
        _require(self.items.keys() | missing == self.members.keys() and not self.items.keys() & missing)
        # 整时长按单位截断。相差不到一整单位时仍由布尔原值决定后继集合。
        self.positive = tuple(pk for pk in self.members if pk in self.items and
                              self.items[pk]["outputs"][plan.related.output].get("value") is True)

    def accept(self, record: Record) -> None:
        """先核实当前动作的原件再推导后继。无符合项时不派发函数或附加读取。"""
        due = self._due
        _require(due is not None)
        if self.due is not due:
            return
        if isinstance(due, Invocation):
            _require(isinstance(record, RelatedVerdictResult))
            self._verdict(record)
        else:
            _require(isinstance(record, QueryGroup))
            context = self.plan.context if self.stage == f"extra/{len(self.plan.extra)}" else None
            try:
                found = self._objects(record)
            except QuantityGap as error:
                # 补名是最后一个独立动作。其回执缺项或同键异值时，不能抹掉先前已核的判断和关联方。
                if not context:
                    raise
                self.skip(str(error))
                return
            if self.stage == "origin":
                for pk, rows in found.items():
                    raw = rows[pk][column(self.plan.identifier)]
                    _require(isinstance(raw, str) and bool(raw.strip()))
                    if sep := self.plan.separator:
                        _, mark, raw = raw.rpartition(sep)
                        if not mark:
                            continue
                    if raw == self.plan.reference:
                        self.origin[pk] = rows[pk]
                if len(self.origin) > 1:
                    raise QuantityGap("batch_identifier")
            elif self.stage == "members":
                self.members = found.get(next(iter(self.origin)), {})
                if len(self.members) > 50:
                    raise QuantityGap("budget")
            elif self.stage.startswith("input/"):
                self._input(self.stage.split("/", 1)[1], found)
            else:
                self.associations[int(self.stage.split("/")[1])] = found
                if context:
                    self.names = self._names(context, found)
        self.groups[self.stage] = record
        self._due = self._next()
