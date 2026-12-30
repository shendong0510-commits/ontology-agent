"""在当前表中还原整批提议。换表时只保留已看定义和必须继续交代的所求、限定与陈述。"""

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace

from ontology_agent.adapters.models.available import (
    FACT_VERSIONS, ROUTE_COMPARE, ROUTE_ISSUES, ROUTE_TARGET, TARGET_KINDS, followup_refs,
)
from ontology_agent.adapters.models.protocol import (
    COMPLETE_VERSIONS, CONCISE_VERSIONS, DECLARED_VERSIONS, EXECUTABLE_VERSIONS, FINISH_VERSIONS,
    COMPARISON_VERSIONS, ELIGIBLE_VERSIONS, INLINE_VERSIONS, OBJECT_VERSIONS, SEMANTIC_VERSIONS, UNIFIED_VERSIONS,
    V33, V38, NARROW_VERSIONS,
)
from ontology_agent.adapters.platform import CatalogRef, DefinitionResult, MeasureItem
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.query_understanding import resolve_mentions
from ontology_agent.agent.grounding.semantic_binding import _CLOCK
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .comparison_recovery import ComparisonIntent, comparison_intent, recover_comparison
from .discovery_binding import bind_discovery, missing_comparison
from .discovery_protocol import DiscoveryInput
from .goal_intake import _CLAUSE, _uncovered
from .grounding import InitialTask
from .inline_goals import (
    _NEGATION, _focus_piece, _occurrence, aligned_goals, judgment_scope, locate_quote, predicate_covers, restore_inline,
)
from .local_goals import ProposedGoal, ProposedPath
from .local_names import LocalRef, MeasureResultRef, OutputRef, source_ref
from .path_goals import _valid_goal
from .path_names import directions
from .proposed_scope import ProposedPhrase, _labels, _MODIFIER
from .scope_hints import classification_hint, classification_scope, scoped_reference


def _identifier(value: object) -> bool:
    return type(value) is int or type(value) is str and bool(value.strip())


def _locate(
    question: str, parts: object, table: Mapping, limit: int, *, live: bool, discovery: bool = False,
    shared: bool = False, indexed: bool = False,
) -> tuple[ProposedPhrase, ...] | None:
    """在线引文带序号，旧回放只能用唯一引文。先逐字定位，再将整批临时号换为稳定引用。"""
    if type(parts) is not list or not parts or not shared and len(parts) > limit:
        return None
    quotes = []
    for part in parts:
        # 新版已按严格声明核对所有字段。离线包保留原有的三字段约束。
        if not live and (type(part) is not dict or part.keys() != {"role", "quote", "candidates"}):
            return None
        text, role, keys = part["text" if live else "quote"], part["role"], part["candidates"]
        if (
            type(text) is not str or not text or text.strip() != text or type(role) is not str or not role.strip()
            or type(keys) is not list or any(not _identifier(k) or k not in table for k in keys)
            or len(set(keys)) != len(keys)
        ):
            return None
        quotes.append((text, part.get("occurrence")))
    # 第十六版起内联索引可为同一位置保留两种用途。每处只核对一次，不能被重复计入原词预算。
    distinct = tuple(dict.fromkeys(quotes)) if shared else quotes
    if len(distinct) > limit:
        return None
    mentions = resolve_mentions(question, distinct)
    if isinstance(mentions, str):
        return None
    if not indexed:
        # 第三十四版已在逐项索引时核过交叉，同行多列的所求可以共享一段原词。
        ordered = sorted(mentions, key=lambda word: word.start)
        if any(a.start + len(a.text) > b.start for a, b in zip(ordered, ordered[1:])):
            return None
    if shared:
        by_quote = dict(zip(distinct, mentions, strict=True))
        mentions = tuple(by_quote[q] for q in quotes)
    if live:
        for word, part in zip(mentions, parts, strict=True):
            # 先按完整引文核准位置。只有末尾所求可附带一个问号，内部断句仍然失败。
            text = word.text
            if (
                discovery and part["role"] == "focus" and text.endswith(("?", "？"))
                and word.start + len(text) == len(question.rstrip())
            ):
                text = text[:-1]
            if not _CLAUSE.fullmatch(text):
                return None
    return tuple(
        ProposedPhrase(word, part["role"], frozenset(table[k] for k in part["candidates"]))
        for word, part in zip(mentions, parts, strict=True)
    )


def _registered(task: InitialTask, directory: DefinitionResult) -> bool:
    """同值引用可能属于另一次访问。按详情端口使用的登记表复核整批原件及其对应行。"""
    catalog = task.access._directory
    return (
        catalog is not None and directory.release == catalog.release and directory.time_zone == catalog.time_zone
        and len(directory.refs) == len(directory.items) == len(catalog.refs)
        and all(
            type(ref) is CatalogRef and catalog.refs.get(ref.key) is ref
            and ref == (row.get("kind"), row.get("id"), row.get("version"))
            for ref, row in zip(directory.refs, directory.items, strict=True)
        )
    )


@dataclass(frozen=True, repr=False)
class CheckedChoice:
    """只交出已在同一张表中定位且整批绑定的目标。"""

    phrases: tuple[ProposedPhrase, ...]
    occurrences: tuple[tuple[int, int | None], ...]
    goals: tuple[ProposedGoal, ...]
    combine: str
    # 纠正后按规则实际参与端核回原集合。只有这一条读法可承接原来无法派发的名单与追问。
    selected: ProposedPath | None = None
    # 从重选的量值列核准同一处问量的单位。不会把报数、筛选值或其他列的单位带入改选。
    units: tuple[ProposedPhrase, ...] = ()


def _column_units(question, targets, terms, rows, version):
    """读前和纠正共用单位归属。无法核实时，按原来的数量或筛选要求逐项保留。"""
    from .row_snapshot import column_units

    try:
        return column_units(question, targets, terms, rows, version=version)
    except QuantityGap:
        return {}


def observation_context(question: str, word: Mention, labels: set[str], version: str) -> bool:
    """同一观察词按原位核对左右文。点名的列、赋值、窗口端点和比较不能随提议的切分消失。"""
    from .filtered_goal import _EQUAL

    left = normalized(question[:word.start])
    if _EQUAL.search(left) or normalized(word.text) in labels or left.endswith(tuple(labels)):
        return False
    if version in SEMANTIC_VERSIONS:
        right = normalized(question[word.start + len(word.text):])
        if version in NARROW_VERSIONS:
            # 整引“到现在”时，前面的业务时刻也可能是区间起点。
            left += "到" if word.text.startswith("到") else ""
            if re.search(rf"{_CLOCK.pattern}\s*到$", left):
                return False
        if (re.search(r"(?:[比从<>≤≥~]|[早晚大小等]于|(?<!截)至|[\d日天时分秒点]到)$", left)
                or re.match(r"[之以]?[前后]|[起至到比<>≤≥=~]", right)):
            return False
    return True


def _observations(question, phrases, goals, visible, table, items, version):
    """裸观察词只说明观察时点。明确点名的列、赋值和待核说法均保留原候选。"""
    from .measure_plan import _NOW

    times = {n for g in goals for n in g["support"] if (p := phrases[n - 1]).role == "time"
             and p.candidates and re.fullmatch(_NOW, p.mention.text)}
    if not times:
        return phrases
    columns = {DefinitionRef(*r): row for r, row in visible.items() if r.kind == "property"}
    labels = {name for row in columns.values() for name in _labels(row)}
    clocks = {r for r, row in columns.items() if row.get("baseType") in ("timestamp", "date")}
    result = list(phrases)
    for n in times:
        term = phrases[n - 1]
        if not observation_context(question, term.mention, labels, version):
            continue
        if not term.candidates <= clocks:
            if version not in SEMANTIC_VERSIONS:
                continue
            # 只看共用这处观察词的已选口径。结果回到签发查询，声明内的非时间列仍须独立解释。
            selected = {source_ref(table[g["target"]]) for g in goals
                        if g["operation"] == "measure" and n in g["support"]}
            item = next((i for i in items if selected == {DefinitionRef(*i.ref)}), None)
            if not item:
                continue
            related = {DefinitionRef(*r) for r in item.requires if r.kind != "property" or DefinitionRef(*r) in clocks}
            if not {source_ref(r) for r in term.candidates} <= selected | related:
                continue
        result[n - 1] = replace(term, candidates=frozenset())
    return tuple(result)


def check_choice(
    packet: DiscoveryInput, raw: dict, question: str, refs: tuple[LocalRef, ...],
    visible: dict[CatalogRef, dict], items: tuple[MeasureItem, ...], *, whole: bool = True,
) -> CheckedChoice | str:
    """预览和实际提议共用这一步。单项核对仅识别纠正时要保留的已知要求，不授予任何读取资格。"""
    reply = raw
    if packet.prompt_version in INLINE_VERSIONS:
        reply = restore_inline(raw, packet, visible=visible, refs=refs, measures=items)
    if isinstance(reply, str):
        # 逐路选到了不相配的端点时也要重新选路，不能借旧版的集合还原绕过整组复核。
        if packet.prompt_version in COMPARISON_VERSIONS and reply == ROUTE_COMPARE:
            return "inline_binding"
        return reply
    parts = reply["items"]
    table = dict(enumerate(refs, 1))
    phrases = _locate(
        question, parts, table, packet.max_mentions, live=True, discovery=True,
        shared=packet.prompt_version in FINISH_VERSIONS, indexed=packet.prompt_version in OBJECT_VERSIONS,
    )
    if not phrases:
        return "inline_quote"
    if packet.prompt_version in FACT_VERSIONS:
        phrases = _observations(question, phrases, reply["goals"], visible, table, items, packet.prompt_version)
        phrases = scoped_reference(question, phrases, reply["goals"], visible)
    if whole and any(
        not any(p.mention.start <= word.start() and word.end() <= p.mention.start + len(p.mention.text)
                for p in phrases)
        for word in re.finditer(r"\d+", question)
    ):
        # 即使只是待核陈述，也不能漏掉、截短或拆开一串连续数字。
        return "inline_number"
    goals = bind_discovery(reply, phrases, table, visible, items, version=packet.prompt_version)
    if not goals:
        return "inline_binding"
    operations = {g.operation for g in goals} if packet.prompt_version in SEMANTIC_VERSIONS else set()
    if whole and operations == {"collect", "unknown"}:
        # 独立名单没有可执行的追问依赖。趁仍有原有额度时，把选错操作交回本轮纠正。
        return "inline_binding"
    # 角色留在各项自己的 focus/support/claims。总表只登记一次出处，同位时以所求为代表。
    by_word = {p.mention: p for p in phrases}
    by_word.update((g.focus.mention, g.focus) for g in goals)
    occurrences = tuple(sorted({
        (p.mention.start, part["occurrence"]) for p, part in zip(phrases, parts, strict=True)
    }))
    choice = CheckedChoice(tuple(by_word.values()), occurrences, goals, reply["combine"])
    if (whole and packet.prompt_version == V38 and packet.round_number > 1
            and operations == {"read"} and len(goals) > 1):
        rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
        terms = {p for g in goals for p in g.support}
        units = _column_units(question, {g.target for g in goals}, terms, rows, packet.prompt_version)
        return replace(choice, units=tuple(units[g.target] for g in goals if units.get(g.target) in g.support))
    if whole and {"judge", "unknown"} <= operations <= {"judge", "collect", "unknown"} and (
        packet.prompt_version == V38 or packet.round_number > 1
    ):
        from .goal_resolution import selected_path

        selected = selected_path(choice, question, visible, version=packet.prompt_version)
        return selected if isinstance(selected, str) else replace(choice, selected=selected)
    return choice


