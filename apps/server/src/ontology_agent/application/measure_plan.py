"""从完整目录、核量口径和逐字引文核准定位条件。弱指代只形成一次确认，不用名称猜实例。"""

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from ontology_agent.adapters.models.protocol import DISCOVERY_VERSIONS, MEASURE_VERSIONS
from ontology_agent.adapters.platform import CatalogRef, Condition, DefinitionDetail, LinkStep, MeasureItem, ObjectType
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.semantic_binding import _CLOCK, _clock, local_instant
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef
from ontology_agent.domain.temporal import ClockProposal

from .anchored_quantity import AnchoredRule
from .filtered_goal import _QUALIFIER, _QUANTITY, _TEXT, _label, _named
from .first_lookup import FirstLookup
from .goal_intake import _consistent, _uncovered
from .ground_claims import type_overlap, upper_name
from .local_goals import ProposedGoal
from .measure_binding import bind_measure, step
from .measure_choice import check_properties, excludes_missing
from .measure_goals import MeasureWords
from .measure_names import _column_role, _relation_condition, _upstream, consistent_measure
from .name_proposal import NameBasis
from .proposed_scope import ProposedPhrase, _labels
from .published_event import EventIntent
from .shared_scope import _to_upper
from .workspace_scope import ScopeGrant, SnapshotTime


@dataclass(frozen=True, repr=False)
class TextLimit:
    """明确列名和等值时按原值比较。仅经用户确认后才允许在该列匹配连续片段。"""

    column: DefinitionDetail
    value: str
    contains: bool


@dataclass(frozen=True, repr=False)
class MeasurePlan:
    """所有详情均来自本次访问。恢复时用原词及当前定义重建，不复用旧访问的读权。"""

    rule: AnchoredRule
    item: MeasureItem
    label: str
    day: str
    question: str | None
    display: tuple[DefinitionRef, ...]
    where: tuple[Condition, ...]
    quantity: Decimal
    unit: str
    local: TextLimit | None
    upstream: TextLimit | None
    link: LinkStep | None
    lookup_select: tuple[DefinitionDetail, ...]
    detail_select: tuple[DefinitionDetail, ...]
    parent_select: tuple[DefinitionDetail, ...]

    @property
    def subject_select(self) -> tuple[DefinitionDetail, ...]:
        """定位后按键重读相同列，便于逐项核对原值。"""
        return self.lookup_select


# 只接受问量和指代的连接语。未被完整引用的日期、方向、否定及额外限制必须留下缺口。
_NOW = r"(?:截至|截止到?|到)?(?:现在|当前|目前|此刻|此时|眼下|这会儿)"
_THIS = r"[这那](?:一)?[批笔份项组个]"
_JOIN = re.compile(
    rf"(?:\s|请问|请|帮我|查询|查下|查|看|一下|多少|的|是|呢|呀|啊|有|现有|已经|要的|{_THIS}|{_NOW}|[，,、])*+"
)

# 单笔核量和原值读取共用文字边界，不能把额外操作或时刻混到待确认的名称中。
_EXTRA_ACTION = re.compile("排序|排名|排列|倒序|升序|降序|均值|汇总|统计|执行|提交|帮|请|给|替|把|按")
_RESTRICTION = re.compile(
    # 日历单位也会出现在普通名称里。核实相对时间、日期、时长和独立单位，不据一个字判为时限。
    r"[上下前后本这那当近隔几半两一二三四五六七八九十百千\d]\s*(?:个\s*)?[年月周日]|"
    r"去年|[年月周日]\s*[底末初中内度均]|周\s*[一二三四五六日天\d]|\b[年月周日]\b|"
    r"[否无除勿别昨今明时点秒前后比最共总每各仅只限和与另再]|合计|求和|平均|截至|早于|晚于|高于|低于|"
    r"期间|去掉|剔去|外加|包括|包含|同时|以及"
)


