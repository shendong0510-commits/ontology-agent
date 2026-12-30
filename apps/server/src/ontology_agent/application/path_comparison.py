"""从原始记录逐步核实单值路径。签发下一步和回看时用同一份来源映射，不能把两张名单直接比较。"""

from dataclasses import dataclass

from ontology_agent.adapters.platform import LinkStep, ObjectType
from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import event_instant

from .anchored_quantity import QueryGroup
from .measure_lookup import key
from .path_plan import PathPlan, PathRoute
from .published_event import EventIntent
from .range_lookup import watermark_gap


type Key = str | int
type Prefix = tuple[tuple[str, str], ...]


def _prefix(route: PathRoute) -> Prefix:
    """同一计划固定目录、授权与方向。相同起点沿同一前缀只需要一份原件。"""
    return tuple((step.link.ref.ref, step.direction) for step in route.steps)


def branches(plan: PathPlan) -> dict[Prefix, LinkStep]:
    """父级在前，先从公共起点查明各个实际键集，再决定是否需要下一跳。"""
    result = {}
    for pair in plan.pairs:
        for route in (pair.left, pair.right):
            path = _prefix(route)
            for i, step in enumerate(route.steps, 1):
                result[path[:i]] = step
    return dict(sorted(result.items(), key=lambda item: len(item[0])))


def _require(ok: bool) -> None:
    if not ok:
        raise QuantityGap("path_incomplete")


@dataclass(frozen=True, repr=False)
class Trace:
    """标出每一跳的原件。缺项原件可以说明未决，但不能提供一个用于比较的空键。"""

    endpoint: Key | None
    sources: tuple[tuple[int, dict | None], ...]