def _concepts(goal: ProposedGoal, rows: dict[DefinitionRef, dict]) -> tuple[Mention, ...]:
    """沿当前判断的实际方向核对动作词。只有明确指向输出所属类型的概念，才允许与判断连写。"""
    target = goal.target
    if not isinstance(target, OutputRef):
        return ()
    rule = rows[target.function]
    anchors = _labels(rule) | {normalized(target.label)}
    owners = set()
    for path in goal.paths:
        if path.end.ref == rule["objectType"]:
            owners.add(path.end)
            anchors.update(_labels(rows[path.end]))
            step = path.steps[-1]
            anchors.add(normalized(dict(directions(rows[step.relation]))[step.direction]))
    return tuple(
        p.mention for p in goal.support
        if p.role == "condition" and len(p.candidates) == 1 and p.candidates <= owners
        and (word := normalized(p.mention.text)) and not _MODIFIER.search(word) and not any(c.isnumeric() for c in word)
        and any(word in name for name in anchors)
    )


def _inside(old: Mention, word: Mention) -> bool:
    """两次引文已从同一原问逐字定位。补全时须覆盖原处全部字，不能只交叠一部分。"""
    return word.start <= old.start and old.start + len(old.text) <= word.start + len(word.text)


@dataclass(frozen=True, repr=False)
class _Requirement:
    """核对用户要求是否保留。可用同处更短的所求改选定义，但不能把猜测改成筛选。"""

    target: LocalRef | None
    focus: Mention | None
    support: tuple[Mention, ...]
    claims: tuple[Mention, ...]
    concepts: tuple[Mention, ...] = ()
    paths: tuple[ProposedPath, ...] = ()
    intent: str = ""
    depends_on: LocalRef | None = None

    @classmethod
    def for_goal(cls, goal: ProposedGoal, rows: dict[DefinitionRef, dict]):
        """只固定所求出处与用户的事实限定，改选候选、修正路线仍由新一轮核验。"""
        concepts = _concepts(goal, rows)
        return cls(
            goal.target, goal.focus.mention,
            tuple(p.mention for p in goal.support if p.role != "subject"), tuple(p.mention for p in goal.claims),
            concepts, goal.paths if concepts else (), goal.intent, goal.depends_on,
        )

    def kept(self, goal: ProposedGoal, disputed: set[Mention]) -> bool:
        def covers(words, proposed, merged=()):
            # 原来只圈到数字尾部时，必须允许向外补齐原值和单位，不能把错误的短引文锁住。
            return all(
                old in disputed or old in merged or any(_inside(old, p.mention) for p in proposed)
                for old in words
            )

        word = goal.focus.mention
        # 同一条有向关系上的同一判断，扩大后的焦点须同时覆盖原判断与类型词，不能只保留其一。
        merged = ()
        if (self.concepts and goal.target == self.target
                and set(goal.paths) == set(self.paths) and _inside(self.focus, word)):
            merged = tuple(m for m in self.concepts if _inside(m, word))
        # 原来连所求都未绑定时允许重新解释，否则至少要保留对应的目标或同处所求。
        same_intent = self.focus is None or (
            word.start < self.focus.start + len(self.focus.text) and self.focus.start < word.start + len(word.text)
        )
        return (
            (self.target is None or goal.target is not None)
            and (not self.intent or (goal.intent, goal.depends_on) == (self.intent, self.depends_on))
            and (same_intent or self.target is not None and goal.target == self.target)
            and covers(self.support, goal.support, merged) and covers(self.claims, goal.claims)
        )


class _Comparison(_Requirement):
    """即使原引文有误，已选的比较端也不能消失。若原词成立，则可沿原词改选错误终点。"""

    def kept(self, goal, disputed):
        return (goal.operation == "compare" and (self.focus is not None or goal.target == self.target)
                and super().kept(goal, disputed))


def _scope_terms(parts, refs, identifier=()):
    """按原表顺序留存候选。经声明核过的类型和编号列可以分别指向同一范围。"""
    return tuple(
        (p.mention, p.role, identifier if identifier and p.role == "reference" else
         tuple(r for r in refs if r in p.candidates))
        for p in parts
    )


@dataclass(frozen=True, repr=False)
class _Selection(_Requirement):
    """逐项保留已选列和规则筛选。未成立的名单可由同一对象的逐行取值整体承接。"""

    operation: str = ""
    expected: bool | None = None
    mode: str = ""
    routes: tuple[tuple[tuple[DefinitionRef, str], ...], ...] = ()
    columns: tuple[DefinitionRef, ...] = ()
    terms: tuple[tuple[Mention, str, tuple[LocalRef, ...]], ...] = ()

    def same_scope(self, parts) -> bool:
        """限定须保留位置与归属。编号可用已核实的所属类型、编号列或两者共同指明。"""
        return all(
            any(p.mention == word and p.role == role and (
                not refs or p.candidates == frozenset(refs)
                or role == "reference" and p.candidates and p.candidates.issubset(refs)
            ) for p in parts)
            for word, role, refs in self.terms
        )

    def projected(self, choice: CheckedChoice, version: str) -> bool:
        """列的属主来自完整目录。沿同一方向核对整批范围，问句拆开后仍须覆盖原来的每一处所求。"""
        from .row_plan import _JOIN
        from .row_snapshot import unit_roles

        goals = choice.goals
        if (not self.columns or not self.focus or self.claims or len({g.target for g in goals}) < 2
                or any(g.operation != "read" or g.target not in self.columns or g.intent or g.claims for g in goals)):
            return False
        paths = {p for g in goals for p in g.paths if not p.inferred}
        if (any(p.end != self.target for p in paths)
                or {tuple((s.relation, s.direction) for s in p.steps) for p in paths} != set(self.routes)):
            return False
        terms = {p for g in goals for p in g.support}
        if len(terms) != len(self.terms) or any(
            not any(p.mention == word and (not refs or p.candidates == frozenset(refs))
                    and (p.role == role or refs and p in choice.units and role in unit_roles(version)) for p in terms)
            for word, role, refs in self.terms
        ):
            return False
        # 纠正只确认原话没有遗漏。逐列的正式名称、共用范围和单位仍由取证计划独立核准。
        words = {p.mention for p in terms} | {g.focus.mention for g in goals}
        spans = [replace(w, start=w.start - self.focus.start) for w in words if _inside(w, self.focus)]
        return not _uncovered(self.focus.text, 0, len(self.focus.text), spans, _JOIN)

    def kept(self, goal, disputed):
        paths = {tuple((s.relation, s.direction) for s in path.steps) for path in goal.paths}
        return (
            goal.operation == self.operation and goal.target == self.target and not goal.intent
            and goal.expected is self.expected and goal.match_combine == self.mode
            and (self.focus is None or _inside(self.focus, goal.focus.mention) or _inside(goal.focus.mention, self.focus))
            and (not self.routes or paths == set(self.routes))
            and (self.columns or self.same_scope(goal.support))
            and super().kept(goal, disputed)
        )


def route_requirements(
    choice: CheckedChoice, packet: DiscoveryInput, question: str, refs: tuple[LocalRef, ...], visible: dict,
) -> tuple[_Selection, ...]:
    """仅对已绑定的编号名单和同行取值预检。目录能证明原路不通时保留编号、所求和范围，交回模型重选。"""
    from ontology_agent.adapters.models.available import _routes, _steps
    from .name_proposal import NameBasis
    from .path_goals import _resolve
    from .row_plan import revisable_scope

    goals = choice.goals
    listing = len(goals) == 1 and goals[0].operation == "collect"
    if (choice.combine != "separate" or not listing and any(g.operation != "read" for g in goals)
            or any(g.intent or g.claims or g.gap != "none" for g in goals)
            or not any(not path.inferred for g in goals for path in g.paths)
            or not any(p.role == "reference" and p.candidates for g in goals for p in g.support)):
        return ()
    rows = {DefinitionRef(*r): row for r, row in visible.items()}
    table = dict(enumerate(refs, 1))

    def offered():
        # 用出站表还原本轮确实可选的方向。每条边的许可、基数与竞争仍按完整目录核对。
        types = {r.ref: r for r in refs if isinstance(r, DefinitionRef) and r.kind == "objectType"}
        for code, (start, _) in _routes(json.loads(packet.question)["names"]).items():
            path = _resolve(dict(start=start, steps=_steps(code)), table, types, rows, cardinality=True)
            if path:
                yield path

    basis = NameBasis(choice.phrases, frozenset(), goals, packet.prompt_version)
    try:
        scope = revisable_scope(basis, question, rows, offered())
    except (AttributeError, KeyError, TypeError, ValueError):
        return ()
    if not scope:
        return ()
    target, identifier = scope
    return tuple(_Selection(
        target if listing else g.target, g.focus.mention, tuple(p.mention for p in g.support), (),
        operation=g.operation, terms=_scope_terms(g.support, refs, identifier),
    ) for g in goals)


@dataclass(frozen=True, repr=False)
class _QuantityColumn(_Selection):
    """纠正同行多列时，单位可留在问量原词中，也可在同一处单独指明所属列。"""

    unit: Mention | None = None
    column: DefinitionRef | None = None
    roles: tuple[str, ...] = ()

    def kept(self, goal, disputed):
        from .object_plan import _ASK

        focus = goal.focus.mention
        # 只圈出量纲本身时，后续读值无法从焦点还原所问单位。合写须保留同一处问量词。
        return super().kept(goal, disputed) and (
            _inside(self.unit, focus) and _ASK.fullmatch(focus.text[:self.unit.start - focus.start].rstrip()) is not None
            or any(p.mention == self.unit and p.role in self.roles and p.candidates == {self.column}
                   for p in goal.support)
        )