def _literal(text: str, *, linked: bool, name: bool) -> bool:
    """只在已归属的名称值内部容纳方向用字。时间边界、数量比较和并列不能借整段引文变成名称。"""
    if not _TEXT.fullmatch(text) or _QUALIFIER.search(text):
        return False
    # 已明确列名的原读法保留原有文字范围。例如“馆名为7号馆”中的数字属于名称。
    if not linked and not _RESTRICTION.search(text):
        return True
    # 允许 C7 等字母数字短码。单独数值、时界或运算用途不能只按连续文本查找。
    if re.search(r"(?<![A-Za-z0-9])\d|超过|不足|超出|截止|累计|加起来|[午早晚及跟]|[前后]天|[以之][前后]", text):
        return False
    for hit in _RESTRICTION.finditer(text):
        if not name or hit[0] not in ("前", "后"):
            return False
        # 孤立的“前”、位于末尾或紧邻数字的“前”均不足以判作名称成分。
        tail = text[hit.end():hit.end() + 1]
        if not tail.isalpha() or tail.isnumeric() or hit.start() and text[hit.start() - 1].isnumeric():
            return False
    return True


def _unnamed_value(phrase: ProposedPhrase, rows, *, name: bool) -> bool:
    """原话未说明列名时，定位值不能另指某类对象、时限或操作。"""
    text = normalized(phrase.mention.text)
    if type_overlap(text, rows):
        if phrase.role == "reference":
            raise QuantityGap("clarify")
        return False
    return not (
        re.fullmatch(_THIS, text) or re.search(_NOW, text) or _EXTRA_ACTION.search(text)
    ) and _literal(text, linked=True, name=name)


def _text_sides(
    goal: ProposedGoal, rows: dict[CatalogRef, dict] | dict[DefinitionRef, dict], subject: str, upper: str | None,
) -> dict[ProposedPhrase, str]:
    """沿已核的一步关系辨认一对未标列的原词。这里只区分两端，调用方仍须在完整目录逐端验列。"""
    if not upper or not goal.paths:
        return {}
    names = [p for p in goal.support if p.role in ("subject", "reference")]
    local = [p for p in goal.support if p.role == "condition" and not _relation_condition(p, goal.relation)]
    if len(names) != 1 or len(local) != 1:
        return {}
    sides = {}
    for phrase, owner in ((names[0], upper), (local[0], subject)):
        if phrase.candidates:
            continue
        # 类名或简称不能充当实例值。两端都未点名列时只能提请确认，不从可达性推断已有记录。
        if _unnamed_value(phrase, rows, name=owner == upper):
            sides[phrase] = owner
    return sides


def _choice(basis: NameBasis, goal: ProposedGoal) -> bool:
    """发现提议里的显式备选必须逐一核实，即使提议本身没有标出歧义。"""
    return basis.version in DISCOVERY_VERSIONS and bool(goal.focus.candidates - {goal.target})


def single_measure(basis: NameBasis) -> bool:
    """单笔核量用同行基准作定位条件。待核陈述、发布子结果和多项所求均须整批保留。"""
    if basis.version not in MEASURE_VERSIONS or len(basis.goals) != 1:
        return False
    goal, = basis.goals
    if goal.operation != "measure":
        return False
    if basis.version not in DISCOVERY_VERSIONS:
        return basis.single_step
    if (
        basis.combine != "separate" or goal.claims
        or not isinstance(goal.target, DefinitionRef) or goal.target.kind != "query"
    ):
        return False
    if _choice(basis, goal):
        return goal.gap in ("none", "ambiguous")
    # 此处只识别一笔带基准的核量。描述方向可能一对多，实际方向的单值性须由口径主体核准。
    return (
        goal.gap == "none" and any(p.role == "quantity" for p in goal.support)
        and (not goal.paths or len(goal.paths) == 1 and len(goal.paths[0].steps) == 1)
    )


