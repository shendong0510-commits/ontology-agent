"""在交付依赖内找出可用限定编号定位的主体。只沿实际命中的单值关系走，保留取名所用的原件。"""

from collections import defaultdict
from dataclasses import dataclass, field

from .derive_facts import Measured
from .gap_reads import needs_check
from .object_sets import Key, ObjectSet
from .path_names import single_valued
from .read_result import Finding, chain


def subject(node, key):
    """在已核同一发布和快照的报告内标识一笔对象。这个标识不进入工作台。"""
    return node.owner.detail.ref, key


@dataclass(frozen=True, repr=False)
class TitleSource:
    """取名的查询、路径较深一端的实键和限定该笔来路的上游。"""

    fact: Finding
    node: ObjectSet
    key: Key
    anchor: tuple | None = None


@dataclass(frozen=True, repr=False)
class ComparisonLabel:
    """身份对照可用的一个称呼或区分值。普通区分值须连同发布列名展示。"""

    text: str
    proof: TitleSource
    field: str = ""
    label: str = ""


def distinguish(left, right, *, same):
    """优先取两端的真实名称。重名或缺名时只用两端同列的不同值区分，不能靠返回序号。"""
    first = next((c for c in left if not c.label), None)
    if same:
        return ((first,), (first,)) if first else ((), ())
    second = next((c for c in right if not c.label), None)
    if first and second and first.text != second.text:
        return (first,), (second,)
    other = {c.field: c for c in right}
    for a in left:
        b = other.get(a.field)
        if b and a.text != b.text:
            if first and second and first is not a and second is not b:
                return (first, a), (second, b)
            return (a,), (b,)
    if first and second:
        return (), ()
    return ((first,) if first else (), (second,) if second else ())


@dataclass(repr=False)
class TitleOptions:
    """同一主体重复出现在补查中时，保留各项原值的第一份来源。关联候选还须区分实键。"""

    direct: dict[str, TitleSource] = field(default_factory=dict)
    names: dict[str, TitleSource] = field(default_factory=dict)
    deadlines: dict[str, TitleSource] = field(default_factory=dict)
    linked: dict[tuple, TitleSource] = field(default_factory=dict)

    def choose(self):
        """只给没有直接显示名的主体补名。多个期限没有唯一用途时，仍可用确切的名称。"""
        if len(self.direct) > 1:
            # 直接展示列互有冲突时各用各自的原件，不能取一个补查值覆盖两者。
            return "", ()
        if len(self.direct) == 1:
            (caption, proof), = self.direct.items()
            return caption, (proof,)
        if len(self.names) == 1:
            (name, proof), = self.names.items()
            if len(self.deadlines) == 1:
                (at, timed), = self.deadlines.items()
                return f"{name} · {at}", (proof,) if timed is proof else (proof, timed)
            return name, (proof,)
        if len(self.linked) == 1:
            ((_, short), proof), = self.linked.items()
            return short, (proof,)
        return "", ()


def settled_links(facts):
    """已计入明细和已结清分笔不能给上级或经由上级的其他判断命名。"""
    done = set()
    for fact in facts:
        value = fact.result
        if isinstance(value, Measured):
            detail = value.binding.rule.detail_link.target.detail.ref
            for item in value.evidence.items:
                done.update((subject(fact.original, item.key), (detail, d.row.key)) for d in item.decisions
                            if d.included and d.row.origin == item.key)
        if fact.breakdown:
            for key, check in fact.breakdown.items:
                done.update((subject(value.parent, key), subject(value, p.key)) for p in check.parents
                            if not needs_check(p))
    return done


def title_path(fact):
    """上游仅保留能走到实际终点的行。早先查过但被筛掉的记录不能为另一笔提供标题。"""
    node = fact.result
    keys = set(node.keys)
    levels = []
    for layer in reversed(chain(node)):
        rows = {r.key: r for r in layer.rows if r.key in keys}
        levels.append((layer, rows))
        keys = {k for r in rows.values() for k in r.origins}
    return tuple(reversed(levels))


def aliases(fact, levels, scoped, settled):
    """从主体到限定编号的每一跳都须声明单值，不能用筛选后的命中数推断基数。

    向上、向下各看一遍，绝不借共享节点跳到旁支。按实际对象判重，同名的两笔仍是两个候选。
    """
    if not scoped:
        return
    # 同一类型在路径上重复出现时，不能用类型和实键唯一指定要展开的层。
    if len({n.owner.detail.ref for n, _ in levels}) != len(levels):
        return
    forward, backward = defaultdict(set), defaultdict(set)
    layers = {n.owner.detail.ref: n for n, _ in levels}
    for node, rows in levels[1:]:
        link, direction = node.via.link.definition, node.via.direction
        outgoing = single_valued(link, direction)
        incoming = single_valued(link, "forward" if direction == "reverse" else "reverse")
        # 另一笔缺关联或筛选未决不影响这笔已证实的单值边。未决子项只能阻断自己的起点。
        missing = set(node.unlinked)
        unresolved = {key for item in node.unknown for key in item.origins}
        unknown = set(node.unknown_keys)
        for row in rows.values():
            if row.key in unknown:
                continue
            child = subject(node, row.key)
            for key in row.origins:
                if key in missing:
                    continue
                parent = subject(node.parent, key)
                if outgoing and key not in unresolved:
                    forward[parent].add(child)
                if incoming:
                    backward[child].add(parent)
    for edges in (forward, backward):
        for start in edges:
            target = start
            while len(edges.get(target, ())) == 1:
                other, = edges[target]
                if (target, other) in settled:
                    break
                target = other
                if target in scoped:
                    top, end = (start, target) if edges is forward else (target, start)
                    yield start, target, TitleSource(fact, layers[end[0]], end[1], top)
