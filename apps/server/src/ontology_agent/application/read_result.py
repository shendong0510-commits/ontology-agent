"""会话内的已核事实与依赖。模型只认识临时编号，执行和回看始终使用真正签发的集合与计算。"""

from collections import Counter
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import CatalogRef, DefinitionDetail
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.window_rule import time_comparisons, time_inputs
from ontology_agent.domain.selection import DefinitionRef

from .derive_compare import Origin, _origins, _shared
from .derive_facts import Compared, Evaluated, Measured, Source
from .local_names import OutputRef
from .object_sets import Key, ObjectSet, ObjectSets, verified_filters
from .set_filters import SetFilter

if TYPE_CHECKING:
    from .derive_breakdown import Breakdown


def selectable(result, output: OutputRef) -> bool:
    """只接受本次函数实际核过的布尔输出。空主体没有判断记录，按签发时的规则能力核对。"""
    if not isinstance(result, Evaluated) or output.function != DefinitionRef(*result.rule.function.ref):
        return False
    body = result.rule.rule
    spec = body["outputs"].get(output.key)
    if not spec or spec["type"] != "boolean" or spec.get("label") != output.label:
        return False
    if result.items:
        return all(output.key in row["outputs"] for row in result.items)
    if result.related:
        return output.key == result.related.output
    return bool(time_comparisons(body, time_inputs(body), output=output.key))


@dataclass(frozen=True, repr=False)
class ResultSelection:
    """保留判断原件中的三组实键。后续关系可能合并或筛掉行，不能从终点反推名单。"""

    terms: tuple[tuple[OutputRef, bool], ...]
    matched: tuple[Key, ...]
    excluded: tuple[Key, ...]
    unknown: tuple[Key, ...]
    attributes: tuple[SetFilter, ...] = ()

    @classmethod
    def apply(cls, result: Evaluated, terms, selected: tuple[Key, ...]):
        """执行与回看共用同一份逐键判断。合取中只要一项已证不符，其他缺项不影响排除。"""
        if not terms or any(not selectable(result, ref) for ref, _ in terms):
            raise QuantityGap("wrong_output")
        if len(dict(terms)) != len(terms) or any(type(value) is not bool for _, value in terms):
            raise QuantityGap("invalid_output_condition")
        allowed = set(selected or result.source.keys)
        if not allowed <= set(result.source.keys):
            raise QuantityGap("invalid_items")
        matched, excluded, unknown = [], [], []
        for key, row in zip(result.source.keys, result.items, strict=True):
            if key not in allowed:
                continue
            pending = False
            for ref, expected in terms:
                cell = row["outputs"][ref.key]
                if cell.get("unknown") is True:
                    pending = True
                elif type(cell.get("value")) is not bool:
                    raise QuantityGap("incomplete")
                elif cell["value"] is not expected:
                    excluded.append(key)
                    break
            else:
                (unknown if pending else matched).append(key)
        return cls(terms, tuple(matched), tuple(excluded), tuple(unknown))

    def restrict(self, source: ObjectSet, result: ObjectSet) -> ResultSelection | None:
        """属性条件在规则之后执行。只按同一起点的实查结果缩小命中组，不按下游条数推断。"""
        start = next((n for n in chain(result) if n.parent is source.parent), None)
        if (not start or start.owner != source.owner or len(start.groups) < len(source.groups)
                or any(a is not b for a, b in zip(start.groups, source.groups))
                or start.where[:len(source.where)] != source.where):
            return None
        filters = start.where[len(source.where):]
        kept = set(start.keys)
        if not kept.issubset(self.matched) or not verified_filters(start, candidates=self.matched, filters=filters):
            return None
        if not filters:
            return self
        # 仅规则命中的行才参加这次属性筛选。两次未决合并，但不把以前范围内的未知行再计一遍。
        pending = set(start.unknown_keys)
        remaining = kept | pending
        return replace(self, attributes=filters, matched=tuple(k for k in self.matched if k in kept),
                       excluded=self.excluded + tuple(k for k in self.matched if k not in remaining),
                       unknown=self.unknown + tuple(k for k in self.matched if k in pending))