def _target(
    words: MeasureWords, goal: ProposedGoal, rows: dict[CatalogRef, dict], choice: bool,
) -> tuple[MeasureItem, set[DefinitionRef]]:
    """同名查询、属性和输出均须核对。单笔备选还要保留名称表外的竞争属性，待限定落位后逐一排除。"""
    if (not choice and goal.gap != "none") or goal.target not in goal.focus.candidates:
        raise QuantityGap("unsupported")
    item = words.measure(goal.target)
    raw = normalized(goal.focus.mention.text).removesuffix("?").strip()
    alternatives = set()
    if choice:
        if not goal.paths:
            raise QuantityGap("invalid_link")
        if not item or not excludes_missing(words, item):
            raise QuantityGap("incomplete")
        alternatives.update(goal.focus.candidates - {goal.target})
    # 原引文保留完整。只拆边界上的观察用语和一次问量词，不得跨过业务时刻、数值或其他限制。
    names = {raw, re.sub(rf"^{_NOW}", "", raw).strip()}
    if raw.count("多少") == 1:
        names |= {s.removeprefix("多少").removesuffix("多少").strip() for s in names}
    matches = item and names.intersection(_labels(item.definition["measure"]))
    if not matches or choice and len(matches) != 1:
        raise QuantityGap("unsupported")
    for other in words.measures.items:
        spec = other.definition["measure"]
        if other is not item and names.intersection(_labels(spec)):
            raise QuantityGap("clarify")
        if any(n and normalized(n) in names for n in (
            spec.get("baseline", {}).get("differenceName"), spec.get("balance", {}).get("name"),
        )):
            raise QuantityGap("clarify")
    for ref, row in rows.items():
        if ref != item.ref and ref.kind in ("query", "property", "function") and names.intersection(_labels(row)):
            if not choice or ref.kind != "property":
                raise QuantityGap("clarify")
            alternatives.add(DefinitionRef(*ref))
        if ref.kind == "function" and any(
            v.get("label") and normalized(v["label"]) in names for v in row.get("outputs", {}).values()
        ):
            raise QuantityGap("clarify")
    return item, alternatives


def _one[T](options: list[T]) -> T:
    """没有依据和多个解释分别保留，不能从可见表里擅选一项。"""
    if len(options) != 1:
        raise QuantityGap("clarify" if options else "unsupported")
    return options[0]


def _references(goal: ProposedGoal, spec: dict, rows) -> ProposedGoal:
    """按已选列核实两端的定位值，分开合引的钟点。唯一性、列名及筛选方式仍按原话核实。"""
    upper = goal.paths[0].end if goal.paths else None
    support = []
    for phrase in goal.support:
        columns = [r for r in phrase.candidates if isinstance(r, DefinitionRef) and r.kind == "property"]
        if phrase.role not in ("subject", "reference", "condition") or not columns:
            if phrase.role == "subject" and upper and upper_name(phrase, {upper}, rows):
                phrase = replace(phrase, role="reference")
            support.append(phrase)
            continue
        ref = _one(columns)
        column = rows.get(ref)
        if (not column or column["baseType"] != "string"
                or _column_role(column, spec, upper.ref if upper else None) != "reference"):
            raise QuantityGap("invalid_proposal")
        # 只允许同一列附带自己的属主。错端、多列及其他定义不能随角色归并而消失。
        owner = column["objectType"]
        if any(r not in rows or r.kind != "objectType" or r.ref != owner for r in phrase.candidates - {ref}):
            raise QuantityGap("invalid_proposal")
        local = owner == spec["subject"]
        phrase = replace(phrase, role="condition" if local else "reference", candidates=frozenset({ref}))
        word = phrase.mention
        match = _CLOCK.search(word.text)
        if not match or match.end() != len(word.text):
            support.append(phrase)
            continue
        value = word.text[:match.start()].rstrip()
        # 不把代号末段拆成时间，也不能把另一个时点、否定或比较修饰塞进名称。
        if (re.search(r"[A-Za-z0-9]$", word.text[:match.start()])
                or not _literal(value, linked=True, name=not local)):
            raise QuantityGap("unsupported")
        support.append(replace(phrase, mention=Mention(word.start, value)))
        support.append(ProposedPhrase(Mention(word.start + match.start(), match[0]), "time", frozenset()))
    return replace(goal, support=tuple(support))


class _Limits(NamedTuple):
    """只携带签发的限定列和原文值。详情到手后再组成可读计划。"""

    clock: CatalogRef
    at: str
    quantity: Decimal
    unit: str
    texts: dict[str, tuple[CatalogRef, str, bool]]
    edge: CatalogRef | None


