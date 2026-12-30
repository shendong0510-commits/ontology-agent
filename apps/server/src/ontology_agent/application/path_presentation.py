"""只用本次已核实的逐笔判断与展示列组织回答。计数单位始终是事件，同一主体的多笔不能合并。"""

from collections import Counter
from dataclasses import dataclass

from ontology_agent.agent.grounding.ontology_retrieval import normalized

from .path_comparison import Key, Trace, combined
from .path_plan import PathPair, PathPlan


def missing_sources(pair: PathPair, left: Trace, right: Trace) -> list[str]:
    """只对当前仍有权限的比较项说明缺了哪一端，原件复核失败不能写成没有记录。"""
    return [route.label for route, path in ((pair.left, left), (pair.right, right)) if path.endpoint is None]


def distinct_labels(fields: dict[Key, list[tuple[str, str]]]) -> dict[Key, str]:
    """优先保留第一个获准的业务名称，重名才补下一列。没有可区分的显示值时不借用内部键或行号。"""
    choices = {}
    counts = Counter()
    for key, values in fields.items():
        labels = []
        for name, value in values:
            label = f"{labels[-1]}，{name} {value}" if labels else f"{name} {value}"
            labels.append(label)
        # 先用原显示值。首个非空值可能来自不同列，重名时保留带列名的候选。
        if values:
            labels.insert(0, values[0][1])
        counts.update({normalized(label) for label in labels})
        choices[key] = labels
    return {
        key: next((s for s in labels if counts[normalized(s)] == 1), "")
        for key, labels in choices.items()
    }


@dataclass(frozen=True, repr=False)
class EventLine:
    """逐笔标题与当次可查的两端依据。标题不足以区分事件时仍能说明变化，但不能收进排除组。"""

    title: str
    occurred: str
    identified: bool
    pairs: tuple[tuple[Trace, Trace, bool | None], ...]

    @property
    def changes(self) -> list[bool | None]:
        return [value for _, _, value in self.pairs]

    def role(self, mode: str) -> str:
        """一项足以命中时仍展开其他缺项。分别判断没有合并值，按各项自己的结论展示。"""
        if not self.identified:
            return "unresolved"
        changes = self.changes
        hit = True in changes if mode == "separate" else combined(changes, mode)
        if hit:
            return "primary"
        return "unresolved" if None in changes else "supporting"

    def statement(self, names: list[str], mode: str, decision: str) -> str:
        """只在同一笔的各项都有相同定论时合写。未决与失权仍要逐项说明。"""
        changes = self.changes
        if all(names) and None not in changes and len(set(changes)) == 1:
            joiner = " 的" if self.title[-1].isascii() else "的"
            both = "均" if len(names) > 1 else ""
            value = "有变化" if changes[0] else "未变化"
            return f"{self.title}{joiner}{'和'.join(names)}{both}{value}。"

        status = {True: "有变化", False: "相同", None: "未核实"}
        parts = [
            f"{name}{status[change]}" if name else "有一项无权查看"
            for name, change in zip(names, changes, strict=True)
        ]
        text = f"{self.title}，" + "，".join(parts) + "。"
        return text + decision if mode == "all" or None in changes else text


def source_gaps(plan: PathPlan, names: list[str], lines: list[EventLine]) -> list[str]:
    """只统计仍有权限说明的端点。同一笔事件的多项比较若共用一端，缺项也只计一次。"""
    gaps = ["有些关联记录当前无权查看。"] if lines and "" in names else []
    counts = Counter()
    for line in lines:
        missing = set()
        for pair, (left, right, change), name in zip(plan.pairs, line.pairs, names, strict=True):
            if name and change is None:
                missing.update(missing_sources(pair, left, right))
        counts.update(sorted(missing))
    return gaps + [f"{count} 笔{plan.label}未能核实“{source}”。" for source, count in counts.items()]


def summary(label: str, names: list[str], mode: str, lines: list[EventLine]) -> str:
    """起点已核实才统计。只要有缺项，就只说已证实的数量，不把未核实的记录算作没有变化。"""
    rows = [line.changes for line in lines]
    complete = all(None not in row for row in rows)
    count = f"{len(rows)} 笔{label}"
    if complete and not any(True in row for row in rows):
        return f"{count}的{'和'.join(names)}均未变化。"
    if mode == "separate":
        parts = []
        for name, changes in zip(names, zip(*rows, strict=True), strict=True):
            if not name:
                continue
            hits, missing = changes.count(True), changes.count(None)
            if hits:
                parts.append(f"{name}有 {hits} 笔变化")
            if missing:
                parts.append(f"{name}有 {missing} 笔未核实")
            elif not hits:
                parts.append(f"{name}均未变化")
        return f"逐项核对 {count}，" + "，".join(parts) + "。"

    decisions = [combined(row, mode) for row in rows]
    hits = decisions.count(True)
    identified = complete and all(line.identified for line in lines)
    if mode == "any":
        # 摘要只报变化笔数。具体哪几项变了由逐笔结论回答，不能从不同记录拼出同一笔的变化。
        if identified:
            return f"{count}中，{hits} 笔有变化。"
        if hits:
            return f"已核实 {hits} 笔{label}有变化。"
        if decisions.count(False):
            return f"已核实 {decisions.count(False)} 笔{label}没有变化。"
        return f"暂时无法确认哪些{label}有变化。"

    condition = "和".join(names) + "同时变化" if all(names) else "全部变化"
    if identified:
        amount = f"{hits} 笔" if hits else "没有一笔"
        return f"{count}中，{amount}的{condition}。"
    if hits:
        return f"已核实 {hits} 笔{label}的{condition}。"
    if decisions.count(False):
        return f"已核实 {decisions.count(False)} 笔{label}不符合“{condition}”。"
    return f"暂时无法确认哪些{label}符合“{condition}”。"
