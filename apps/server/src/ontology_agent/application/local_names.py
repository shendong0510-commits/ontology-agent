"""从完整可见目录挑选能共同解释原话的定义。局部表只给模型提议语义，不能用来排除其他读法。"""

import json
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef


@dataclass(frozen=True, repr=False)
class OutputRef:
    """同名输出可能分属不同函数。稳定键仅供本机按发布版本复核，绝不作为显示名。"""

    function: DefinitionRef
    key: str
    label: str


@dataclass(frozen=True, repr=False)
class MeasureResultRef:
    """结果按签发查询和结果类型区分。label 只用于核对本次发布的名称，不能代替归属。"""

    query: DefinitionRef
    part: Literal["difference", "balance"]
    label: str


type LocalRef = DefinitionRef | OutputRef | MeasureResultRef


def source_ref(ref: LocalRef) -> DefinitionRef:
    """派生名称在目录中没有独立定义，复核必须回到原函数或口径。"""
    if isinstance(ref, OutputRef):
        return ref.function
    if isinstance(ref, MeasureResultRef):
        return ref.query
    return ref


@dataclass(frozen=True, repr=False)
class _Entry:
    """parents 保持发布声明的归属或起止顺序，不按提问方向改写。"""

    ref: LocalRef
    kind: str
    name: str
    aliases: tuple[str, ...]
    parents: tuple[DefinitionRef, ...]
    scoped: bool = False
    directions: tuple[tuple[str, str], ...] = ()

    def project(self, numbers: dict[LocalRef, int]) -> dict:
        """白名单投影。即使关系没有显示名也只给临时端点，不能回填 API 名。"""
        result = dict(n=numbers[self.ref], kind=self.kind, name=self.name, aliases=self.aliases)
        if self.kind == "linkType":
            result["from"], result["to"] = (numbers[parent] for parent in self.parents)
            result.update(self.directions)
        elif self.parents:
            result["owner"] = numbers[self.parents[0]]
        return result


def _entries(rows: dict[CatalogRef, dict], kinds: tuple[str, ...]) -> dict[LocalRef, _Entry]:
    """只允许本次获准的种类参与投影。登记查询没有所属对象，不从名字或参数猜归属。"""
    types = {r.ref: DefinitionRef(*r) for r in rows if r.kind == "objectType"}
    entries = {}
    for key, row in rows.items():
        kind = key.kind
        if kind not in kinds or kind not in ("objectType", "property", "function", "linkType", "query"):
            continue
        name, aliases = row.get("name", ""), row.get("aliases", [])
        if (
            type(name) is not str or type(aliases) is not list
            or any(type(a) is not str or not a.strip() for a in aliases)
        ):
            raise ValueError("invalid_name")
        ref = DefinitionRef(*key)
        parents = ()
        if kind == "linkType":
            parents = (types[row["from"]], types[row["to"]])
        elif kind in ("property", "function"):
            parents = (types[row["objectType"]],)
        if not name.strip() and not aliases and kind in ("property", "query"):
            continue
        scoped = kind == "objectType" and bool(row.get("scopedIdentifier"))
        entries[ref] = _Entry(ref, kind, name, tuple(aliases), parents, scoped)
        if kind != "function":
            continue
        for output, field in row.get("outputs", {}).items():
            label = field.get("label")
            if field.get("type") != "boolean" or type(label) is not str or not label.strip():
                continue
            if type(output) is not str or not output.strip():
                raise ValueError("invalid_output")
            stable = OutputRef(ref, output, label)
            entries[stable] = _Entry(stable, "output", label, (), (ref,))
    return entries