def _limits(
    session: FirstLookup, rows: dict[CatalogRef, dict], goal: ProposedGoal, spec: dict, day: str, choice: bool,
    *, discovery: bool,
) -> _Limits:
    """从列归属和声明角色核实每一项限制。时间、基准和上游各有独立的来源，不能按先后位置分配。"""
    question, subject = session.view.question, spec["subject"]
    base = spec["baseline"]
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    columns = {r: row for r, row in rows.items() if r.kind == "property"}
    names = {n for row in columns.values() for n in (row.get("name"), *row.get("aliases", ())) if n}
    edges = {r: _upstream(d, subject) for r, d in rows.items() if r.kind == "linkType"}
    edge = next((r for r in edges if DefinitionRef(*r) == goal.relation), None)
    upper = edges.get(edge)
    if goal.relation and (not upper or upper not in types):
        raise QuantityGap("invalid_link")
    if upper:
        choices = session._link_rows(types[subject], types[upper])
        if isinstance(choices, str):
            raise QuantityGap(choices)
        if _one([r for r, _ in choices.items]) != edge:
            raise QuantityGap("invalid_link")

    # 完整目录内的其它单值上游也可能解释这列。不能只在模型挑中的一端消除同名竞争。
    locators = {}
    for ref, doc in columns.items():
        obj = doc["objectType"]
        if doc.get("baseType") != "string" or not (obj == subject or obj in edges.values()):
            continue
        if _column_role(doc, spec, obj if obj != subject else None) == "reference":
            locators[ref] = obj

    sides = _text_sides(goal, rows, subject, upper)
    covered = []
    named_subject = False
    previous = connector_end = 0
    texts, amounts = {}, []
    clock = instant = None
    phrases = sorted((goal.focus, *goal.support), key=lambda p: p.mention.start)
    for phrase in phrases:
        word = phrase.mention
        end = word.start + len(word.text)
        label = _label(question[previous:word.start], previous, names) if phrase is not goal.focus else None
        if _relation_condition(phrase, goal.relation):
            # 连接语不能截短下一项的列名，也不算已落实的值。整段空隙仍须通过 _uncovered。
            if not covered or phrase is phrases[-1] or label or not _JOIN.fullmatch(word.text):
                raise QuantityGap("unsupported")
            connector_end = end
            continue
        # “截至现在”可以只提议“现在”。但“某列为现在”是列条件，不能当成观察用语略去。
        observing = phrase.role == "time" and not label and not phrase.candidates and re.fullmatch(_NOW, word.text)
        if observing:
            prefix = re.search(r"(?:截至|截止到?|到)\s*$", question[previous:word.start])
            if prefix:
                label = Mention(previous + prefix.start(), prefix.group())
        if label and label.start < connector_end:
            raise QuantityGap("unsupported")
        covered.append(Mention(label.start, question[label.start:end]) if label else word)
        previous = end
        if phrase is goal.focus or observing:
            continue
        side = sides.get(phrase) if not label else None
        if phrase.role == "subject" and not side:
            if choice and not label and not re.fullmatch(_THIS, word.text):
                # 主体短称只有在完整目录唯一时才算独立依据，不能只看本次投影或已选路径。
                matches = [r for r in types.values() if _named(rows[r], word)]
                if not matches and len(text := normalized(word.text)) >= 2:
                    matches = [r for r in types.values() if any(text in name for name in _labels(rows[r]))]
                chosen = _one(matches)
                if chosen.ref not in (subject, upper) or not phrase.candidates <= {DefinitionRef(*chosen)}:
                    raise QuantityGap("invalid_proposal")
                named_subject |= chosen.ref == subject
                continue
            if label or not (re.fullmatch(_THIS, word.text) or any(
                _named(rows[types[t]], word) for t in (subject, upper) if t
            )):
                raise QuantityGap("unsupported")
            continue
        refs = {r for r in columns if DefinitionRef(*r) in phrase.candidates}
        if phrase.role == "quantity":
            if not {r.ref for r in refs} <= {base["quantity"], base["unit"]}:
                raise QuantityGap("unsupported")
            if label and not _named(next(d for r, d in columns.items() if r.ref == base["quantity"]), label):
                raise QuantityGap("unsupported")
            amounts.append(word)
            continue
        if phrase.role == "time":
            if clock is not None:
                raise QuantityGap("unsupported")
            clock = _one([
                r for r, d in columns.items() if d["objectType"] == subject and d["baseType"] == "timestamp"
                and (_named(d, label) if label else d.get("role") == "deadline")
            ])
            if columns[clock].get("filterable") is not True:
                raise QuantityGap("no_filter")
            if refs and refs != {clock}:
                raise QuantityGap("unsupported")
            proposal = ClockProposal(word.start, word.text, clock.ref.partition(".")[2])
            parsed = _clock(question, proposal)
            zone = session.directory_zone(session.view.zone)
            instant = local_instant(date.fromisoformat(day), parsed, zone) if zone and parsed else None
            if not instant:
                raise QuantityGap("invalid_clock")
            continue
        if (
            (not side and phrase.role not in ("reference", "condition")) or not _TEXT.fullmatch(word.text)
            or _QUALIFIER.search(word.text)
        ):
            raise QuantityGap("unsupported")

        # 原话没有列名时，提议只提示本对象或上游，仍要请用户确认实际字段和连续包含关系。
        owners = {columns[r]["objectType"] for r in refs}
        owners.update(r.ref for r in phrase.candidates if r.kind == "objectType")
        owner = _one(list(owners)) if owners else side
        column = _one([
            r for r, obj in locators.items()
            if (_named(columns[r], label) if label else not owner or (obj == subject) == (owner == subject))
        ])
        obj = locators[column]
        if obj not in (subject, upper) or obj in texts or owner and owner != obj or refs and refs != {column}:
            raise QuantityGap("unsupported")
        if discovery and refs and not label and not _unnamed_value(phrase, rows, name=obj == upper):
            raise QuantityGap("unsupported")
        texts[obj] = (column, word.text, label is None)

    if bool(edge) != (upper in texts) or not clock:
        raise QuantityGap("unsupported")
    if choice and not (named_subject or subject in texts):
        raise QuantityGap("unsupported")
    if _uncovered(question, 0, len(question.rstrip().rstrip("？?！!。")), covered, _JOIN):
        raise QuantityGap("unsupported")
    # 合引与分开引用都要求数量和单位在原话中相邻，不能跨过另一个条件。
    if not amounts or len(amounts) > 2:
        raise QuantityGap("missing_unit")
    last = amounts[-1]
    raw = question[amounts[0].start:last.start + len(last.text)]
    amount = _QUANTITY.fullmatch(raw)
    if not amount or _QUALIFIER.search(amount[2]) or Decimal(amount[1]) < 0:
        raise QuantityGap("missing_unit")
    return _Limits(clock, instant.isoformat(), Decimal(amount[1]), amount[2], texts, edge)