class PathIndex:
    """只在一次比较中建索引。每组按来源键保存命中或明确缺项，多对一仍保留所有来源。"""

    def __init__(self, plan: PathPlan, intent: EventIntent):
        self.plan, self.intent = plan, intent
        self.steps = branches(plan)
        self.permissions = {ref.ref: rights for ref, rights in plan.permissions}
        self.pending = [(), *self.steps]
        self.at: dict[Prefix, int] = {}
        self.maps: list[dict[Key, dict | None]] = []
        self.groups: list[QueryGroup] = []
        self._used = {}
        self._rights = {}
        self._facts = {}
        self._requests = set()
        self._receipts = set()
        self.due = self._next()

    def _next(self):
        """只有上一步确实返回的键能继续。不同路径汇合后还要核实实际键集相同才能共用。"""
        plan = self.plan
        while self.pending:
            prefix = self.pending[0]
            if not prefix:
                return plan.owner, plan.columns[plan.owner.name], None, None, plan.where
            parent = prefix[:-1]
            start = self.steps[parent].target if parent else plan.owner
            link = self.steps[prefix]
            rows = self.maps[self.at[parent]] if parent in self.at else {}
            keys = tuple(dict.fromkeys(key(start, row["key"]) for row in rows.values() if row is not None))
            if keys:
                if len(keys) > 500:
                    raise QuantityGap("budget")
                # 下游不继承起点所属类型的筛选。列由同一次逐类型授权固定，不合并成更大的投影。
                where = None if parent else plan.where
                columns = plan.columns[link.target.name]
                signature = (start.detail.ref, link.link.ref, link.direction, frozenset(keys),
                             tuple(d.ref for d in columns), bool(where))
                if signature not in self._used:
                    self._used[signature] = len(self.groups)
                    return start, columns, keys, link, where
                self.at[prefix] = self._used[signature]
            self.pending.pop(0)
        return None

    def _check_page(self, group: QueryGroup, page, target: ObjectType) -> None:
        """每个类型独立核对行权和时间。同一类型跨路径的可见范围也必须一致。"""
        types = {group.start.name, target.name}
        _require(not (page.issues or page.withheld))
        _require(len(page.row_scope) == len(types) and {r["objectType"] for r in page.row_scope} == types)
        _require(len(page.freshness) == len(types) and {w["objectType"] for w in page.freshness} == types)
        for row in page.row_scope:
            name = row["objectType"]
            _require(self._rights.setdefault(name, row) == row)
            if row["rows"] == "all" and self.permissions[name].global_rows:
                continue
            _require(row["rows"] == "plants" and row.get("plants") == [self.intent.plant])
        for water in page.freshness:
            _require(not watermark_gap(water, event_instant(self.intent.as_of), self.intent.review_cutoff))

    def accept(self, group: QueryGroup) -> None:
        """核对请求、清单和完整原件。缺项与实际命中必须不重叠且覆盖全部请求键。"""
        _require(self.due is not None)
        start, columns, keys, link, where = self.due
        _require(same_record(group, QueryGroup(start, keys or (), columns, group.result, link, where)))
        result = group.result
        try:
            _original(result, link is not None)
        except (ValueError, TypeError, KeyError) as error:
            raise QuantityGap("path_incomplete") from error
        _require(result.receipt not in self._receipts and self._requests.isdisjoint(result.request_ids))
        self._receipts.add(result.receipt)
        self._requests.update(result.request_ids)
        first = (self.groups[0] if self.groups else group).result.pages[0]
        target = link.target if link else start
        names = {d.ref.ref.partition(".")[2] for d in columns}
        found = {}
        for page in result.pages:
            _require((page.release, page.data_snapshot) == (first.release, first.data_snapshot))
            self._check_page(group, page, target)
            for row in page.items:
                pk = key(target, row["key"])
                origin = key(start, row["from"]) if link else pk
                props = row["properties"]
                _require(origin not in found and row["objectType"] == target.name and props.keys() == names)
                # 同一清单、相同投影下，同一对象不能在另一条路径上出现冲突的附带状态。
                _require(same_record(self._facts.setdefault((target.name, pk), props), props))
                if not link:
                    at = event_instant(props[self.plan.actual.ref.ref.partition(".")[2]])
                    _require(at is not None and event_instant(where[1].value) <= at <= event_instant(self.intent.as_of))
                found[origin] = row
            for gap in (*page.missing_keys, *page.unlinked):
                origin = key(start, gap["key"])
                _require(link is not None and origin not in found)
                found[origin] = None
        if link:
            _require(set(keys) == found.keys())
        self.at[self.pending.pop(0)] = len(self.groups)
        self.maps.append(found)
        self.groups.append(group)
        self.due = self._next()

    def trace(self, origin: Key, route: PathRoute, verified: set[int]) -> Trace:
        """按原始事件逐跳追踪。回看时跳过已撤回页组，不用另一条路径上的同名显示值补证。"""
        path = _prefix(route)
        sources = []
        for depth, step in enumerate(route.steps, 1):
            index = self.at.get(path[:depth])
            if index not in verified:
                return Trace(None, tuple(sources))
            row = self.maps[index][origin]
            sources.append((index, row))
            if row is None:
                return Trace(None, tuple(sources))
            origin = key(step.target, row["key"])
        return Trace(origin, tuple(sources))

    def compare(self, origin: Key, verified: set[int]) -> tuple[tuple[Trace, Trace, bool | None], ...]:
        """两路终点类型已由同版声明绑定，唯有各自到达唯一终点才比较标准键。"""
        result = []
        for pair in self.plan.pairs:
            left = self.trace(origin, pair.left, verified)
            right = self.trace(origin, pair.right, verified)
            known = left.endpoint is not None and right.endpoint is not None
            result.append((left, right, left.endpoint != right.endpoint if known else None))
        return tuple(result)

    def outcomes(self) -> tuple:
        """在本次派发结束时登记逐项结果，回看时从相同原件重新计算。"""
        _require(not self.pending and bool(self.groups))
        verified = set(range(len(self.groups)))
        return tuple(
            (origin, tuple(result for _, _, result in self.compare(origin, verified)))
            for origin in self.maps[0]
        )


def combined(changes: list[bool | None], mode: str) -> bool | None:
    """任一项只需一个肯定，全部变化只需一个反例即可否定。缺失值不能按相同处理。"""
    if mode == "separate":
        return changes[0] if len(changes) == 1 else None
    decisive = mode == "any"
    if decisive in changes:
        return decisive
    return None if None in changes else not decisive
