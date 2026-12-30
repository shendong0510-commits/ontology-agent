"""把一条已重核断言的原件按真实查询来路排成一条路径。不能完整串联时只展示原件。"""

from collections import defaultdict

from .interactive_values import Record, Statement


def evidence_path(line: Statement, refs: dict[Record, str]) -> list[dict] | None:
    """引用表跨断言复用。只从当前证据取对象与父边，规则、算式和空页不能补齐缺失的一跳。"""
    children = defaultdict(list)
    seen = set()
    for record in dict.fromkeys(line.evidence):
        if not record.source:
            continue
        ref = refs.get(record)
        if not record.hop or not isinstance(ref, str) or not ref.strip() or ref in seen:
            return None
        seen.add(ref)
        children[record.hop.parent_receipt].append(record)

    path, focus = [], []
    subjects, matched = set(line.subjects), set()
    parent, previous = None, set()
    while rows := children.pop(parent, None):
        hop = rows[0].hop
        # 同一查询可以返回多笔，但同一上游分出的不同查询不能拼接成一层。
        if any(r.hop.receipt != hop.receipt or (parent is not None and not r.hop.parents) for r in rows):
            return None
        # 本层的父键须恰好覆盖上一层。漏掉分笔或夹入旁支时，不能只画出碰巧能连上的部分。
        current = {r.source for r in rows}
        if len(current) != len(rows) or {p for r in rows for p in r.hop.parents} != previous:
            return None
        # 单笔沿用已核验的“类型 · 名称”，多笔仅用类型，数量取该层对应的实际记录数。
        label = rows[0].title if len(rows) == 1 else hop.label
        if not label.strip() or "\x00" in label:
            return None
        layer = dict(label=label, refs=[refs[r] for r in rows])
        path.append(layer)
        if hits := current & subjects:
            focus.append(layer)
            matched.update(hits)
        parent, previous = hop.receipt, current

    if children or len(path) < 3 or matched != subjects:
        return None
    if len(focus) == 1:
        focus[0]["focus"] = True
    return path