def _compose(
    session: FirstLookup, item: MeasureItem, intent: EventIntent, day: str, clock: CatalogRef, at: str,
    quantity: Decimal, unit: str, texts: dict, edge: CatalogRef | None, *, choice: bool,
) -> MeasurePlan:
    """只有原件和列全部核准后才构造可显示的短句。具体取值、命中笔数仍未知。"""
    docs = session.details
    rule, details, parents = bind_measure(session, item)
    subject = rule.subject
    where = (Condition(docs[clock], "eq", at),)
    _filters(session.access, subject, where)

    def limit(owner: str) -> TextLimit | None:
        if owner in texts:
            column, value, weak = texts[owner]
            return TextLimit(docs[column], value, weak)
        return None

    local = limit(subject.name)
    selected = (docs[clock], rule.baseline, rule.baseline_unit, *((local.column,) if local else ()))
    _projection(session.access, subject, selected)
    display = [item.ref, subject.detail.ref, *(d.ref for d in selected)]
    link = upstream = None
    if edge:
        doc = docs[edge].definition
        target = _upstream(doc, subject.name)
        obj = next(d for r, d in docs.items() if r.kind == "objectType" and r.ref == target)
        pk = obj.definition["primaryKey"]["property"]
        key = next(d for r, d in docs.items() if r.kind == "property" and r.ref == pk)
        direction = "reverse" if doc["to"] == subject.name else "forward"
        link = step(session, subject, ObjectType(obj, key), docs[edge], direction)
        upstream = limit(target)
        _projection(session.access, link.target, (upstream.column,))
        display.extend([edge, obj.ref, upstream.column.ref])

    label = item.definition["measure"]["name"]
    prompt = None
    if choice or any(term and term.contains for term in (local, upstream)):
        clauses = []
        for prefix, term in (("", local), (f"关联的{link.target.detail.definition['name']}的" if link else "", upstream)):
            if term:
                op = "含" if term.contains else "为"
                clauses.append(f"{prefix}{term.column.definition['name']}{op}“{term.value}”")
        clauses.append(f"{docs[clock].definition['name']}为 {at[11:16]}")
        clauses.append(f"{rule.baseline.definition['name']}为 {quantity} {unit}")
        prompt = (
            f"在 {day} 厂区 {intent.plant} 的{subject.detail.definition['name']}中，"
            f"按{'、'.join(clauses)}核实“{label}”吗？"
        )
    return MeasurePlan(
        rule, item, label, day, prompt, tuple(DefinitionRef(*r) for r in display), where, quantity, unit,
        local, upstream, link, selected, details, parents,
    )