def _revised_columns(required, choice: CheckedChoice, question: str, visible):
    """没有原文依据的拆列只保留经核实的条件。按整句复核改选，另有出处的所求仍逐列匹配。"""
    from .row_plan import _JOIN

    if any(g.operation != "read" or g.intent or g.claims for g in choice.goals):
        return None
    terms = {p for g in choice.goals for p in g.support}
    spans = [p.mention for p in terms] + [g.focus.mention for g in choice.goals]
    if _uncovered(question, 0, len(question), spans, _JOIN):
        return None

    # 量纲的归属已经过 column_units 核验。别列提示、报数或普通筛选不能这样移出原来的范围。
    prior = {word for r in required for word in r.support}
    if any(p.mention not in prior and p not in choice.units for p in terms):
        return None
    rows = {DefinitionRef(*r): row for r, row in visible.items()}
    # 单位列别名也可能正是这一处量纲。只有单位以外另行点名，才是独立字段。
    text = list(question)
    for part in choice.units:
        word = part.mention
        text[word.start:word.start + len(word.text)] = " " * len(word.text)
    remaining = normalized("".join(text))
    kept = []
    for req in required:
        if req.focus or isinstance(req, _QuantityColumn) or any(n in remaining for n in _labels(rows[req.target])):
            kept.append(req)
        elif not req.same_scope(terms):
            return None
    return kept


@dataclass(frozen=True, repr=False, kw_only=True)
class _NestedMissing(_Requirement):
    """失败提议中重复圈出的缺项。原所求不能完整承接时，仍可按普通缺项单独补答。"""

    source: _Selection

    def covered(self, goal: ProposedGoal) -> bool:
        return (goal.gap == "none" and not goal.claims and _inside(self.source.focus, goal.focus.mention)
                and self.source.kept(goal, set()))


class _Condition(_Requirement):
    """限定可以分列。只核连续原词与用途，读前再查完整列声明和展示权。"""

    def kept(self, goal, disputed):
        old, = self.support
        # 引错原文的判断只允许由相同的结果承接其原位谓语。独立筛选仍须在支持项中核对。
        if self.target is not None:
            if goal.target != self.target:
                return False
            if not goal.claims and not goal.intent and predicate_covers(goal.focus.mention, old):
                return True
        if super().kept(goal, disputed):
            return True
        end = old.start + len(old.text)
        parts = sorted((
            p for p in goal.support
            if old.start <= p.mention.start and p.mention.start + len(p.mention.text) <= end
        ), key=lambda p: p.mention.start)
        if len(parts) != 2:
            return False
        left, right = (p.mention for p in parts)
        if (left.start != old.start or right.start + len(right.text) != end
                or old.text[len(left.text):right.start - old.start].strip(" \t\u3000")):
            return False
        if parts[1].role == "time" and parts[0].role in ("reference", "condition", "subject"):
            # 与核量入口一样，只能在完整钟点前切开，不把代号末段挪作时间。
            prefix = old.text[:right.start - old.start]
            return bool(_CLOCK.fullmatch(right.text) and not re.search(r"[A-Za-z0-9]$", prefix))
        refs = parts[0].candidates | parts[1].candidates
        return (
            all(p.role == "condition" for p in parts)
            and len(refs) == 1 and all(isinstance(r, DefinitionRef) and r.kind == "property" for r in refs)
        )


@dataclass(frozen=True, repr=False)
class _ClassifiedRead(_Requirement):
    """未解项移回主项后仍须核实整段值和本端列，不能只保留一个类型提示。"""

    value: Mention | None = None
    column: DefinitionRef | None = None
    owner: DefinitionRef | None = None
    fields: tuple[DefinitionRef, ...] = ()

    def kept(self, goal, disputed):
        if (goal.operation != "read" or goal.intent or goal.claims or goal.target not in self.fields
                or not super().kept(goal, disputed)):
            return False
        parts = tuple(replace(p, candidates=p.candidates - {self.owner}) for p in goal.support
                      if self.value.start <= p.mention.start
                      and p.mention.start + len(p.mention.text) <= self.value.start + len(self.value.text))
        return (all(p.role == "condition" and p.candidates <= {self.column} for p in parts)
                and any(p.candidates for p in parts)
                and _Condition(None, None, (self.value,), ()).kept(replace(goal, support=parts), set()))


@dataclass(frozen=True, repr=False)
class _Unresolved(_Requirement):
    """未解所求可按同一处完整条件重核，也可改选显式量对，不能借独立目标补齐。"""

    names: tuple[tuple[LocalRef, str], ...] = ()
    scope: _ClassifiedRead | None = None

    def paired(self, goals: tuple[ProposedGoal, ...]) -> bool:
        from .batch_terms import _JOIN

        source, other = goals
        if source.intent == "pair":
            source, other = other, source
        if (other.depends_on != source.target or source.intent or source.focus != other.focus
                or not source.target or not other.target):
            return False
        # 仅在纠错核对时合看原位置，实际查询仍用两端各自已核的列和条件。
        both = replace(source, support=tuple(dict.fromkeys(source.support + other.support)),
                       claims=tuple(dict.fromkeys(source.claims + other.claims)))
        if not replace(self, support=()).kept(both, set()) or not all(
            _Condition(None, None, (w,), ()).kept(both, set()) for w in self.support
        ):
            return False
        # 短焦点以外须有独立出处。仅属所选量的正式名称可以移入目标，否定和其他诉求不能随之消失。
        old = self.focus
        covered = list(old.text)
        for part in (both.focus, *both.support, *both.claims):
            start = max(0, part.mention.start - old.start)
            end = min(len(covered), part.mention.start - old.start + len(part.mention.text))
            if end > start:
                covered[start:end] = " " * (end - start)
        remainder = normalized("".join(covered))
        targets = (source.target, other.target)
        names = {name for target, name in self.names if target in targets}
        names.update(normalized(r.label) for r in targets if isinstance(r, MeasureResultRef))
        for name in sorted(names, key=len, reverse=True):
            remainder = remainder.replace(name, " ")
        return bool(_JOIN.fullmatch(remainder))


@dataclass(frozen=True, repr=False)
class _Observation(_Requirement):
    """同一所求中的纯观察用语可以单列、整引，核过原问后也可只引所求。"""

    implicit: bool = False

    def kept(self, goal, disputed):
        word, = self.support
        focus = goal.focus.mention
        return super().kept(goal, disputed) or self.target == goal.target and (
            self.implicit or _inside(word, focus) or self.focus is not None and _inside(focus, self.focus)
        )


@dataclass(frozen=True, repr=False)
class _Upstream(_Requirement):
    """误列的筛选值只能回到同一主项，保留原位置、用途和关联属主。"""

    role: str = ""
    columns: tuple[DefinitionRef, ...] = ()

    def kept(self, goal, disputed):
        if goal.operation == "collect":
            return goal.target == self.target and goal.focus.mention == self.focus
        return goal.target == self.depends_on and any(
            p.mention == self.focus and p.role == self.role
            and p.candidates and p.candidates <= {self.target, *self.columns}
            for p in goal.support
        )


@dataclass(frozen=True, repr=False)
class _ScopeHint:
    """原来留空的提示可补齐。只有唯一可查的上游名称列可与所属类型互指。"""

    refs: tuple[LocalRef, ...]
    unique_name: bool = False

    def accepts(self, phrase: ProposedPhrase) -> bool:
        if not self.unique_name:
            return not self.refs or set(self.refs) == phrase.candidates
        return (phrase.role in ("subject", "reference", "condition")
                and bool(phrase.candidates) and phrase.candidates <= set(self.refs))


def _scope_hints(support, item, rows):
    """沿用批量定位的单值方向和名称资格。完整目录中另一上游也有名称时，不能借短值换列。"""
    from .ground_claims import upper_name
    from .measure_names import _text_column, _upstream

    subject = item.definition["measure"]["subject"]
    parents = {_upstream(d, subject) for r, d in rows.items() if r.kind == "linkType"} - {None}
    names = [r for r, d in rows.items() if r.kind == "property"
             and d["objectType"] in parents and _text_column(d, upstream=True)]
    owner = rows[names[0]]["objectType"] if len(names) == 1 else None
    owners = {r for r in rows if r.kind == "objectType" and r.ref == owner}
    for part in support:
        if owners and part.role in ("subject", "reference", "condition") and upper_name(part, owners, rows):
            yield _ScopeHint((*owners, *names), unique_name=True)
        else:
            yield _ScopeHint(tuple(part.candidates))


def _statement_words(goal, item, question):
    """用与取证相同的报数规则还原谓词和数值，保留单位与原位。"""
    from .batch_terms import reported_difference

    claims = reported_difference(goal, question, item) if goal.claims else ()
    return tuple(p.mention for p in sorted(claims, key=lambda p: p.role))


@dataclass(frozen=True, repr=False)
class _Report(_Requirement):
    """核对差额陈述的原文覆盖。方向可以随数字重取，假设可以留在同一句所求中。"""

    question: str = ""
    facts: bool = False
    item: MeasureItem | None = None
    bindings: tuple[_ScopeHint, ...] = ()
    tentative: bool = False

    def kept(self, goal, disputed):
        from .batch_terms import _statement

        word = goal.focus.mention
        if self.facts:
            word = replace(word, text=word.text.rstrip("?？").rstrip())
        if goal.target != self.target or (word != self.focus and not (self.tentative and _inside(self.focus, word))):
            return False
        try:
            if self.item:
                ordered = sorted(goal.support, key=lambda p: p.mention.start)
                return (
                    self.support == tuple(p.mention for p in ordered)
                    and all(h.accepts(p) for h, p in zip(self.bindings, ordered, strict=True))
                    and self.claims == _statement_words(goal, self.item, self.question)
                )
            # 只在核对原词的副本里展开差额陈述。字段归属、方向和计算仍由取证前的口径核验负责。
            if self.claims:
                goal = replace(goal, claims=_statement(goal, self.question))
        except QuantityGap:
            return False
        return super().kept(goal, disputed)