def _anchor_groups(
    question: str, labels: dict[str, set[LocalRef]], *, require_word: bool = False, prefer_exact: bool = False,
) -> tuple[set[LocalRef], list[set[LocalRef]]]:
    """全名命中与每处独立片段分开交回。一个片段反复出现在不同列名里，仍然只是一处依据。"""
    text = normalized(question)
    exact, partial = set(), defaultdict(set)
    for label in labels:
        if label in text:
            exact.add(label)
            continue
        matcher = SequenceMatcher(None, label, text, autojunk=False)
        # v7 的端名可能恰好占用输出名的一段。还要检查其余独立片段，不能把整项判断一并排掉。
        matches = matcher.get_matching_blocks() if prefer_exact else (matcher.find_longest_match(),)
        for match in matches:
            part = label[match.a:match.a + match.size]
            # 含数量的提议不能因数字恰好出现在列名末尾就拉入另一对象。完整名称命中仍照常保留。
            if sum(c.isalnum() for c in part) >= 2 and (not require_word or any(c.isalpha() for c in part)):
                partial[part].add(label)
    hits = exact.union(partial)
    groups = []
    for part, names in partial.items():
        if not (prefer_exact and part in exact) and not any(part != other and part in other for other in hits):
            groups.append({ref for name in names for ref in labels[name]})
    return {ref for label in exact for ref in labels[label]}, groups


def _anchors(
    question: str, labels: dict[str, set[LocalRef]], *, require_word: bool = False, prefer_exact: bool = False,
) -> set[LocalRef]:
    """旧协议与执行前的词面核对沿用全部命中，不因第七版的投影预算裁掉候选。"""
    exact, groups = _anchor_groups(question, labels, require_word=require_word, prefer_exact=prefer_exact)
    return exact.union(*groups)


def _render(
    question: str, entries: dict[LocalRef, _Entry], refs: set[LocalRef], partial: bool, max_names: int, max_bytes: int,
    *, by_owner: bool = False,
) -> tuple[str, tuple[LocalRef, ...]] | None:
    """每张表从头编号。实际编码后再验字节上限，所有归属必须在同一张表中。"""
    if not refs or len(refs) > max_names:
        return None
    # 内部键仅用于给已整组选定的同名项稳定编号，不参与截断或写入投影。
    def order(ref):
        entry = entries[ref]
        owner = source_ref(ref)
        key = ref.key if isinstance(ref, OutputRef) else ref.part if isinstance(ref, MeasureResultRef) else ""
        return entry.kind, normalized(entry.name), owner.ref, key

    def hierarchy(ref):
        # 对象后紧跟它的口径、输出和列。关系有两个端点，单列在末尾，按发布方向重新引用。
        entry = entries[ref]
        if entry.kind == "linkType":
            return (1, *map(order, entry.parents), order(ref))
        if entry.kind == "objectType":
            return (0, order(ref))
        root = source_ref(ref)
        owner, = entries[root].parents
        return (0, order(owner), order(root), () if ref == root else order(ref))

    ordered = tuple(sorted(refs, key=hierarchy if by_owner else order))
    numbers = {ref: n for n, ref in enumerate(ordered, 1)}
    names = [entries[ref].project(numbers) for ref in ordered]
    data = dict(question=question, names=names, partial=partial or len(refs) < len(entries))
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (payload, ordered) if len(payload.encode()) <= max_bytes else None