@dataclass(frozen=True, repr=False)
class Finding:
    """每次成功操作取得的原件。依赖记录用过哪些集合，不依赖回答里是否同时列出这些集合。"""

    handle: str
    result: ObjectSet | Measured | Evaluated | Compared
    requires: tuple[str, ...] = ()
    columns: tuple[DefinitionRef, ...] = ()
    # 保留实际参与比较的两列或量的角色，供回看逐侧复算。
    operands: tuple = ()
    # 只有显式点选部分记录才标记子集。函数条件的完整命中名单和额外的选行范围分开保存。
    subset: bool = False
    selected: tuple[Key, ...] = ()
    comparison_source: ObjectSet | None = None
    # 分解保留获准的分笔集合，补证页和计算另存。这样继续查仍从分笔的实键和原有授权出发。
    breakdown: Breakdown | None = None
    selection: ResultSelection | None = None

    @property
    def groups(self):
        if self.breakdown:
            return (*self.result.groups, *self.breakdown.groups)
        return self.result.groups

    @property
    def kind(self) -> str:
        if self.breakdown:
            return "compare"
        return {ObjectSet: "read_set", Measured: "measure", Evaluated: "evaluate", Compared: "compare"}[type(self.result)]

    @property
    def original(self) -> ObjectSet | None:
        """返回可逐项追溯的原主体，不能把聚合用的明细或共享量当作查询起点。"""
        if isinstance(self.result, Compared):
            return self.comparison_source
        return self.result if isinstance(self.result, ObjectSet) else self.result.source.original

    @property
    def subject(self) -> CatalogRef | None:
        return self.original.owner.detail.ref if self.original else None

    @property
    def origin(self) -> str | None:
        """上游引用由终点结果派生，原结果仍保留全部筛选和关联依据。普通结果没有此编号。"""
        return self.handle.partition(".")[0] if "." in self.handle else None

    def origins(self, sets: ObjectSets | None = None) -> tuple[Finding, ...]:
        """按原路径次序签发命中行的上游集合。历史复核用同一算法重算，不重新读取或签发。"""
        leaf = self.result
        if (self.kind != "read_set" or self.origin or not leaf.parent or not leaf.rows
                or self.selection and self.selection.unknown):
            return ()
        path = chain(leaf)
        if leaf.has_unknown:
            return ()
        for node in path[1:]:
            # 同一终点可有多笔真实来路。缺少其中一段时，不能把已知部分当作全部来源。
            parents = set(node.parent.keys)
            if node.gaps or any(not row.origins or not parents.issuperset(row.origins) for row in node.rows):
                return ()
        occurrences = Counter(node.owner.name for node in path)
        return tuple(
            Finding(f"{self.handle}.{i}", self.level(node.owner.name, sets), (self.handle,), self.columns,
                    subset=self.subset)
            for i, node in enumerate(path[:-1], 1) if occurrences[node.owner.name] == 1
        )

    def level(self, owner: str, sets=None) -> ObjectSet:
        """按发布归属取路径中的一层。下游条件仅保留有真实命中边的上游，不能按位置配对。"""
        leaf = self.result
        if not isinstance(leaf, ObjectSet):
            raise QuantityGap("wrong_owner")
        if leaf.owner.name == owner:
            return leaf
        path = chain(leaf)
        candidates = [i for i, node in enumerate(path) if node.owner.name == owner]
        if not candidates:
            raise QuantityGap("wrong_owner")
        if len(candidates) != 1:
            raise QuantityGap("ambiguous")
        pos = candidates[0]
        target = path[pos]
        if leaf.has_unknown or any(n.gaps for n in path[pos + 1:]):
            # 关联不全时不能从命中行反推所有起点。仍可用单独读取的完整上游。
            raise QuantityGap("incomplete_origin")
        links = leaf.ancestors(target)
        wanted = {key for group in links.values() for key in group}
        if wanted == set(target.keys):
            return target
        if sets is None:
            # 历史复核在核完原件后重算同一子集，不向已结束的会话申请新签发。
            return target.restrict(tuple(wanted))
        subset = sets.subset(target, tuple(wanted))
        if isinstance(subset, str):
            raise QuantityGap(subset)
        return subset

    def operand(self, column=None, *, sets=None):
        """按比较列所在层取已核实的操作数。执行和回看共用同一个来源解析过程。"""
        if not isinstance(self.result, ObjectSet):
            return self.result
        node = self.level(column.definition["objectType"], sets) if isinstance(column, DefinitionDetail) else self.result
        return Source.from_set(node)