def _declared_report(goal: ProposedGoal, item: MeasureItem, question: str, rows) -> _Report | None:
    """同一动作的差额与唯一扣减量共用范围。两轮按原文位置与实际角色核对，不按填写顺序。"""
    focus = goal.focus.mention
    try:
        statement = _statement_words(goal, item, question)
    except QuantityGap:
        return None
    ordered = sorted(goal.support, key=lambda p: p.mention.start)
    scope = tuple(p.mention for p in ordered)
    cuts = {(w.start, w.start + len(w.text)): "" for w in (*scope, *statement)
            if focus.start <= w.start < focus.start + len(focus.text)}
    if not (core := _focus_piece(question, focus, cuts)):
        return None
    return _Report(goal.target, core, scope, statement, question=question, facts=True, item=item,
                   bindings=tuple(_scope_hints(ordered, item, rows)))


def _reported_pair(batch, refs, items, question, locate, *, facts: bool, filters, version, rows):
    """只把明确指向本次差额的量视为报数。属性值、未指明用途的数字仍按原位置保留。"""
    from .batch_terms import declared_deduction

    goals = [g for i, g in enumerate(batch["goals"]) if i not in filters]
    by_op = {g["operation"]: g for g in goals}
    if (len(goals) != 2 or by_op.keys() != {"measure", "read"}
            or not any(kind == "pair" for _, kind, _ in batch.get("dependencies", ()))):
        return None
    main, other = by_op["measure"], by_op["read"]
    delta, field = (refs[g["target"] - 1] for g in (main, other))
    if not (item := declared_deduction(items, delta, field)) or not (focus := locate(main["focus"])):
        return None
    amounts = [p for p in main["support"] if p["role"] == "quantity" and p["candidates"] == [main["target"]]]
    if facts:
        # 仅限同一动作展开的两端。分写的量各有范围，不能把其中一侧的声明套到另一侧。
        if any(main[k] != other[k] for k in ("focus", "support", "claims")):
            return None
        if version in COMPARISON_VERSIONS and not filters:
            prompt = ProposedPhrase(focus, "focus", frozenset({delta, field}))
            support, claims = [], []
            for use in ("support", "claims"):
                for part in main[use]:
                    if not (word := locate(part)):
                        return None
                    hints = frozenset(refs[n - 1] for n in part["candidates"])
                    if (part["role"] == "condition" and hints == {field} and focus.start <= word.start
                            and word.start + len(word.text) <= focus.start + len(focus.text)):
                        continue
                    report = use == "claims" or part["role"] == "quantity" and hints == {delta}
                    (claims if report else support).append(ProposedPhrase(word, part["role"], hints))
            goal = ProposedGoal(prompt, tuple(support), "measure", delta, None, "none", claims=tuple(claims))
            if report := _declared_report(goal, item, question, rows):
                # 两端重新绑定为同一量对后，失败提议的问句可以补全。已成立的补看不改变边界。
                return replace(report, tentative=True), _Report(field, report.focus, (), (), facts=True, tentative=True)
            return None
        amounts.extend(p for p in main["claims"] if p["role"] == "quantity" and set(p["candidates"]) <= {main["target"]})
    if len(amounts) != 1 or not (amount := locate(amounts[0])) or not (number := re.search(r"\d", amount.text)):
        return None
    # 两量由同一动作展开。只合并所求内重复的假设，其他独立陈述不能被整句引文遮住。
    support, claims = [], [amount]
    if facts and number.start():
        # 与 _statement 核对同一处谓语和原数值，保留单位。不从首轮提议补造第二轮的条件。
        at = amount.start + number.start()
        claims = [Mention(amount.start, amount.text[:number.start()].rstrip()), Mention(at, amount.text[number.start():])]
    for part in (*main["support"], *main["claims"]):
        if part == amounts[0]:
            continue
        if not (word := locate(part)):
            return None
        end = word.start + len(word.text)
        if part["role"] == "condition":
            if (facts and set(part["candidates"]) <= {main["target"]}
                    and end <= amount.start and not question[end:amount.start].strip()):
                claims.append(word)
                continue
            if (focus.start <= word.start and end <= focus.start + len(focus.text)
                    and (part["candidates"] or not facts) and set(part["candidates"]) <= {other["target"]}):
                continue
            if not facts and not part["candidates"] and end <= amount.start and not question[end:amount.start].strip():
                claims.append(word)
                continue
        (claims if part in main["claims"] else support).append(word)
    if facts:
        cuts = {(w.start, w.start + len(w.text)): "" for w in (*support, *claims)
                if focus.start <= w.start < focus.start + len(focus.text)}
        if not (focus := _focus_piece(question, focus, cuts)):
            return None
    # 保留两端的明确依赖，不用纠正后的数组顺序猜测报数属于哪项。
    index, intent, source = batch["dependencies"][0]
    required = {delta: _Report(delta, focus, tuple(support), tuple(claims), question=question, facts=facts),
                field: _Report(field, focus, (), (), facts=facts)}
    primary = refs[source - 1]
    dependent = refs[batch["goals"][index]["target"] - 1]
    return required[primary], replace(required[dependent], intent=intent, depends_on=primary)


class _SharedCollection(_Requirement):
    """原集合可单列，也可由比较本身指出。只在它确为各比较的共同路线时使用。"""

    def kept(self, goal, disputed):
        if goal.operation == "compare":
            return (
                self.focus in {goal.focus.mention, *(p.mention for p in goal.support)}
                and any(self.target == p.start or any(h.end == self.target for h in p.steps) for p in goal.paths)
            )
        return goal.operation == "collect" and super().kept(goal, disputed)


@dataclass(frozen=True, repr=False)
class _FollowedGoal(_Requirement):
    """原操作无法派发。只允许同一状态或正式判据命中的同一集合，且原次问必须随主项保留。"""

    terms: tuple[tuple[Mention, str, tuple[LocalRef, ...]], ...] = ()
    later: tuple[tuple[str, Mention], ...] = ()
    routes: tuple[tuple[tuple[DefinitionRef, str], ...], ...] = ()
    item: MeasureItem | None = None
    predicate: tuple[OutputRef, Mention] | None = None
    rule: tuple[DefinitionRef, Mention] | None = None
    judgment: tuple[OutputRef, Mention | None] | None = None

    def corrected(self, choice, version):
        from .batch_terms import status_pair
        from .followup_purpose import _purpose

        core = tuple(g for g in choice.goals if g.operation != "unknown")
        if self.item:
            main = core[0] if len(core) == 1 and core[0].target == self.target else status_pair(core, self.item, version)
            if not main or not _inside(self.focus, main.focus.mention):
                return False
            paths = main.paths
        elif self.predicate:
            # 真假及组合必须由重选显式提出。原问已点名的输出、正反和集合路径不允许改变。
            if len(core) != 1:
                return False
            main, = core
            output, word = self.predicate
            paths = main.paths
            if (main.target != output or main.expected is None or not main.match_combine
                    or _plain_focus(main.focus.mention) != word
                    or main.expected != (normalized(word.text) == normalized(output.label))
                    or not paths or any(p.end != self.target for p in paths)):
                return False
        else:
            if not choice.selected or self.target is not None and choice.selected.end != self.target:
                return False
            main = next((g for g in core if g.operation == "judge"), None)
            if not main or not super().kept(main, set()):
                return False
            # selected_path 已核准该规则唯一的布尔输出和实际参与端。原条件现在可以写在判据里。
            if self.rule:
                function, word = self.rule
                if (source_ref(main.target) != function or not _inside(word, main.focus.mention)
                        or not _inside(self.focus, main.focus.mention)):
                    return False
            if self.judgment:
                output, asserted = self.judgment
                if (main.target != output or not _inside(self.focus, main.focus.mention)
                        or asserted and not _inside(asserted, main.focus.mention)):
                    return False
            paths = (choice.selected,)
        if main.claims or self.routes and set(self.routes) != {
            tuple((h.relation, h.direction) for h in p.steps) for p in paths
        }:
            return False
        # 关系再核后仍须保留原位置、用途和具体列。未给候选的定位值可在当前表内补齐。
        if any(not any(p.mention == word and p.role == role and (not refs or p.candidates == set(refs))
                       for g in core for p in g.support) for word, role, refs in self.terms):
            return False
        remaining = Counter(self.later)
        for g in choice.goals:
            if g.operation != "unknown":
                continue
            if g.depends_on != main.target and not (choice.selected and not g.intent):
                return False
            word = _plain_focus(g.focus.mention)
            purpose = _purpose(word.text)
            key = g.intent or purpose, word
            if remaining[key]:
                remaining[key] -= 1
            # 漏标的追问必须来自原问的另一处，并由本次选择明确挂回同一规则。
            elif not self.rule or not g.intent or g.intent != purpose or key in self.later:
                return False
        return not any(remaining.values())


def _judgment_request(batch, question, refs, rows, locate):
    """留住原判断、集合所指和每个追问。失败的主路线可改，附列的参与端必须由正式输入证实。"""
    from .followup_purpose import _purpose
    from .successor_goals import _SET_ASK, _spoken_judgment

    goals = batch["goals"]
    if batch["combine"] != "separate" or not (scope := judgment_scope(goals, refs, rows)):
        return None
    judge, member, output = scope
    if not (focus := locate(judge["focus"])) or not (part := _SET_ASK.fullmatch(focus.text)):
        return None
    terms = tuple((locate(p), p["role"], tuple(refs[n - 1] for n in p["candidates"])) for p in judge["support"])
    if not all(w for w, _, _ in terms):
        return None
    target, routes = None, ()
    if member:
        if (locate(member["focus"]) != focus or member["support"] != judge["support"]
                or len(member["paths"]) != 1 or member["claims"]):
            return None
        target = refs[member["target"] - 1]
        routes = (tuple((refs[s["relation"] - 1], s["direction"]) for s in member["paths"][0]),)

    # 原话里的编号已另有定位。只有紧邻它、指向同一输出的口语判据可移回所求，不能消费报数或否定。
    asserted = None
    if judge["claims"]:
        claim = judge["claims"][0]
        codes = [w for w, role, _ in terms if role == "reference"]
        if (len(judge["claims"]) != 1 or claim["role"] != "condition" or claim["candidates"] != [judge["target"]]
                or len(codes) != 1 or not (word := locate(claim)) or word.start != codes[0].start
                or not _inside(codes[0], word) or word.start + len(word.text) > focus.start):
            return None
        suffix = word.text[len(codes[0].text):].lstrip()
        if not _spoken_judgment(normalized(suffix)):
            return None
        asserted = Mention(word.start + len(word.text) - len(suffix), suffix)

    later = []
    deps = {i: (kind, source) for i, kind, source in batch.get("dependencies", ())}
    for i, goal in enumerate(goals):
        if goal["operation"] != "unknown":
            continue
        kind, source = deps.get(i, ("", judge["target"]))
        if (source != judge["target"] or goal["gap"] != "missing" or goal["claims"] or goal["paths"]
                or any(p not in judge["support"] for p in goal["support"]) or not (word := locate(goal["focus"]))):
            return None
        # 整句被当作追问时，只扣除主问与已登记的限定。若还剩两项要求，不能挑一项替代它们。
        if _inside(focus, word):
            cuts = {(w.start, w.start + len(w.text)): role for w, role, _ in terms if _inside(w, word)}
            cuts[focus.start, focus.start + len(focus.text)] = "focus"
            rest = _focus_piece(question, word, cuts)
            if rest and _purpose(rest.text) == kind:
                word = rest
        purpose = kind or _purpose(word.text)
        if not purpose:
            return None
        later.append((purpose, _plain_focus(word)))
    if not later:
        return None
    # 判据可从紧邻所求的原话还原，集合本身仍要在原处。重选后的规则、输入和作用范围另行核实。
    subject = Mention(focus.start + len(part[1]), focus.text[len(part[1]):])
    return _FollowedGoal(target, subject, (), (), terms=terms, routes=routes, later=tuple(later),
                         judgment=(output, asserted))