def _select(
    question: str, entries: dict[LocalRef, _Entry], partial: bool, max_names: int, max_bytes: int,
    *, groups: dict[DefinitionRef, set[DefinitionRef]] | None = None,
    values: set[DefinitionRef] | None = None,
    anchors: set[LocalRef] | None = None,
    by_owner: bool = False,
) -> tuple[str, tuple[LocalRef, ...]] | str:
    """先保留整组必要依据，再按组尝试补充未命中名称的操作与类型。组内没有截断或择一。"""
    labels = defaultdict(set)
    related = defaultdict(set)
    # v5 沿用整组扩展。v6 把词面竞争与口径内部依赖分开，避免由单位等通用列名跨对象扩散。
    competitors = related if groups is None else defaultdict(set)
    links = []
    # 同一口径必须连同定位主体所需的小组入表。这些依赖不属于外发的 owner 字段。
    for ref, group in (groups or {}).items():
        related[ref].update(group)
    for ref, entry in entries.items():
        for value in (entry.name, *entry.aliases):
            if label := normalized(value):
                labels[label].add(ref)
        related[ref].update(entry.parents)
        if entry.kind in ("output", "result") or entry.kind == "function" and groups is None:
            related[entry.parents[0]].add(ref)
        if entry.kind == "linkType":
            links.append(entry)
    for peers in labels.values():
        for ref in peers:
            competitors[ref].update(peers)

    def close(seed: set[LocalRef], *, value_group: set[DefinitionRef] | None = None) -> set[LocalRef]:
        """同名项、父项和兄弟输出均须一起进入。仅从命中端补一跳有范围简称的起点。"""
        result = set()

        def include(refs, graph=related):
            pending = list(refs)
            while pending:
                ref = pending.pop()
                if ref not in result:
                    result.add(ref)
                    pending.extend(graph[ref])

        if groups is not None:
            # 完整名称和别名命中的口径、属性等都要保留竞争；第二步只沿已声明的归属补足依赖。
            include(seed, competitors)
            seed, result = result, set()
        include(seed)
        if value_group:
            # 搜索列与单位只沿本端补齐。另有同名口径时保留竞争，但不沿普通同名列递归到其它对象。
            include(value_group)
            include(r for ref in value_group for r in competitors[ref] if entries[r].kind == "measure")
        grouped = value_group or groups is not None and not groups.keys().isdisjoint(seed)
        if grouped:
            # 单值上游已按方向选入。另有判断所求时，才为相应的函数补范围起点。
            scope = {
                entries[ref.function if isinstance(ref, OutputRef) else ref].parents[0]
                for ref in seed if entries[ref].kind in ("function", "output")
            }
        else:
            scope = result
        neighbors = set()
        for edge in links:
            a, b = edge.parents
            if a in scope and entries[b].scoped or b in scope and entries[a].scoped:
                neighbors.add(edge.ref)
        include(neighbors)
        # 补齐同端点竞争。仅因另一个对象的原值同名而保留其归属，并不意味着要沿多值边查到它。
        if grouped:
            pairs = {frozenset(edge.parents) for edge in links if edge.ref in result}
            include(edge.ref for edge in links if frozenset(edge.parents) in pairs or set(edge.parents) <= seed)
        else:
            include(edge.ref for edge in links if set(edge.parents) <= result)
        return result

    def render(refs: set[LocalRef]) -> tuple[str, tuple[LocalRef, ...]] | None:
        return _render(question, entries, refs, partial, max_names, max_bytes, by_owner=by_owner)

    if anchors is None:
        anchors = _anchors(question, labels, require_word=groups is not None)
    elif not anchors:
        # 仅 v7 在无词面依据时先给完整类型概况，再整组补充操作，最后才是输出。
        # 这里不从类型沿关系扩张，也不把某个口径的依赖当成本轮已有的限定。
        types = {r for r, entry in entries.items() if entry.kind == "objectType"}
        overview = types | {r for r, e in entries.items() if e.kind in ("measure", "function")}
        outputs = {r for r, e in entries.items() if e.kind == "output"}
        return render(overview | outputs) or render(overview) or render(types) or "limit"
    required = close(anchors, value_group=values)
    chosen = render(required)
    if required and not chosen:
        return "limit"
    if values or groups and groups.keys() & required:
        # 已选主体和上游都在表内，余量不用于填充无关函数、关系或其他对象。
        return chosen
    for kind in ("measure", "function", "query", "objectType", "linkType"):
        group = {ref for ref, entry in entries.items() if entry.kind == kind}
        if group - required:
            # 不重复从已补入的范围起点扩展第二跳。
            trial = required | close(group)
            if expanded := render(trial):
                required, chosen = trial, expanded
    return chosen or "limit"


def project_names(
    question: str, rows: dict[CatalogRef, dict], kinds: tuple[str, ...], max_names: int, max_bytes: int,
) -> tuple[str, tuple[LocalRef, ...]] | str:
    """返回实际待核准的输入和同序本地表。缺归属、脏元数据或限额不足均不发送。"""
    if any(type(n) is not int or n < 1 for n in (max_names, max_bytes)):
        return "limit"
    try:
        entries = _entries(rows, kinds)
        if not entries:
            return "incomplete"
        # 即使所有顶层名称都能发送，缺少显示名或非布尔输出也使模型看到的声明不完整。
        partial = any(DefinitionRef(*r) not in entries for r in rows) or (
            sum(len(row.get("outputs", {})) for ref, row in rows.items() if ref.kind == "function")
            != sum(entry.kind == "output" for entry in entries.values())
        )
        return _select(question, entries, partial, max_names, max_bytes)
    except (AttributeError, KeyError, ValueError, TypeError):
        return "incomplete"