def relied_on(facts: dict[str, Finding], requested: tuple[str, ...]) -> tuple[Finding, ...]:
    """依赖只能指向更早发出的引用。一次逆序扫描保留所有传递来源，交付顺序仍由用户目标决定。"""
    needed = set(requested)
    selected = []
    for handle, fact in reversed(facts.items()):
        if handle in needed:
            needed.remove(handle)
            needed.update(fact.requires)
            selected.append(fact)
    if needed:
        raise ValueError("missing_source")
    return tuple(reversed(selected))


def column_key(column: DefinitionDetail) -> str:
    return column.ref.ref.partition(".")[2]


def chain(leaf: ObjectSet) -> tuple[ObjectSet, ...]:
    """按真正取数的先后次序遍历。补列复用同一对象，不额外构造一层关系。"""
    links = []
    while leaf is not None:
        links.append(leaf)
        leaf = leaf.parent
    return tuple(reversed(links))


def _align_operand(operand: Source | Measured | Evaluated, other: Source):
    """按真实来路核对共同上游。只在比较副本中缩小分组范围，保留原有计算、关联和缺项。"""
    source = operand if isinstance(operand, Source) else operand.source
    if not source.origins or not source.original:
        return operand
    peers = {(o.owner.detail.ref, o.receipt): o for o in _origins(other) if o.receipt}
    path = chain(source.original)

    def align_origin(origin: Origin) -> Origin:
        peer = peers.get((origin.owner.detail.ref, origin.receipt))
        if not peer or peer.owner != origin.owner or not peer.keys:
            return origin
        wanted = set(peer.keys)
        if not wanted < set(origin.keys):
            return origin
        root = None
        for node in path:
            if root is None:
                if (node.owner == origin.owner and node.groups[-1].result.receipt == origin.receipt
                        and node.keys == origin.keys):
                    root = node
                continue
            # 未关联不能证明上游不符合筛选。已核范围之后的缺项则仍由原始 links 逐笔报告。
            if node.gaps or node.has_unknown:
                break
            if {k for keys in node.ancestors(root).values() for k in keys} == wanted:
                return replace(origin, keys=peer.keys)
        return origin

    origins = tuple(map(align_origin, source.origins))
    if origins == source.origins:
        return operand
    updated = replace(source, origins=origins)
    return updated if isinstance(operand, Source) else replace(operand, source=updated)


def comparison_operands(left: Finding, right: Finding | None, fields: tuple, sets: ObjectSets | None = None):
    """跨层或分支比较都按签发来源对齐。独立查询保留各自的全部起点，不能取交集。"""
    # 缺值行可能改变总量、共享分配甚至对账方向，不能把已命中部分当作完整操作数。
    if any(f.original.has_unknown for f in (left, right) if f and f.original):
        raise QuantityGap("incomplete")
    lhs = left.operand(fields[0], sets=sets)
    rhs = right.operand(fields[1], sets=sets) if right else None
    a, b = (v.source if isinstance(v, (Measured, Evaluated)) else v for v in (lhs, rhs))
    if not isinstance(a, Source) or not isinstance(b, Source):
        return lhs, rhs
    return _align_operand(lhs, b), _align_operand(rhs, a)


def comparison_source(result: Compared, left, right, sets: ObjectSets) -> ObjectSet | None:
    """沿核算使用的共同来源回到签发集合。只排除共享行和存在未决关联的主体，其他逐项结果仍能跟进。"""
    if result.op == "total" or right is None:
        return None
    sides = tuple(v if isinstance(v, Source) else v.source for v in (left, right))
    shared = _shared(*sides)
    keys = {c.key for c in result.items if c.key is not None}
    roots = []
    for source, origin in zip(sides, shared, strict=True):
        root, pending = origin.trace(source)
        if root is None:
            return None
        roots.append(root)
        keys.difference_update(pending)
    if not keys:
        return None
    # 两侧的主体类型与完整键集已由比较核过，沿左侧原件续查，回看仍同时保留两侧。
    if keys == set(roots[0].keys):
        return roots[0]
    chosen = sets.subset(roots[0], tuple(keys))
    if isinstance(chosen, str):
        raise QuantityGap(chosen)
    return chosen