def _followed_goal(batch, question, refs, items, locate, single_fact, rows, outputs):
    """记录同一项原问和它的次问。不能把独立集合、缺口、报数或另一范围当成取证步骤。"""
    from .followup_purpose import _purpose
    from .goal_resolution import status_measure

    goals = batch["goals"]
    deps = batch.get("dependencies", ())
    if batch["combine"] != "separate" or not goals or any(g["claims"] for g in goals):
        return None
    item = predicate = rule = None
    if single_fact and len(goals) == len(deps) + 1 and (item := status_measure(goals, deps, refs, items)):
        main = goals[0]
        target = next((r for r in refs if isinstance(r, MeasureResultRef) and r.part == "difference"
                       and r.query == DefinitionRef(*item.ref)), None)
        later = [(kind, locate(goals[i]["focus"])) for i, kind, _ in deps if kind != "pair"]
    elif len(goals) == 1 and goals[0]["operation"] == "collect":
        main = goals[0]
        target, later = refs[main["target"] - 1], []
    elif len(goals) == 2 and {g["operation"] for g in goals} == {"collect", "unknown"}:
        by_operation = {g["operation"]: g for g in goals}
        main, pending = by_operation["collect"], by_operation["unknown"]
        scope = {(locate(p), p["role"]): set(p["candidates"]) for p in main["support"]}
        if (pending["gap"] != "missing" or pending["paths"] or pending["focus"]["alternatives"]
                or any((same := scope.get((locate(p), p["role"]))) is None or not same.issuperset(p["candidates"])
                       for p in pending["support"])):
            return None
        target = refs[main["target"] - 1]
        later = [(_purpose(pending["focus"]["text"]), locate(pending["focus"]))]
        if not later[0][0]:
            from .successor_goals import _SET_ASK

            # 只接受紧接集合的单一具名判据。单独问另一件事时，即便同名也不能改作名单筛选。
            focus, word = locate(main["focus"]), _plain_focus(later[0][1])
            if (not focus or not word or word.start < focus.start + len(focus.text)
                    or question[focus.start + len(focus.text):word.start].strip()
                    or not (title := _SET_ASK.fullmatch(focus.text)) or title[1]
                    or normalized(title[2]) not in _labels(rows[target])):
                return None
            text = normalized(word.text)
            signed = [refs[i - 1] for i in outputs or () if isinstance(refs[i - 1], OutputRef)]
            matches = [r for r in signed if (label := normalized(r.label)) and text.endswith(label)
                       and (text == label or _NEGATION.fullmatch(text.removesuffix(label)))]
            if len(matches) != 1:
                return None
            predicate, later = (matches[0], word), []
    else:
        return None
    focus = locate(main["focus"])
    terms = tuple((locate(p), p["role"], tuple(refs[n - 1] for n in p["candidates"])) for p in main["support"])
    if (not target or not focus or not all(kind and word for kind, word in later)
            or not all(word for word, _, _ in terms)):
        return None
    if main["operation"] == "collect" and not predicate:
        # 集合操作不能直接把规则当成筛选列。只记录明确点选的函数和原词，不替模型挑输出。
        conditions = [(w, keys) for w, role, keys in terms if role == "condition"]
        if len(conditions) == 1 and len(conditions[0][1]) == 1 and main["paths"]:
            word, (ref,) = conditions[0]
            if isinstance(ref, DefinitionRef) and ref.kind == "function":
                rule = ref, word
                terms = tuple(t for t in terms if t[1] != "condition")
        if not rule and not later:
            return None
    cuts = {(w.start, w.start + len(w.text)): role for w, role, _ in terms if _inside(w, focus)}
    cuts.update({(w.start, w.start + len(w.text)): kind for kind, w in later if _inside(w, focus)})
    if not (core := _focus_piece(question, focus, cuts)):
        return None
    routes = tuple(tuple((refs[s["relation"] - 1], s["direction"]) for s in path) for path in main["paths"])
    return _FollowedGoal(target, core, (), (), terms=terms, item=item, routes=routes, predicate=predicate, rule=rule,
                         later=tuple((kind, _plain_focus(w)) for kind, w in later))


@dataclass(frozen=True, repr=False)
class _UnboundRead(_Requirement):
    """原值不支持另列集合时，唯一主项可改为口径。对照另一量、集合和追问仍须逐项对应。"""

    members: tuple[tuple[str, Mention, LocalRef | None], ...] = ()

    def corrected(self, goals):
        sources = [g for g in goals if not g.intent and g.operation != "collect"]
        if len(sources) != 1:
            return False
        source, = sources
        if source.operation != "measure" or source.focus.mention != self.focus:
            return False
        # 只核对已通过本轮绑定的依赖，不重写它。追问次序可变，主次互换或漏项都不成立。
        return all(not g.intent or g.depends_on == source.target for g in goals) and Counter(self.members) == Counter(
            (g.intent or g.operation, g.focus.mention, g.target) for g in goals if g is not source
        )


@dataclass(frozen=True, repr=False)
class _UnboundSource(_Requirement):
    """原目标尚未成立。用原位所求和范围认回主项，追问按用途和位置随它一起核对。"""

    followups: tuple[tuple[str, Mention], ...] = ()
    predicate: Mention | None = None
    measures: tuple[MeasureItem, ...] = ()

    def accepts(self, source, goals, version):
        from .batch_terms import status_pair

        word = source.focus.mention
        if source.intent or source.target is None or not _inside(self.focus, word):
            return False
        linked = [g for g in goals if g.depends_on == source.target]
        paired = tuple(g for g in linked if g.intent == "pair")
        if paired and not any(status_pair((source, *paired), item, version) == source for item in self.measures):
            return False
        if self.predicate and not _inside(self.predicate, word) and not any(
            p.role == "condition" and p.mention == self.predicate and p.candidates == {source.target}
            for p in source.support
        ):
            return False
        return Counter(self.followups) == Counter(
            (g.intent, _plain_focus(g.focus.mention)) for g in linked if g.intent != "pair"
        )


def _unbound_sources(packet, raw, question, refs, visible, items, batch, locate):
    """只有本身绑定失败的主项可换源。整批里另一项出错，不能使已有的有向依赖失效。"""
    from .filtered_goal import _EQUAL

    goals = batch["goals"]
    later = followup_refs(packet.prompt_version, batch.get("dependencies", ()))
    if not later:
        return (), set()
    linked = {i for i, _, _ in batch.get("dependencies", ())}
    sources, consumed = [], set()
    for i, main in enumerate(goals):
        target = main["target"]
        followers = {j: kind for j, (kind, source) in later.items() if source == target}
        if (not followers or i in linked or main["operation"] not in ("measure", "read", "judge")
                or sum(g["target"] == target for g in goals) != 1
                or any(kind == "pair" and source == target for _, kind, source in batch["dependencies"])):
            continue
        # 同一反馈还可能来自先于原词定位的路线核对，此时不能假定引文已成立。
        if not (focus := locate(main["focus"])):
            continue
        candidates = [g for g in raw["goals"] if "fact" in g and locate(g["focus"]) == focus]
        if len(candidates) != 1 or any("kind" not in p for p in candidates[0]["followups"]):
            continue
        if len(raw["goals"]) > 1 and check_choice(
            packet, dict(goals=candidates, combine="separate"), question, refs, visible, items, whole=False,
        ) != "inline_binding":
            continue
        support = [(p, locate(p)) for p in main["support"]]
        claims = tuple(locate(p) for p in main["claims"])
        requests = tuple((kind, _plain_focus(locate(goals[j]["focus"]))) for j, kind in followers.items())
        if not all(w for _, w in (*support, *requests)) or not all(claims):
            continue
        predicate = None
        # 指向未成立结果的原谓词可并回同处所求。普通列、等值筛选和其他用途仍须单独保留。
        if isinstance(refs[target - 1], (MeasureResultRef, OutputRef)) and not claims:
            hints = [word for p, word in support if p["role"] == "condition" and p["candidates"] == [target]]
            if len(hints) == 1:
                hint, = hints
                if (predicate_covers(hint, hint) and not _EQUAL.search(question[:hint.start])
                        and not _NEGATION.search(question, 0, hint.start)):
                    predicate = hint
        scope = tuple(w for _, w in support if w != predicate)
        cuts = {(w.start, w.start + len(w.text)): "" for w in (*scope, *claims) if _inside(w, focus)}
        if not (core := _focus_piece(question, focus, cuts)):
            continue
        sources.append(_UnboundSource(None, core, scope, claims, followups=requests, predicate=predicate,
                                      measures=items if main["operation"] == "measure" else ()))
        consumed.update((i, *followers))
    return sources, consumed