async def prepare_measure(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, *, scope: ScopeGrant | None = None,
) -> MeasurePlan | str:
    """首问和恢复共用。用当前委托一次取齐口径依赖与定位列，返回计划或安全停因，不查业务行。"""
    if stop := words.check():
        return stop
    if not {"objectType", "property", "linkType", "query"} <= set(words.kinds):
        return "not_authorized"
    if (
        type(intent) is not EventIntent or intent.error() or event_instant(intent.as_of) != words.intake.observed_at
        or not (day := intent.business_date(session.access.time_zone))
    ):
        return "missing_scope"
    if not single_measure(basis):
        return "unsupported"
    goal, = basis.goals
    rows = {ref: row for ref, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
    try:
        choice = _choice(basis, goal)
        item, alternatives = _target(words, goal, rows, choice)
        spec = item.definition["measure"]
        discovery = basis.version in DISCOVERY_VERSIONS
        if discovery:
            stable = {DefinitionRef(*r): d for r, d in rows.items()}
            if goal.paths:
                # 仅为本次核验调整方向和名称值角色。确认、重开仍从同一份原始提议重新核准。
                goal = _to_upper(goal, spec["subject"], stable)
                if not goal or goal.relation.ref == spec["subjectLink"]:
                    return "invalid_link"
            goal = _references(goal, spec, stable)
            if not consistent_measure(goal, item, stable):
                return "invalid_proposal"
        elif goal.paths and goal.paths[0].start.ref != spec["subject"]:
            return "invalid_link"
        if "baseline" not in spec or not set(item.requires) <= rows.keys() or item.ref not in rows:
            return "incomplete"
        limits = _limits(session, rows, goal, spec, day, choice, discovery=discovery)
        if choice:
            # 工作台已按字段类型核准整组委托。独立调用也不能从多个快照中择一，或借用观察时点。
            if scope is not None and (
                type(scope) is not ScopeGrant or not scope.same_terms(intent) or scope.context.get("asOf") != intent.as_of
                or not all(type(s) is str and s.strip() for s in (scope.source, scope.version))
                or any(type(s) is not SnapshotTime or s.field == "asOf" or not s.field.strip() for s in scope.snapshots)
                or len({s.property.ref.partition(".")[0] for s in scope.snapshots}) != len(scope.snapshots)
            ):
                return "missing_scope"
            check_properties(
                rows, alternatives, spec["subject"], goal.paths[0].end.ref, len(limits.texts), limits.at, scope,
            )
        required = {limits.clock, *item.requires, *(ref for ref, _, _ in limits.texts.values())}
        if edge := limits.edge:
            name = _upstream(rows[edge], spec["subject"])
            obj = _one([r for r in rows if r.kind == "objectType" and r.ref == name])
            key = _one([r for r in rows if r.kind == "property" and r.ref == rows[obj]["primaryKey"]["property"]])
            required.update((edge, obj, key))
        if stop := await session.verify(tuple(r for r in rows if r in required)):
            return stop
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        if words.measure(goal.target) is not item:
            return "stale"
        return _compose(session, item, intent, day, *limits, choice=choice)
    except ReadFailure as error:
        return error.stop
    except QuantityGap as error:
        return str(error)
    except (KeyError, StopIteration, TypeError, ValueError, AttributeError):
        return "incomplete"