def _repeated_filters(goals, refs, rows, locate) -> dict[int, _Upstream]:
    """只认同一主项或附项已标明的筛选。附项另有限定或存在多个主项时保留独立所求。"""
    mains = [g for g in goals if g["operation"] in ("judge", "measure")]
    if len(mains) != 1:
        return {}
    main, = mains
    filters = {}
    for i, member in enumerate(goals):
        if member["operation"] != "collect" or not (focus := locate(member["focus"])):
            continue
        own = member["support"]
        same = [p for p in (*main["support"], *own) if locate(p) == focus]
        if (not same or any(p not in same and p not in main["support"] for p in own)
                or not any(p["candidates"] or p in own for p in same)):
            continue
        owner = refs[member["target"] - 1]
        columns = tuple(r for r, row in rows.items() if r.kind == "property" and row["objectType"] == owner.ref)
        role = same[0]["role"]
        hints = {refs[n - 1] for p in same for n in p["candidates"]}
        if (role in ("reference", "subject", "condition") and all(p["role"] == role for p in same)
                and hints <= {owner, *columns}):
            filters[i] = _Upstream(owner, focus, (), (), depends_on=refs[main["target"] - 1], role=role, columns=columns)
    return filters


def _plain_focus(word):
    """只容许引文少带末尾的一个问号，起点和全部实词必须相同。"""
    if word and word.text.endswith(("?", "？")):
        return replace(word, text=word.text[:-1])
    return word


class _Followup(_Requirement):
    """同一位置的尝试只算一次，纠正后仍须沿同一主项提出原来的追问。"""

    def kept(self, goal, disputed):
        return _plain_focus(goal.focus.mention) == self.focus and super().kept(goal, disputed)


@dataclass(frozen=True, repr=False)
class _UnboundPair(_Requirement):
    """未成立的工具组合仍按原依赖纠正。只有同一所求与全部范围可由单个量承接时，才免去第二端。"""

    limits: tuple[tuple[Mention, str, tuple[LocalRef, ...], tuple[DefinitionRef, ...]], ...] = ()
    routes: tuple[tuple[tuple[DefinitionRef, str], ...], ...] = ()

    def single(self, goal: ProposedGoal) -> bool:
        paths = {tuple((s.relation, s.direction) for s in path.steps) for path in goal.paths}
        terms = {(p.mention, p.role): p.candidates for p in goal.support}
        return (
            goal.operation == "measure" and goal.gap == "none" and not goal.intent and not goal.claims
            and _plain_focus(goal.focus.mention) == self.focus
            and (not self.routes or paths == set(self.routes))
            and len(terms) == len(self.limits)
            and all((new := terms.get((word, role))) is not None and (
                not hints or new == set(hints) or len(new) == 1 and new.issubset(columns)
            ) for word, role, hints, columns in self.limits)
        )


def _scope_role(role):
    """时间和数值另行核实。主体、指代和条件是定位提示，具体归属由重选的两端重新核准。"""
    return role if role in ("time", "quantity") else "scope"


@dataclass(frozen=True, repr=False)
class _CoverageRequest(_Requirement):
    """保留覆盖判断，释放未成立的配对。新提议须已能从目录补足对侧，或显式选到另一端。"""

    terms: tuple[tuple[Mention, str], ...] = ()
    components: tuple[tuple[DefinitionRef, DefinitionRef], ...] = ()

    def corrected(self, choice, version):
        goals = choice.goals
        actual = {(p.mention, _scope_role(p.role)) for g in goals for p in g.support}
        if choice.combine != "separate" or not actual.issuperset(self.terms) or any(
            g.claims or g.gap != "none" or _plain_focus(g.focus.mention) != self.focus for g in goals
        ):
            return False
        if missing_comparison(goals, version):
            return True
        if len(goals) != 2 or not any(g.intent == "pair" for g in goals):
            return False
        # 签发菜单里的双原值必经共同上游。口径和原值则还要排除本口径自己的基准与扣减列。
        left, right = sorted(goals, key=lambda g: g.operation == "read")
        return right.operation == "read" and (
            left.operation == "read" or isinstance(left.target, MeasureResultRef)
            and left.target.part == "difference" and (left.measure, right.target) not in self.components
        )


def _single_amount(batch, question, refs, locate, names, rows, version, items):
    """识别一项所求展开的量对。独立报数、不同范围和跟进仍保留原有的逐项目标。"""
    from .batch_terms import _JOIN, _parts
    from .measure_plan import _NOW, _RESTRICTION
    from .shared_scope import ENOUGH

    goals = batch["goals"]
    if len(goals) != 2 or batch.get("dependencies") != ((1, "pair", goals[0]["target"]),):
        return None
    first, second = goals
    if first["claims"] or any(first[k] != second[k] for k in ("focus", "support", "claims", "paths")):
        return None
    focus = locate(first["focus"])
    limits = []
    for part in first["support"]:
        if not (word := locate(part)):
            return None
        hints = tuple(refs[n - 1] for n in part["candidates"])
        # 概况可能只列类型。补看后按完整授权目录核对该类型的列，不能横换已选属性或另一端的同名列。
        columns = ()
        if len(hints) == 1 and isinstance(hints[0], DefinitionRef) and hints[0].kind == "objectType":
            columns = tuple(r for r, row in rows.items() if r.kind == "property" and row["objectType"] == hints[0].ref)
        limits.append((word, part["role"], hints, columns))
    if not focus:
        return None
    spans = [word for word, *_ in limits]
    cuts = {(w.start, w.start + len(w.text)): "" for w in spans if _inside(w, focus)}
    core = _focus_piece(question, focus, cuts)
    if version in NARROW_VERSIONS and core and batch["combine"] == "separate" and ENOUGH.fullmatch(core.text):
        # 一项覆盖判断的两端都未绑定。只记原位约束，失败的临时选择和路径不能限定新的来源。
        terms = tuple((word, _scope_role(role)) for word, role, *_ in limits)
        components = tuple((DefinitionRef(*item.ref), col) for item in items if "baseline" in item.definition["measure"]
                           for col in _parts(item) if isinstance(col, DefinitionRef) and col.kind == "property")
        return _CoverageRequest(None, core, (), (), terms=terms, components=components)
    if any(role == "quantity" for _, role, *_ in limits) or sum(role == "time" for _, role, *_ in limits) > 1:
        return None
    if not core or _uncovered(question, 0, len(question), [core, *spans], _JOIN):
        return None
    text = normalized(core.text)
    if (not predicate_covers(core, core) or ENOUGH.search(text) or _RESTRICTION.search(re.sub(_NOW, "", text))
            or re.search(r"对照|相差|分别|及|[、，,]", text)
            or all(any(n in text for n in _labels(names[g["target"] - 1])) for g in goals)):
        return None
    routes = tuple(tuple((refs[s["relation"] - 1], s["direction"]) for s in path) for path in first["paths"])
    return _UnboundPair(None, core, (), (), intent="pair", depends_on=refs[first["target"] - 1],
                        limits=tuple(limits), routes=routes)


def _retried_followup(batch, question, refs, locate):
    """只简化失败登记。只有携带同一范围、为同一跟进尝试选路的事实项可以随错误路线撤回。"""
    from .followup_purpose import _purpose
    from .gap_plan import _JOIN

    goals, dependencies = batch["goals"], batch.get("dependencies", ())
    if len(dependencies) != 1 or batch["combine"] != "separate" or any(g["claims"] for g in goals):
        return None
    index, intent, source = dependencies[0]
    follow = goals[index]
    if intent == "pair" or not (word := _plain_focus(locate(follow["focus"]))) or _purpose(word.text) != intent:
        return None
    sources = [g for g in goals if g["target"] == source]
    if len(sources) != 1:
        return None
    main, = sources
    if not (focus := locate(main["focus"])) or _plain_focus(focus) == word:
        return None

    def scope(goal):
        return {(locate(p), p["role"], frozenset(p["candidates"])) for p in goal["support"]}

    shared = scope(main)
    spans = [p for p, _, _ in shared]
    # 未标注的点名对象、否定和额外限制不能随失败的工具选择一起消失。
    if not all(spans) or _uncovered(question, 0, len(question), [focus, word, *spans], _JOIN):
        return None
    attempts = [g for g in goals if g is not main and g is not follow]
    if not attempts or any(
        g["operation"] not in ("read", "measure", "judge") or not g["paths"]
        or _plain_focus(locate(g["focus"])) != word or scope(g) != shared for g in attempts
    ):
        return None
    target = refs[source - 1]
    return (_Requirement(target, focus, tuple(sorted(spans, key=lambda p: p.start)), ()),
            _Followup(None, word, (), (), intent=intent, depends_on=target))


def _unquoted_predicate(goals, question, refs, locate):
    """焦点错引时仍可保留同一目标的原词提示。其他项只有沿用主项范围的缺项才可共享它。"""
    from .filtered_goal import _EQUAL

    mains = [g for g in goals if g["operation"] != "unknown"]
    if len(mains) != 1:
        return {}
    main, = mains
    target = refs[main["target"] - 1]
    if not isinstance(target, (OutputRef, MeasureResultRef)) or locate(main["focus"]) or main["claims"]:
        return {}
    if any(g["gap"] != "missing" or g["paths"] or g["claims"] or any(p not in main["support"] for p in g["support"])
           for g in goals if g is not main):
        return {}
    hints = [p for p in main["support"] if p["role"] == "condition" and p["candidates"] == [main["target"]]]
    if len(hints) != 1 or not (word := locate(hints[0])):
        return {}
    # 失败登记会将同位原词去重。有另一种筛选用途时，不能把它一并归入谓语。
    if (any(p != hints[0] and locate(p) == word for p in main["support"])
            or _EQUAL.search(question[:word.start]) or _NEGATION.search(question, 0, word.start)):
        return {}
    return {word: target}


def _nested_missing(batch, gap, word, refs, locate):
    """在操作、缺口和范围仍可区分时登记出处。独立追问、另有限定或多个归属都须逐项匹配。"""
    from .followup_purpose import _purpose

    if (batch["combine"] != "separate" or batch.get("dependencies") or gap["gap"] != "missing"
            or gap["paths"] or gap["claims"] or gap["focus"]["alternatives"] or _purpose(word.text)):
        return None
    sources = []
    for main in batch["goals"]:
        if (not main["target"] or main["gap"] != "none" or main["claims"]
                or any(p not in main["support"] for p in gap["support"])):
            continue
        focus = _plain_focus(locate(main["focus"]))
        if (not focus or word == focus or not _inside(word, focus) or not _CLAUSE.fullmatch(focus.text)
                or re.search(r"[、和与或且并另再]|以及|分别", focus.text)):
            continue
        support = tuple(map(locate, main["support"]))
        if not all(support):
            continue
        routes = tuple(tuple((refs[s["relation"] - 1], s["direction"]) for s in path) for path in main["paths"])
        sources.append(_Selection(refs[main["target"] - 1], focus, support, (), operation=main["operation"], routes=routes))
    if len(sources) == 1:
        return _NestedMissing(None, word, (), (), source=sources[0])


def _concise_requirements(packet, raw, question, refs, visible, items, reason):
    """失败时保留原问中的事实和所求。按原表展开一次，不把分步查找或补路锁成新的用户目标。"""
    from .measure_plan import _NOW

    rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
    names = json.loads(packet.question)["names"]
    menu = packet.menu(names)
    batch = menu.normalize(raw, packet.max_mentions, routes="declared")
    if isinstance(batch, str):
        # 声明外的提交在收包处拒绝。独立回查也不能把错误码当作已核准的用户所求。
        return (), None
    single_fact = packet.prompt_version in SEMANTIC_VERSIONS and len(raw["goals"]) == 1 and "fact" in raw["goals"][0]
    goals = batch["goals"] = aligned_goals(
        batch, question, names, packet.prompt_version, rows, refs=refs, measures=items,
        single_fact=single_fact, correcting=True,
    )

    def locate(part):
        return locate_quote(question, part["text"], part["occurrence"], packet.prompt_version)

    def anchors(parts):
        return tuple(word for p in parts if (word := locate(p)) and _CLAUSE.fullmatch(word.text))

    if packet.prompt_version == V38 and reason in ("inline_quote", ROUTE_TARGET):
        if prior := _judgment_request(batch, question, refs, rows, locate):
            return (prior,), None

    if packet.prompt_version in SEMANTIC_VERSIONS and (prior := _followed_goal(
        batch, question, refs, items, locate, single_fact, rows, packet.match_outputs,
    )):
        return (prior,), None

    if packet.prompt_version in OBJECT_VERSIONS and ("match" in batch or (
        goals and not batch.get("dependencies") and all(g["operation"] in ("read", "collect") for g in goals)
        and (len(goals) > 1 or goals[0]["operation"] == "collect")
    )):
        # 涉及取错路线时允许改选。其他纠正只重核原件，不从普通判断推测否定或组合方式。
        mode, values = batch.get("match", ("", (None,) * len(goals)))
        supports = [
            tuple(ProposedPhrase(w, p["role"], frozenset(refs[n - 1] for n in p["candidates"]))
                  for p in g["support"] if (w := locate(p)))
            for g in goals
        ]
        units = {}
        if packet.prompt_version in ELIGIBLE_VERSIONS and all(g["operation"] == "read" for g in goals):
            from .row_snapshot import unit_roles

            hints = {p for parts in supports for p in parts}
            units = _column_units(question, {refs[g["target"] - 1] for g in goals}, hints, rows, packet.prompt_version)
        required = []
        for g, value, support in zip(goals, values, supports, strict=True):
            routes = () if reason in (ROUTE_TARGET, "inline_binding") else tuple(
                tuple((refs[s["relation"] - 1], s["direction"]) for s in path) for path in g["paths"]
            )
            target = refs[g["target"] - 1]
            # 只把原位、角色和列都已核实的量纲交给问量项，同一处另标的独立条件仍须保留。
            scope = tuple(p.mention for p in support if p not in units.values() and _CLAUSE.fullmatch(p.mention.text))
            focus = locate(g["focus"])
            args = (target, focus, scope, anchors(g["claims"]))
            if unit := units.get(target):
                required.append(_QuantityColumn(*args, operation="read", routes=routes, unit=unit.mention,
                                                column=next(iter(unit.candidates)), roles=unit_roles(packet.prompt_version)))
            elif packet.prompt_version == V38 and reason == "inline_quote" and g["operation"] == "read" and not focus:
                terms = _scope_terms((p for p in support if p not in units.values()), refs)
                required.append(_Selection(*args, operation="read", terms=terms))
            elif (packet.prompt_version in NARROW_VERSIONS and len(goals) == 1 and g["operation"] == "collect"
                  and routes and len(support) == len(g["support"])):
                columns = tuple(r for r in rows if r.kind == "property" and rows[r]["objectType"] == target.ref)
                # 纠正记录参与预览摘要，按原提议的次序保存候选引用。
                terms = tuple((p.mention, p.role, tuple(refs[n - 1] for n in part["candidates"]))
                              for p, part in zip(support, g["support"], strict=True))
                required.append(_Selection(*args, operation="collect", routes=routes, columns=columns, terms=terms))
            else:
                required.append(_Selection(*args, operation=g["operation"], expected=value, mode=mode, routes=routes))
        return tuple(required), None

    if packet.prompt_version in DECLARED_VERSIONS:
        if reason == ROUTE_TARGET and (kept := _retried_followup(batch, question, refs, locate)):
            return kept, None
        if reason == "inline_conflict" and (hint := classification_hint(
            goals, question, names, packet.prompt_version, rows, correcting=True,
        )):
            main, value, column, owner = hint
            target = refs[main["target"] - 1]
            return (_ClassifiedRead(target, locate(main["focus"]), anchors(main["support"]), (),
                                    value=value, column=column, owner=owner, fields=(target,)),), None

    facts = packet.prompt_version in FACT_VERSIONS
    filters = _repeated_filters(goals, refs, rows, locate) if facts else {}
    single = None
    if packet.prompt_version in ELIGIBLE_VERSIONS and reason == "inline_binding" and len(raw["goals"]) == 1:
        single = _single_amount(batch, question, refs, locate, names, rows, packet.prompt_version, items)
        if isinstance(single, _CoverageRequest):
            return (single,), None
    if not single and packet.prompt_version in EXECUTABLE_VERSIONS and (
        pair := _reported_pair(batch, refs, items, question, locate, facts=facts, filters=filters,
                               version=packet.prompt_version, rows=rows)
    ):
        return (*pair, *filters.values()), None

    reselect = packet.prompt_version in COMPARISON_VERSIONS and reason == "inline_binding"
    sources, consumed = (), set()
    if reselect:
        sources, consumed = _unbound_sources(packet, raw, question, refs, visible, items, batch, locate)
        # 比较路线尚未成立。只去掉逐字点名的类型提示；独立值、日期和筛选仍须在每一轴上保留。
        for g in goals:
            if g["operation"] == "compare":
                g["support"] = [p for p in g["support"] if not (
                    p["role"] == "subject" and len(p["candidates"]) == 1
                    and (ref := refs[p["candidates"][0] - 1]) in rows and ref.kind == "objectType"
                    and normalized(p["text"]) in _labels(rows[ref])
                )]

    pending = [g for i, g in enumerate(goals) if i not in consumed]
    support, claims = (dict.fromkeys(anchors(p for g in pending for p in g[k])) for k in ("support", "claims"))
    # 限定可按两端重新分配。报数不能换成筛选，回查顺序只取决于原文。
    conditions = set(anchors(p for g in pending for p in g["support"] if p["role"] == "condition")) if facts else set()
    predicates = _unquoted_predicate(goals, question, refs, locate) if (
        reason == "inline_quote" and packet.prompt_version in DECLARED_VERSIONS
    ) else {}
    observations = {}
    for g in pending:
        if not facts or not g["target"]:
            continue
        focus = locate(g["focus"])
        if not focus and not (packet.prompt_version in NARROW_VERSIONS and reason == "inline_quote"):
            continue
        for p in g["support"]:
            if p["role"] != "time" or p["candidates"] or not (word := locate(p)) or not re.fullmatch(_NOW, word.text):
                continue
            core = None
            if packet.prompt_version in NARROW_VERSIONS:
                labels = {n for r in rows if r.kind == "property" for n in _labels(rows[r])}
                if word in conditions or not observation_context(question, word, labels, packet.prompt_version):
                    continue
                core = focus
            elif not _inside(word, focus):
                continue
            # 错引的焦点不能作为区间边界。已核实为任务观察词时，仍限定为同一目标的纠正。
            observations[word] = _Observation(refs[g["target"] - 1], core, (word,), (), implicit=focus is None)
    required = [
        observations[w] if w in observations else
        (_Condition if w in conditions else _Requirement)(predicates.get(w), None, (w,), ())
        for w in support if w not in claims
    ]
    required.extend(_Requirement(None, None, (), (w,)) for w in claims)
    followups = followup_refs(packet.prompt_version, batch.get("dependencies", ()))
    if packet.prompt_version in COMPARISON_VERSIONS:
        # 未能按同一声明复核的量对仍有方向，不能降成两个互不相关的所求。
        followups.update({i: (kind, source) for i, kind, source in batch.get("dependencies", ()) if kind == "pair"})
    # 统一声明允许原值误带集合。只对唯一一组明确错配的追问重核来源，其他组合沿用原约束。
    if (packet.prompt_version in UNIFIED_VERSIONS and reason == "inline_batch" and followups and len(raw["goals"]) == 1
            and {g["operation"] for g in goals} == {"read", "collect", "unknown"}):
        intents = {i: kind for i, kind, source in batch.get("dependencies", ()) if source == goals[0]["target"]}
        members = tuple(
            (intents.get(i, g["operation"]), locate(g["focus"]), refs[g["target"] - 1] if g["target"] else None)
            for i, g in enumerate(goals[1:], 1)
        )
        if (focus := locate(goals[0]["focus"])) and all(word for _, word, _ in members):
            return (*required, _UnboundRead(None, focus, (), (), members=members)), None
    comparisons = [g for g in goals if g["operation"] == "compare"]
    keep_roles = packet.prompt_version in SEMANTIC_VERSIONS and (
        {g["operation"] for g in goals} == {"collect", "unknown"}
        or single_fact and goals and goals[0]["operation"] == "measure" and any(k == "detail" for k, _ in followups.values())
    )
    # 不同主项共用跟进原词时仍需分别交代。仅用原编号判重，纠错后可依当前定义重新选择主项。
    requested = {}
    for i, g in enumerate(goals):
        if i in consumed:
            continue
        focus, op, target = locate(g["focus"]), g["operation"], g["target"]
        if op == "compare":
            req = _Comparison(refs[target - 1], focus, anchors(g["support"]), anchors(g["claims"]))
        elif keep_roles and op == "collect" and target and i not in filters:
            # 未能用口径证明的另一个对象或角色必须单独交代，不能只因引文重叠而放弃该要求。
            routes = tuple(tuple((refs[s["relation"] - 1], s["direction"]) for s in path) for path in g["paths"])
            req = _Selection(refs[target - 1], focus, anchors(g["support"]), (), operation="collect", routes=routes)
        elif not focus or (focus in support or focus in claims) and (op == "read" or not facts and op == "collect"):
            continue
        elif op == "collect" and comparisons and all(
            any(path[:len(g["paths"][0])] == g["paths"][0] for path in axis["paths"]) for axis in comparisons
        ):
            req = _SharedCollection(refs[target - 1], focus, (), ())
        elif i in filters:
            req = filters[i]
        elif facts and i in followups:
            intent, source = followups[i]
            req = single or _Requirement(None, focus, (), (), intent=intent, depends_on=refs[source - 1])
        else:
            req = _Requirement(None, focus, (), ())
            if packet.prompt_version in NARROW_VERSIONS and reason == "inline_quote" and op == "unknown":
                req = _nested_missing(batch, g, focus, refs, locate) or req
        # 两项可共用同一焦点，甚至恰好选到同一错误终点。纠正时须分别找到对应的比较。
        key = i if reselect and op == "compare" or keep_roles and op == "collect" else target
        requested[focus, op, key, followups.get(i)] = req
    comparison = None
    if packet.prompt_version in COMPLETE_VERSIONS and reason == ROUTE_COMPARE:
        comparison = comparison_intent(goals, batch["combine"], refs, question, packet.prompt_version, rows)
    return (*required, *sources, *requested.values()), comparison


def _unresolved_scope(goal, question, rows):
    """上一轮没有选到所求。只为紧邻已点名分类列的限定保留一种按原位还原的机会。"""
    terms = [p for p in goal.support if p.role == "condition"]
    if goal.gap != "missing" or goal.claims or goal.paths or goal.focus.candidates or len(terms) != 1:
        return None
    term, = terms
    fields = [r for r in term.candidates if r in rows and r.kind == "property"]
    if len(fields) != 1:
        return None
    column, = fields
    owners = [r for r in rows if r.kind == "objectType" and r.ref == rows[column]["objectType"]]
    if len(owners) != 1 or not term.candidates <= {column, owners[0]}:
        return None
    owner, = owners
    scope = classification_scope(question, goal.focus.mention, term.mention, owner, rows)
    if not scope or scope[1] != column:
        return None
    # 原表没有选定属性。只保留本端的带版引用，换表时不得用相同的临时号或另一端的列承接。
    targets = tuple(r for r, row in rows.items() if r.kind == "property" and row["objectType"] == owner.ref)
    return _ClassifiedRead(None, None, tuple(p.mention for p in goal.support), (),
                           value=scope[0], column=column, owner=owner, fields=targets)


def requirements(
    packet: DiscoveryInput, raw: dict, question: str, refs: tuple[LocalRef, ...],
    visible: dict[CatalogRef, dict], items: tuple[MeasureItem, ...], result: CheckedChoice | str,
) -> tuple[tuple[_Requirement, ...], ComparisonIntent | None]:
    """一项有误不能让另一项在修正时消失。无效目标不锁定原候选，但仍保留能独立核实的原话限定。"""
    from .batch_terms import bound_pair, declared_deduction

    if isinstance(result, str) and packet.prompt_version in CONCISE_VERSIONS:
        return _concise_requirements(packet, raw, question, refs, visible, items, result)

    rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
    if isinstance(result, CheckedChoice):
        if packet.prompt_version in COMPARISON_VERSIONS and (pair := bound_pair(result.goals)):
            # 补看另一处缺项时，已核量对仍按同一声明留存，独立所求继续逐项匹配。
            goal, other = pair
            item = declared_deduction(items, goal.target, other.target)
            if item and (report := _declared_report(goal, item, question, rows)):
                extra = (_Requirement.for_goal(g, rows) for g in result.goals if g not in pair)
                return (report, _Report(other.target, report.focus, (), (), facts=True), *extra), None
        if packet.prompt_version in FACT_VERSIONS and len(result.goals) == 1:
            goal, = result.goals
            if goal.operation == "unknown" and not goal.intent:
                labels = {r: _labels(row) for r, row in rows.items() if r.kind == "property"}
                labels.update((DefinitionRef(*item.ref), _labels(item.definition["measure"])) for item in items)
                text = normalized(goal.focus.mention.text)
                names = tuple((r, n) for r, group in labels.items() for n in sorted(group) if n in text)
                scope = _unresolved_scope(goal, question, rows) if packet.prompt_version in DECLARED_VERSIONS else None
                return (_Unresolved(None, goal.focus.mention, tuple(p.mention for p in goal.support),
                                    tuple(p.mention for p in goal.claims), names=names, scope=scope),), None
        return tuple(_Requirement.for_goal(g, rows) for g in result.goals), None

    def anchors(parts):
        words = []
        for part in parts:
            if part["role"] == "subject":
                continue
            found = resolve_mentions(question, [(part["text"], part["occurrence"])])
            if not isinstance(found, str) and _CLAUSE.fullmatch(found[0].text):
                words.append(found[0])
        return tuple(words)

    required = {}
    for part in raw["goals"]:
        selection = None
        one = check_choice(
            packet, dict(goals=[part], combine="separate"), question, refs, visible, items, whole=False,
        )
        if isinstance(one, str):
            support, claims = anchors(part["support"]), anchors(part["claims"])
            focus = None
            if one in ROUTE_ISSUES:
                # 路线搭错不等于用户没问。原话能独立定位时允许改选目标，但不能整项删掉。
                word = part["focus"]
                found = resolve_mentions(question, [(word["text"], word["occurrence"])])
                if not isinstance(found, str):
                    focus, = found
                    # 两轴可能共用同一句话且都配错了路线。原操作和编号仅用于本表判重，不锁定下一轮选择。
                    action = part["action"]
                    selection = next(((op, action[op]) for op in TARGET_KINDS if op in action), None)
            if not (focus or support or claims):
                continue
            req = _Requirement(None, focus, support, claims)
        else:
            req = _Requirement.for_goal(one.goals[0], rows)
        # 原提议可能恰因重复所求而未通过。纠正时不能强迫模型再写一遍重复项。
        required[req, selection] = req
    return tuple(required.values()), None


@dataclass(frozen=True, repr=False)
class Visit:
    """只在本地记住看过的表、纠错原因和可核要求。跨表绝不沿用路径或临时号。"""

    refs: tuple[LocalRef, ...]
    options: tuple[str, ...]
    feedback: str | None = None
    required: tuple[_Requirement, ...] = ()
    comparison: ComparisonIntent | None = None
    combine: str | None = None

    def corrected(
        self, choice: CheckedChoice, packet: DiscoveryInput, question: str, visible: dict[CatalogRef, dict],
    ) -> CheckedChoice | str:
        """同表纠错若只提交集合，用其已核路径补原比较。其他情况必须由新提议完整说明。"""
        intent = self.comparison
        if not intent or len(choice.goals) != 1 or choice.goals[0].operation != "collect":
            return choice if self.preserved(choice, packet.prompt_version, question, visible) else "inline_batch"
        rows = {DefinitionRef(*ref): row for ref, row in visible.items()}
        goals = recover_comparison(intent, choice.goals[0], question, rows)
        if not goals or not all(_valid_goal(g, rows, {}, {}) for g in goals):
            return ROUTE_COMPARE
        # 合并后仍按实际原词位置检查交叠和预算。各项已在原表定位，路径只取自本次有效提交。
        unique = dict.fromkeys(p for g in goals for p in (g.focus, *g.support))
        phrases = tuple(sorted(unique, key=lambda p: p.mention.start))
        if len(phrases) > packet.max_mentions or any(len(p.candidates) > packet.max_candidates for p in phrases):
            return "inline_limit"
        words = [p.mention for p in phrases]
        if any(a.start + len(a.text) > b.start for a, b in zip(words, words[1:])):
            return "inline_quote"
        occurrences = tuple((w.start, _occurrence(question, w)) for w in words)
        return CheckedChoice(phrases, occurrences, goals, intent.combine)

    def preserved(self, choice: CheckedChoice, version: str = V33, question: str = "", visible=None) -> bool:
        """两个已知目标可共用一处原话，不能由同一个新目标抵两次。允许换序，也允许重新分配。"""
        combine = self.comparison.combine if self.comparison else self.combine
        if combine and choice.combine != combine:
            return False
        if len(self.required) == 1 and isinstance(self.required[0], (_FollowedGoal, _CoverageRequest)):
            return self.required[0].corrected(choice, version)
        if version in NARROW_VERSIONS and len(self.required) == 1 and isinstance(self.required[0], _Selection):
            if self.required[0].projected(choice, version):
                return True
        pair = None
        if any(isinstance(req, _Report) and req.item for req in self.required):
            from .batch_terms import bound_pair

            pair = bound_pair(choice.goals)
            if not pair:
                return False
        if len(self.required) == 1 and isinstance(self.required[0], _Unresolved):
            prior = self.required[0]
            if len(choice.goals) == 1 and prior.scope and prior.scope.kept(choice.goals[0], set()):
                return True
            if len(choice.goals) == 2 and any(g.intent == "pair" for g in choice.goals):
                return prior.paired(choice.goals)
        # 原答若把同处文字同时当成限定和猜测，只要求它仍有出处，不能强迫新答延续两种互斥用途。
        disputed = {m for req in self.required for m in req.support} & {m for req in self.required for m in req.claims}
        if disputed and not disputed <= {p.mention for g in choice.goals for p in (*g.support, *g.claims)}:
            return False
        assigned = {}

        def match(req, visited):
            if isinstance(req, _NestedMissing) and any(req.covered(g) for g in choice.goals):
                return True
            if isinstance(req, _UnboundRead):
                return req.corrected(choice.goals)
            if isinstance(req, _UnboundPair) and len(choice.goals) == 1:
                return req.single(choice.goals[0])
            for index, goal in enumerate(choice.goals):
                # 补看的独立所求即使和其中一量同名，也不能替代这组显式依赖中的任一端。
                if pair and isinstance(req, _Report) != (goal in pair):
                    continue
                if index in visited or not req.kept(goal, disputed):
                    continue
                if isinstance(req, _UnboundSource) and not req.accepts(goal, choice.goals, version):
                    continue
                if (isinstance(req, (_SharedCollection, _Observation)) or req.focus is None and req.target is None
                        or isinstance(req, _Upstream) and goal.operation != "collect"):
                    # 无效项只有待保留的事实限定，可与有效项共用同一出处。
                    return True
                visited.add(index)
                if index not in assigned or match(assigned[index], visited):
                    assigned[index] = req
                    return True
            return False

        required = self.required
        if (version == V38 and self.feedback == "inline_quote" and question and visible
                and all(isinstance(r, _Selection) and r.operation == "read" and not r.claims for r in required)
                and any(r.focus is None for r in required)):
            required = _revised_columns(required, choice, question, visible)
            if required is None:
                return False
        return all(match(req, set()) for req in required)
