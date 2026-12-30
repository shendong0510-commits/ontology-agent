"""在同一次名称提议中核准起点原值及其限定。确认前只取定义，实际键和记录须由只读图核实。"""

import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ontology_agent.adapters.models.available import FACT_VERSIONS
from ontology_agent.adapters.models.protocol import (
    DISCOVERY_VERSIONS, MEASURE_VERSIONS, NARROW_VERSIONS, PATH_VERSIONS,
)
from ontology_agent.adapters.platform import CatalogRef, Condition, DefinitionDetail, LinkStep, ObjectType
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _filters, _projection
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .filtered_goal import _QUALIFIER, _TEXT, _label, _named
from .first_lookup import FirstLookup
from .goal_intake import _consistent, _primary, _uncovered, _unit_ref, _value_columns
from .local_goals import ProposedGoal
from .local_names import _anchors
from .measure_binding import step
from .measure_goals import MeasureWords
from .measure_names import _text_column, _upstream
from .measure_plan import TextLimit, _EXTRA_ACTION, _NOW, _RESTRICTION, _literal, _one, _text_sides
from .name_proposal import NameBasis
from .proposed_scope import _labels
from .shared_scope import _COUNT, amount_columns
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class ValueAccess:
    """目标确定后独立批准分区、区分字段和可用全域行权的主数据类型。这里不能指定所求列。"""

    plant: DefinitionRef
    display: tuple[DefinitionRef, ...] = ()
    global_targets: tuple[DefinitionRef, ...] = ()


type ValuePolicy = Callable[[DeliveryAccess, DefinitionRef], ValueAccess | None]


@dataclass(frozen=True, repr=False)
class ObjectPlan:
    """原件仅用于本次访问。display 是核准题面所需引用，display_columns 是允许附带读取的区分列。"""

    owner: ObjectType
    plant: DefinitionDetail
    attribute: DefinitionDetail
    unit_property: DefinitionDetail | None
    display_columns: tuple[DefinitionDetail, ...]
    local: TextLimit | None
    upstream: TextLimit | None
    link: LinkStep | None
    label: str
    question: str | None
    display: tuple[DefinitionRef, ...]
    permission: ValueAccess
    limitation: str | None
    # 用户提到对象的顺序可能与实际取证相反。沿用原词、角色与路径指纹，不用 LinkStep 反推用户意图。
    proposal: NameBasis | None = None
    # 用户问的是哪种单位。固定单位在出站前核对，同行单位要等真实命中后逐笔核对。
    requested_unit: str | None = None


def value_owner(words: MeasureWords, basis: NameBasis) -> DefinitionRef | None:
    """从同一目标的属性归属找出需核对时间用途的类型。此处不靠快照声明推断目标或授予资格。"""
    if basis.version not in MEASURE_VERSIONS or len(basis.goals) != 1 or basis.combine != "separate":
        return None
    goal, = basis.goals
    if (
        goal.operation != "read" or not isinstance(goal.target, DefinitionRef) or goal.target.kind != "property"
        or goal.claims or (goal.paths and (len(goal.paths) != 1 or len(goal.paths[0].steps) != 1))
    ):
        return None
    owner = next((row.get("objectType") for ref, row in words.rows.items() if DefinitionRef(*ref) == goal.target), None)
    return next((DefinitionRef(*r) for r in words.rows if r.kind == "objectType" and r.ref == owner), None)


# 提问成分不是属性依据。未落实的短修饰语须原样展示，否定、比较、具体时间或第二个目标不能改成范围建议。
_ASK = re.compile(r"(?:各|分别)?(?:还?有|是)?多少")
_FILLER = r"\s|请问|请|帮我|查询|查下|查|看|一下|原值|分别|各|还?有|的|是|呢|呀|啊|[，,]"
_JOIN = re.compile(rf"(?:{_FILLER}|多少|什么|并且|且|和|、)*+")
_LINKED_JOIN = re.compile(rf"(?:{_FILLER})*+")


def _amount_tail(word: Mention) -> str:
    """只拆问量词，余下的连续原文可能是完整属性名，也可能是单位。"""
    raw = word.text.rstrip("？?")
    ask = _ASK.match(raw)
    return raw[ask.end():].strip() if ask else ""


def asked_unit(word: Mention, column: dict | None = None) -> str | None:
    """只取紧随问量词的单位原文，不把列名、比较或并列问题解释成单位。"""
    unit = _amount_tail(word)
    if not unit or (column and normalized(unit) in _labels(column)):
        return None
    if (
        not re.fullmatch(r"[\u4e00-\u9fff]{1,3}|[A-Za-z%％][A-Za-z²³./%-]*", unit)
        or _QUALIFIER.search(unit) or _RESTRICTION.search(unit) or any(c.isnumeric() for c in unit if c not in "²³")
    ):
        raise QuantityGap("unsupported")
    return unit


def check_unit(column: dict, unit: str | None) -> None:
    """读原值不换算。缺单位声明时不能只凭用户给的单位补全一项量。"""
    if unit and (column.get("baseType") not in ("decimal", "integer") or not (
        column.get("unit") or column.get("unitProperty")
    )):
        raise QuantityGap("missing_unit")
    if unit and "unit" in column and column["unit"] != unit:
        raise QuantityGap("unit_conflict")


def _asks_amount(word: Mention) -> bool:
    """与问量带单位时一样，句末问号可在焦点引文内，也可在引文外。"""
    return _ASK.fullmatch(normalized(word.text).rstrip("?")) is not None


def _amount_word(goal: ProposedGoal) -> Mention | None:
    """只有泛问和单独指向同一列的短词可以合指一项量。短词的位置和原角色仍留在提议中。"""
    if not _asks_amount(goal.focus.mention):
        return None
    refs = [p for p in goal.support if goal.target in p.candidates]
    if not refs:
        return None
    term = _one(refs)
    text = normalized(term.mention.text)
    if (
        term.role != "condition" or term.candidates != {goal.target} or goal.focus.candidates != {goal.target}
        or len(text) < 2 or not text.isalpha() or any(c.isnumeric() for c in text)
        or not _literal(text, linked=True, name=False)
    ):
        raise QuantityGap("unsupported")
    return term.mention


def _target(
    words: MeasureWords, goal: ProposedGoal, rows: dict[CatalogRef, dict], owner: CatalogRef, value: CatalogRef,
    subjects: set[str] | None, fragment: Mention | None, *, asking: bool = False, compare_sources: bool = False,
    unit: str | None = None, confirm_name: bool = False,
) -> tuple[bool, tuple[CatalogRef, CatalogRef, str] | None, CatalogRef | None]:
    """核实列名、问量和可能的口径竞争。泛问单独出现时仍需类型依据，拆开问量只可提出确认。"""
    text = normalized(goal.focus.mention.text)
    names = {text, re.sub(r"(?:还?有|是)?(?:多少|什么)$", "", text).strip()} - {""}
    name = normalized(_amount_tail(goal.focus.mention))
    named_amount = name in _labels(rows[value])
    if named_amount:
        if rows[value].get("baseType") not in ("decimal", "integer"):
            raise QuantityGap("unsupported")
        names.add(name)
    generic = asking or bool(unit) or _asks_amount(goal.focus.mention)
    part = normalized(fragment.text) if fragment else None
    alternative = None
    if (part or compare_sources) and words.measures.state in ("unavailable", "not_authorized"):
        raise QuantityGap("incomplete")
    if part:
        names = _labels(rows[value])
        if (
            not any(part in n for n in names) or rows[value].get("baseType") not in ("decimal", "integer")
            or not (rows[value].get("unit") or rows[value].get("unitProperty"))
        ):
            raise QuantityGap("unsupported")
    elif generic or (named_amount and compare_sources and len(subjects or ()) == 2):
        # 问量后点名的属性也可能与另一端的计算口径同名。两端都有独立依据时复用同一组对照。
        sources = subjects or ({owner.ref} if asking else None)
        if not sources:
            raise QuantityGap("unsupported")
        amounts = amount_columns(rows, sources)
        if compare_sources and len(sources) == len(amounts) == 2 and value in amounts:
            # 不把模型指向的列当成唯一所求。另一种解释的量名也要检查全部同名口径和函数。
            alternative = _one([r for r in amounts if r != value])
            if rows[alternative]["objectType"] == owner.ref or _labels(rows[alternative]) & _labels(rows[value]):
                raise QuantityGap("clarify")
            names |= _labels(rows[alternative])
        elif _one(amounts) != value:
            raise QuantityGap("invalid_proposal")
        names |= _labels(rows[value])
    elif confirm_name:
        # 原问与拟查列一起具名确认。两者的同名竞争都须保留，不强求口语逐字复述列名。
        names |= _labels(rows[value])
    elif not names & _labels(rows[value]):
        raise QuantityGap("unsupported")

    def matches(row: dict, kind: str) -> bool:
        outputs = row.get("outputs", {}).values()
        if part:
            # 两处原词已合指带单位的量。只排除明确的异类值，类型缺失或未知仍须核对名称。
            non_numeric = ("string", "boolean", "date", "timestamp")
            if kind == "property" and row.get("baseType") in non_numeric:
                return False
            if kind == "function" and outputs:
                # 函数名可指向任一输出，某项的标签却不能借用另一项的数值类型。
                outputs = [field for field in outputs if field.get("type") not in non_numeric]
                if not outputs:
                    return False
        labels = _labels(row) | {
            normalized(field["label"]) for field in outputs if field.get("label")
        }
        return bool(names & labels) or part is not None and any(part in n for n in labels)

    contrast = None
    published = {}
    for item in words.measures.items:
        spec = item.definition["measure"]
        if asking:
            published[item.ref] = spec["subject"]
        if not matches(spec, "measure") or subjects is not None and spec["subject"] not in subjects:
            continue
        # 拆开的所求或能并列展示的两种来源，都要说明同名计算口径，不能暗中把它排除。
        if contrast or not (part or alternative) or (named_amount and spec["subject"] == owner.ref):
            raise QuantityGap("clarify")
        # 对照仅说明这次不用哪种已发布的算法。该口径和其主体都按本轮签发的引用核权。
        subject = _one([r for r in item.requires if r.kind == "objectType" and r.ref == spec["subject"]])
        title = rows[subject].get("name")
        if not title or not title.strip() or not spec["name"].strip():
            raise QuantityGap("incomplete")
        contrast = (item.ref, subject, f"{title}的计算口径“{spec['name']}”")
    # 同一列名可以限定多个主体。只有原话中的类型或完整限定已经排除了另一主体，才可略去它的同名所求。
    for ref, row in rows.items():
        if (ref in (value, alternative) or ref.kind not in ("property", "function", "query")
                or contrast and ref == contrast[0]):
            continue
        # 同一签发查询在目录中还会再出现一次。只用原件的精确引用补足主体，未签发的查询和全局函数仍竞争。
        source = published.get(ref) or row.get("objectType")
        if subjects is not None and source and source not in subjects:
            continue
        if matches(row, ref.kind):
            raise QuantityGap("clarify")
    return bool(generic), contrast, alternative


def _origins(rows: dict[CatalogRef, dict], targets: set[str]) -> set[str]:
    """从完整目录反查能用这些上游名称限定的主体。只认声明的单值方向。"""
    return {
        source for ref, edge in rows.items() if ref.kind == "linkType"
        for source in (edge["from"], edge["to"]) if _upstream(edge, source) in targets
    }


class _OtherRead(NamedTuple):
    """只用于一次确认的另一种解释。没有它的行权，不签发第二个读取。"""

    subject: CatalogRef
    category: CatalogRef
    amount: CatalogRef
    edge: CatalogRef


def _other_read(session, rows, goal, owner, upper, texts, subject, amount) -> _OtherRead:
    """两端条件须指向已核准的对象或限定列。另一种解释只用于题面对照。"""
    local, literal, _ = texts[owner.ref]
    for ref in (owner, upper):
        column, value, _ = texts[ref.ref]
        # 两端原词已在完整目录逐一落列。提议若另指其他列仍须停止，不重复索取可选提示。
        term = _one([p for p in goal.support if p.role in ("subject", "reference", "condition") and p.mention.text == value
                     and p.candidates <= {DefinitionRef(*ref), DefinitionRef(*column)}])
        # 只指类型时仍需原词依据。已核实本端唯一分类列时，分类值无需碰巧也是类型简称。
        if ref == owner and DefinitionRef(*local) not in term.candidates:
            labels = {
                name: {owner} for r in (owner, local) for name in _labels(rows[r])
                if sum(c.isalnum() for c in name) >= 2 and any(c.isalpha() for c in name)
            }
            if not _anchors(literal, labels, require_word=True):
                raise QuantityGap("clarify")
    if goal.focus.candidates != {goal.target}:
        raise QuantityGap("clarify")
    category = _one([
        ref for ref, row in rows.items() if ref.kind == "property"
        and row["objectType"] == subject.ref and _text_column(row, upstream=False)
    ])
    for left, right in ((owner, subject), (local, category)):
        if _labels(rows[left]) & _labels(rows[right]):
            raise QuantityGap("clarify")
    peers = session._link_rows(subject, upper)
    if isinstance(peers, str):
        raise QuantityGap(peers)
    edge = _one([ref for ref, _ in peers.items])
    if _upstream(rows[edge], subject.ref) != upper.ref:
        raise QuantityGap("invalid_link")
    return _OtherRead(subject, category, amount, edge)


def _subjects_for_label(rows: dict[CatalogRef, dict], label: Mention) -> set[str]:
    """同一等值条件可能指向本端检索列，也可能指向另一类型可达的名称列。"""
    named = [row for ref, row in rows.items() if ref.kind == "property" and _named(row, label)]
    local = {row["objectType"] for row in named if _text_column(row, upstream=False)}
    upper = {row["objectType"] for row in named if _text_column(row, upstream=True)}
    return local | _origins(rows, upper) if upper else local


def _adjacent(question: str, left: Mention, right: Mention) -> Mention:
    """只从两段引文的原位置取连续文字。中间的空格也是核对记录时要用的值。"""
    boundary = left.start + len(left.text)
    if boundary > right.start or question[boundary:right.start].strip():
        raise QuantityGap("unsupported")
    return Mention(left.start, question[left.start:right.start + len(right.text)])


def classification_value(
    question: str, left: Mention, right: Mention, rows, column, *, bound: Mention | None = None,
) -> Mention:
    """归并提示和确认读法共用同一段原文。不可越过其他限定，也不能吞掉另一列或类型名。"""
    word = _adjacent(question, left, right)
    parts = normalized(word.text).split()
    text = "".join(parts)
    if (
        not text.isalnum() or not _literal(text, linked=True, name=False)
        or re.search(_NOW, text) or _EXTRA_ACTION.search(text)
        or any("".join(name.split()) in text for r, row in rows.items() if r != column for name in _labels(row))
    ):
        raise QuantityGap("unsupported")
    # 范围和取值之间若夹着独立的类型简称，合并会把未核的范围当作已指定的列值。
    # 简称与相邻部分同属一段类型别名时，不能从值内部再切出一个独立主体。
    if len(parts) > 2:
        labels = {"".join(n.split()) for r, row in rows.items()
                  if r.kind == "objectType" and r.ref == rows[column]["objectType"] for n in _labels(row)}
        # 已单独点明列的原值里可以含有类型简称。仍核实两段之间的独立词和上方的完整名称。
        count = len(normalized(bound.text).split()) if bound else 0
        for i, (before, name, after) in enumerate(zip(parts, parts[1:], parts[2:]), 1):
            if (bound is right and i >= len(parts) - count) or (bound is left and i < count):
                continue
            if (len(name) >= 2 and any(name in label for label in labels)
                    and not any(before + name in label or name + after in label for label in labels)):
                raise QuantityGap("unsupported")
    return word


def _classification(
    question: str, goal: ProposedGoal, rows: dict[CatalogRef, dict], owner: CatalogRef, *, recover: bool = False,
) -> ProposedGoal:
    """仅为确认还原一列上的连续原值。原提议保留引文及位置，不能据此合并独立的条件。"""
    loose = [p for p in goal.support if p.role == "condition" and not p.candidates]
    if len(loose) > 1 or not loose and not recover:
        return goal
    # 上游名称也可标为普通限定。这里只找本端检索列，后面仍逐项核对两端的归属。
    columns = {
        DefinitionRef(*r): r for r, d in rows.items() if r.kind == "property"
        and d["objectType"] == owner.ref and _text_column(d, upstream=False)
    }
    marked = [p for p in goal.support if p.role == "condition" and p.candidates & columns.keys()]
    if len(marked) != 1:
        return goal
    bound, = marked
    modifier = loose[0] if loose else None
    if modifier:
        extra = modifier.mention
    else:
        # 只补回整问中紧邻该值的一处前缀，不跨越其余所求或已标明的限定。
        spans = [p.mention for p in (*goal.support, goal.focus)]
        gaps = _uncovered(question, 0, len(question.rstrip().rstrip("？?！!。")), spans, _JOIN)
        if len(gaps) != 1 or gaps[0].start + len(gaps[0].text) != bound.mention.start:
            return goal
        raw = gaps[0].text
        extra = Mention(gaps[0].start + len(raw) - len(raw.lstrip()), raw.strip())
    hints = bound.candidates - {DefinitionRef(*owner)}
    if recover:
        from .scope_hints import classification_scope

        scope = classification_scope(question, extra, bound.mention, owner, rows,
                                     column_only=len(bound.candidates) == 1)
        if not scope or hints != {DefinitionRef(*scope[1])}:
            return goal
        word, column = scope
        # 不能把本列的名字、数量或另指一组记录的限定当成分类值的一部分。
        text = normalized(extra.text)
        if (_COUNT.search(text) or text.endswith("的")
                or any("".join(n.split()) in "".join(text.split()) for n in _labels(rows[column]))):
            return goal
    else:
        left, right = sorted((extra, bound.mention), key=lambda word: word.start)
        if question[left.start + len(left.text):right.start].strip():
            return goal
        word = classification_value(question, left, right, rows, columns[_one(list(hints))])
    support = tuple(replace(p, mention=word) if p is bound else p for p in goal.support if p is not modifier)
    return replace(goal, support=support)


def _conditions(
    question: str, rows: dict[CatalogRef, dict], goal: ProposedGoal, owner: CatalogRef,
    upper: CatalogRef | None, *, linked: bool, fragment: Mention | None, coverage: list[Mention] | None = None,
    spoken: bool = False, paired_amount: bool = False,
) -> tuple[dict, set[str] | None, bool, str | None, str | None]:
    """按每处原词的归属核对字段。没有列名时只建议连续包含，不能把短值直接当作已知实例。"""
    columns = {ref: row for ref, row in rows.items() if ref.kind == "property"}
    names = {name for row in columns.values() for name in (row.get("name"), *row.get("aliases", ())) if name}
    types = {r: _labels(d) for r, d in rows.items() if r.kind == "objectType"}
    possible = {r.ref for r in types}
    related = {_upstream(d, owner.ref) for r, d in rows.items() if r.kind == "linkType"} - {None}
    locators = {
        r: d["objectType"] for r, d in columns.items()
        if (d["objectType"] == owner.ref or d["objectType"] in related)
        and _text_column(d, upstream=d["objectType"] != owner.ref)
    }
    sides = _text_sides(goal, rows, owner.ref, upper.ref) if upper and coverage is None else {}
    covered, texts = [], {}
    anchored = weak = joined = observed = False
    strict_values = linked or paired_amount
    previous = 0
    last_text_end = None
    phrases = sorted((*goal.support, goal.focus), key=lambda p: p.mention.start)
    for index, phrase in enumerate(phrases):
        word = phrase.mention
        end = word.start + len(word.text)
        label = _label(question[previous:word.start], previous, names)
        previous = end
        if phrase is goal.focus or word is fragment:
            if strict_values and label:
                raise QuantityGap("unsupported")
            covered.append(word)
            continue
        if spoken and phrase.role == "time":
            # 纯观察用语不指定业务列，也不覆盖受信快照。第二处时间即使无候选仍需另核。
            if observed or label or phrase.candidates or not re.fullmatch(_NOW, word.text):
                raise QuantityGap("unsupported")
            observed = True
            covered.append(word)
            continue
        if phrase.role not in ("subject", "reference", "condition"):
            raise QuantityGap("unsupported")
        refs = phrase.candidates
        if any(not isinstance(r, DefinitionRef) or r.kind not in ("property", "objectType") for r in refs):
            raise QuantityGap("invalid_proposal")
        props = {r for r in columns if DefinitionRef(*r) in refs}
        subjects = {r for r in types if DefinitionRef(*r) in refs}
        if not subjects <= {owner, upper} or not props <= locators.keys():
            raise QuantityGap("invalid_proposal")
        raw = normalized(word.text)
        hits = [r for r, labels in types.items() if raw in labels]
        partial = not hits and sum(c.isalnum() for c in raw) >= 2
        if partial:
            # 编码与类名间的空格只影响弱匹配，列值仍按原话逐字比较。
            part = "".join(raw.split())
            hits = [r for r, labels in types.items() if any(part in "".join(name.split()) for name in labels)]
        if (
            goal.gap == "missing" and index and phrase.role == "reference" and not label
            and refs == {DefinitionRef(*owner)} and owner.ref in texts
        ):
            # 短分类和紧接的类型简称可能是同一列上的一段原文。只能提请确认完整文字，
            # 不依据简称推断地理、时间或其它事实，也不改写提议中的两个原始位置。
            prior = phrases[index - 1]
            column, value, short = texts[owner.ref]
            if not hits and partial:
                labels = defaultdict(set)
                for ref, titles in types.items():
                    for title in titles:
                        labels[title].add(ref)
                hits = list(_anchors(word.text, labels, require_word=True))
            if (
                prior.role != "condition" or prior.candidates != {DefinitionRef(*column)} or not short
                or prior.mention.text != value
                or hits != [owner] or not _TEXT.fullmatch(word.text)
                or _QUALIFIER.search(word.text) or _RESTRICTION.search(word.text)
            ):
                raise QuantityGap("unsupported")
            texts[owner.ref] = (column, _adjacent(question, prior.mention, word).text, True)
            possible &= {owner.ref}
            anchored = weak = joined = True
            covered.append(word)
            continue
        if not label and hits and not props:
            chosen = _one(hits)
            if chosen not in (owner, upper) or subjects and subjects != {chosen}:
                raise QuantityGap("invalid_proposal")
            possible &= {owner.ref} if chosen == owner else _origins(rows, {chosen.ref})
            anchored |= chosen == owner
            weak |= partial
            covered.append(word)
            continue
        side = sides.get(phrase) if not label else None
        if not label and not refs and not side and phrase.role == "condition":
            if spoken or goal.gap == "missing":
                raise QuantityGap("unsupported")
            # 未解释的范围词与模型未引用的修饰语统一保留在原位置，不把它当成某列的值。
            continue
        hints = {r.ref for r in subjects} | {locators[r] for r in props}
        if len(hints) > 1:
            raise QuantityGap("clarify")
        hint = next(iter(hints), side)
        # 不能靠关系的暂选号排除其它同样能限定本端的单值名称。
        column = _one([
            r for r, obj in locators.items()
            if (_named(columns[r], label) if label else not hint or (obj == owner.ref) == (hint == owner.ref))
        ])
        obj = locators[column]
        if (
            obj != owner.ref and (not upper or upper.ref != obj) or obj in texts
            or hint and obj != hint or props and props != {column}
        ):
            raise QuantityGap("invalid_proposal")
        # 原词指向本次路径且已经唯一落到关联名称列后，才核对名称内部的方向用字。
        name = bool(goal.paths) and obj != owner.ref
        if not _literal(" ".join(word.text.split()), linked=strict_values, name=name):
            raise QuantityGap("unsupported")
        texts[obj] = (column, word.text, label is None)
        # 只有明示列名能缩小主体范围。模型对两处短值的分配只用于生成一次待确认的建议。
        if label:
            possible &= _subjects_for_label(rows, label)
        # 拆开问量或转换方向时，已用作分类值的字即使也命中类型别名，仍不能排掉另一种口径。
        if obj == owner.ref and (label or not strict_values and owner in hits and len(hits) == 1):
            anchored = True
            if not label:
                possible &= {owner.ref}
        span = Mention(label.start, question[label.start:end]) if label else word
        # 只有已核的两端限定能夹住独立介词。额外时间、否定或其他词仍由全文核对拦截。
        if goal.paths and last_text_end is not None and coverage is None:
            connector = question[last_text_end:span.start]
            if connector.strip() in ("在", "于"):
                covered.append(Mention(last_text_end, connector))
        covered.append(span)
        last_text_end = end
        weak |= label is None

    if upper and upper.ref not in texts:
        raise QuantityGap("invalid_link")
    if owner.ref not in possible:
        raise QuantityGap("invalid_proposal")
    if not anchored and not texts:
        raise QuantityGap("unsupported")
    # 泛问数量时，独立核实了主体就沿用原范围确认。分类值附带的类型候选不能充当主体依据。
    linked = linked or (paired_amount and not anchored)
    if coverage is None:
        end = len(question.rstrip().rstrip("？?！!。"))
        gaps = _uncovered(question, 0, end, covered, _LINKED_JOIN if linked else _JOIN)
    else:
        # 组合入口合并各项已经落实的原词后统一复查整句。不能把另一项的条件先当成本端缺口。
        coverage.extend(covered)
        gaps = ()
    wording = fragment.text if fragment else None
    if spoken and gaps:
        # 原提议已选定属性。只引用与所求连写且已核过的口语，不重复两端的筛选值。
        gap = _one(list(gaps))
        if (
            gap.start + len(gap.text) != goal.focus.mention.start
            or not gap.text.strip().isalpha()
            or not _literal(gap.text.strip(), linked=True, name=False)
            or any(c.isnumeric() for c in gap.text)
            or _EXTRA_ACTION.search(gap.text)
            or any(n and n in gap.text for d in rows.values() for n in _labels(d))
        ):
            raise QuantityGap("unsupported")
        wording = (gap.text + goal.focus.mention.text).strip().rstrip("？?")
        gaps = ()
    if linked and (gaps or owner.ref not in texts):
        # 新读法必须落实两端文字。未解释的限制不能退成一次确认后的默认范围。
        raise QuantityGap("unsupported")
    limitation = None
    if goal.gap == "missing" and not linked:
        # 只恢复能逐字落实、且还将绑定受信分区与快照的分类限定。其余缺口不能借确认放行。
        if not joined or gaps or any(len(term.candidates) != 1 for term in phrases):
            raise QuantityGap("unsupported")
        limitation = f"“{columns[texts[owner.ref][0]]['name']}”只按记录中的文字核对。"
    if gaps:
        if goal.gap == "ambiguous":
            raise QuantityGap("unsupported")
        gap = _one(list(gaps)).text.strip(" ，,、")
        if (
            not re.fullmatch(r"[^\W\d_]{2,8}", gap) or _QUALIFIER.search(gap) or _RESTRICTION.search(gap)
            or any(n and n in normalized(gap) for d in rows.values() for n in _labels(d))
        ):
            raise QuantityGap("unsupported")
        limitation = f"未能核实“{gap}”这一限制。"
    return texts, possible if anchored else None, weak, limitation, wording


def moment(raw: str, zone: ZoneInfo) -> str:
    """题面和证据沿用同一业务时区与原始精度。北京时间由工作台统一标注。"""
    value = event_instant(raw).astimezone(zone)
    if zone.key == "Asia/Shanghai":
        value = value.replace(tzinfo=None)
    return value.isoformat(sep=" ", timespec="auto" if value.second or value.microsecond else "minutes")


def _compose(
    session: FirstLookup, grant: ScopeGrant, permission: ValueAccess, owner: CatalogRef, value: CatalogRef,
    unit: CatalogRef | None, edge: CatalogRef | None, upper: CatalogRef | None, texts: dict, weak: bool,
    limitation: str | None, proposal: NameBasis | None, contrast: tuple[CatalogRef, CatalogRef, str] | None,
    other: _OtherRead | None, *, wording: str | None, requested_unit: str | None,
) -> ObjectPlan:
    """用签发的定义核实起止端、列、单位和分区。题面只说明建议查法，不预告命中或合计。"""
    docs = session.details
    by_ref = {DefinitionRef(*r): d for r, d in docs.items()}
    props = {r.ref: d for r, d in docs.items() if r.kind == "property"}
    sdk = session.access

    def obj(ref):
        doc = docs[ref]
        return ObjectType(doc, props[doc.definition["primaryKey"]["property"]])

    def limit(ref):
        column, text, contains = texts[ref.ref]
        return TextLimit(docs[column], text, contains)

    def relation(start, ref):
        direction = "reverse" if docs[ref].definition["to"] == start.name else "forward"
        return step(session, start, obj(upper), docs[ref], direction)

    subject = obj(owner)
    key_type(sdk, subject)
    plant = by_ref[permission.plant]
    snapshot = grant.snapshot_for(owner.ref)
    at, stamp = grant.context[snapshot.field], by_ref[snapshot.property]
    if stamp.definition.get("baseType") != "timestamp" or plant.definition.get("baseType") != "string":
        raise QuantityGap("missing_scope")
    _filters(sdk, subject, (Condition(plant, "eq", grant.terms.plant), Condition(stamp, "eq", at)))
    scale = docs[unit] if unit else None
    selected = _value_columns(subject, docs[value], scale)
    if not selected:
        raise QuantityGap("missing_unit")
    local = limit(owner) if owner.ref in texts else None
    extra = tuple(by_ref[r] for r in permission.display)
    columns = {d.ref: d for d in (*selected, *extra, stamp, *((local.column,) if local else ()))}
    _projection(sdk, subject, tuple(columns.values()))
    display = [owner, plant.ref, *columns]
    link = upstream = None
    if edge:
        link = relation(subject, edge)
        upstream = limit(upper)
        _projection(sdk, link.target, (upstream.column,))
        display.extend((edge, upper, upstream.column.ref))
    if other:
        # 同批原件只证明另一组定义确实存在。它不参与快照绑定、行查询或计算。
        alternate = obj(other.subject)
        relation(alternate, other.edge)
        _projection(sdk, alternate, (docs[other.category], docs[other.amount]))
        display.extend(other)
    if any(not (docs[r].definition.get("name") or "").strip() for r in display if r.kind != "linkType"):
        raise QuantityGap("incomplete")
    label, prompt = docs[value].definition["name"], None
    if weak or limitation or proposal:
        zone = session.directory_zone(session.view.zone)
        if not zone:
            raise QuantityGap("invalid_time")

        source = subject.detail.definition["name"]
        # 问量原文已带单位时只引一次。用户确认的只有这一项逐笔读取，其他口径只作对照。
        scale_text = f"（{requested_unit}）" if requested_unit and not wording else ""
        field = f"{source}的“{label}”{scale_text}"
        prompt = f"“{wording}”按{field}逐笔查吗？" if wording else f"逐笔查{field}吗？"
        if proposal:
            prompt += "只看原值，不跨行合计。"
        if limitation:
            prompt += limitation
        conditions = [f"{plant.definition['name']} {grant.terms.plant}"]
        for term in (local, upstream):
            if term:
                name = term.column.definition["name"]
                if term is upstream:
                    target = docs[upper].definition["name"]
                    name = f"关联{name}" if name.startswith(target) else f"关联{target}的{name}"
                operator = "含" if term.contains else "等于"
                conditions.append(f"{name}{operator}“{term.value}”")
        # 范围与两种时点放在一起，候选解释另列，避免看成额外的筛选条件。
        prompt += "\n" + "，".join(conditions) + "。"
        instant = moment(at, zone)
        prompt += f"取 {instant} 的快照"
        if link:
            # 在业务时区按日去重。跨日保留完整日期，同日仍保留时分秒和时区偏移。
            observed = moment(grant.terms.as_of, zone).removeprefix(instant.partition(" ")[0] + " ")
            prompt += f"，关联名称按 {observed} 核对"
        prompt += "。"
        alternatives = []
        if contrast:
            query, compared, note = contrast
            display.extend((query, compared))
            alternatives.append(note)
        if other:
            title, category, amount = (docs[r].definition["name"] for r in other[:3])
            # 仅合并同一获准主体的两项解释，同名不足以认定是同一主体。
            prefix = "" if contrast and contrast[1] == other.subject else f"{title}的"
            alternatives.append(f"{prefix}原值“{amount}”（按“{category}”筛选）")
        if alternatives:
            prompt += f"\n本次不采用{'和'.join(alternatives)}。"
    return ObjectPlan(
        subject, plant, docs[value], scale, extra, local, upstream, link, label, prompt,
        tuple(DefinitionRef(*r) for r in dict.fromkeys(display)), permission, limitation, proposal, requested_unit,
    )


async def prepare_values(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, grant: ScopeGrant,
    access: DeliveryAccess, policy: ValuePolicy, *, coverage: list[Mention] | None = None, asking: bool = False,
    co_required: tuple[CatalogRef, ...] = (), batch_subject: str | None = None, confirm_name: bool = False,
) -> ObjectPlan | str:
    """首问和补答都只核定义。组合调用须传入 coverage，在同批核准后合并复核整句及比较含义。"""
    if stop := words.check():
        return stop
    if not {"objectType", "property"} <= set(words.kinds):
        return "not_authorized"
    stable = value_owner(words, basis)
    if not stable or (coverage is None and (asking or co_required or confirm_name)):
        return "unsupported"
    goal, = basis.goals
    standalone = coverage is None and basis.version in DISCOVERY_VERSIONS
    if goal.gap == "ambiguous" and not standalone:
        return "clarify"
    if goal.gap not in ("none", "missing", "ambiguous") or goal.target not in goal.focus.candidates:
        return "unsupported"
    if (
        type(grant) is not ScopeGrant or grant.terms.error() or grant.context.get("asOf") != grant.terms.as_of
        or event_instant(grant.terms.as_of) != words.intake.observed_at
        or (session.view.task_id, session.view.authorization) != (access.owner.run_id, access.authorization)
        or (session.access._application, session.access._ontology) != (access.owner.application, access.owner.ontology)
    ):
        return "missing_scope"
    rows = {ref: row for ref, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
    refs = {DefinitionRef(*r): r for r in rows}
    properties = {r.ref: r for r in rows if r.kind == "property"}
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    try:
        owner, value = refs[stable], refs[goal.target]
        upper = edge = None
        # 提议可能从名称端指向多笔记录。只保留原边，实际读取须从原值主体独立核实单值方向。
        path = goal.paths[0] if goal.paths else None
        relation = path.steps[0].relation if path else goal.relation
        if relation:
            if "linkType" not in words.kinds:
                return "not_authorized"
            edge = refs[relation]
            if edge.kind != "linkType" or not (name := _upstream(rows[edge], owner.ref)):
                return "invalid_link"
            upper = types[name]
            peers = session._link_rows(owner, upper)
            if isinstance(peers, str):
                return peers
            if _one([ref for ref, _ in peers.items]) != edge:
                return "invalid_link"
        proposal = fragment = None
        if path:
            if basis.version not in PATH_VERSIONS or not upper or (goal.relation and goal.relation != relation):
                return "invalid_link"
            if {path.start, path.end} != {stable, DefinitionRef(*upper)}:
                return "invalid_link"
            fragment = _amount_word(goal)
            if path.start != stable or fragment:
                proposal = basis
        # 缺的是候选提示还是实际条件，由下游按两端原文和完整目录复核。确认前不读实例。
        uncertain = goal.gap == "ambiguous" or (standalone and goal.gap == "missing" and path is not None)
        if goal.gap == "missing" and proposal and not uncertain:
            return "unsupported"
        # 事实提议不填写歧义标记。两段合为一列值时仍需确认，恢复时对照原提议重建。
        if uncertain or standalone and basis.version in FACT_VERSIONS:
            goal = _classification(
                session.view.question, goal, rows, owner, recover=standalone and path is not None and basis.version in NARROW_VERSIONS,
            )
            uncertain = uncertain or goal is not basis.goals[0]
        if standalone and path and basis.version in FACT_VERSIONS:
            # 列名短称和问量可在同一引文。只分离提问成分，短称仍按原位置核查并随竞争解释一起确认。
            word = goal.focus.mention
            ask = _ASK.search(word.text)
            term = normalized(word.text[:ask.start()]) if ask else ""
            if len(term) >= 2 and any(term in name for name in _labels(rows[value])):
                focus = replace(goal.focus, mention=Mention(word.start + ask.start(), word.text[ask.start():]))
                goal = replace(goal, focus=focus)
                uncertain = True
        requested = asked_unit(goal.focus.mention, rows[value]) if standalone else None
        has_tail = standalone and bool(_amount_tail(goal.focus.mention))
        asking_amount = has_tail or _asks_amount(goal.focus.mention)
        spoken = standalone and (
            has_tail or (uncertain and asking_amount) or any(p.role == "time" for p in goal.support)
        )
        if spoken or uncertain:
            if goal.focus.candidates != {goal.target}:
                return "clarify"
            check_unit(rows[value], requested)
            proposal = basis
        paired_amount = bool(path and standalone and asking_amount and any(p.role == "condition" for p in goal.support))
        texts, subjects, weak, limitation, wording = _conditions(
            session.view.question, rows, goal, owner, upper,
            linked=bool(path and proposal), fragment=fragment, coverage=coverage, spoken=spoken,
            paired_amount=paired_amount,
        )
        if paired_amount and not subjects:
            proposal = basis
        linked_amount = coverage is None and not subjects and proposal is not None and not fragment and asking_amount
        if not subjects and upper and owner.ref in texts and (linked_amount or asking and batch_subject):
            # 两端原词都已核准。把分类全段用作值，不能再拿其中的字指定类型。
            # 从完整目录反查所有可按这两处条件检索的主体，只有组合时才排除已承担差额的主体。
            origins = _origins(rows, {upper.ref})
            if asking and batch_subject:
                origins.discard(batch_subject)
            subjects = origins & {
                d["objectType"] for r, d in rows.items() if r.kind == "property" and _text_column(d, upstream=False)
            }
            if owner.ref not in subjects:
                return "invalid_proposal"
        generic, contrast, alternative = _target(
            words, goal, rows, owner, value, subjects, fragment, asking=asking, compare_sources=linked_amount,
            unit=requested, confirm_name=confirm_name,
        )
        other = _other_read(
            session, rows, goal, owner, upper, texts, types[rows[alternative]["objectType"]], alternative,
        ) if alternative else None

        # 只有完整解释已成立，才可查这个类型的受信快照与单厂行权，绝不借获准类型反选目标。
        snapshot = grant.snapshot_for(owner.ref)
        if not snapshot or upper and grant.snapshot_for(upper.ref):
            return "snapshot_required"
        permission = policy(access, stable) if policy else None
        if (
            type(permission) is not ValueAccess or type(permission.display) is not tuple
            or type(permission.global_targets) is not tuple
            or any(type(r) is not DefinitionRef or r.kind != "objectType" for r in permission.global_targets)
            or any(
                type(r) is not DefinitionRef or r.kind != "property" or r not in refs
                or rows[refs[r]]["objectType"] != owner.ref
                for r in (permission.plant, *permission.display)
            )
        ):
            return "not_authorized"
        required = {owner, value, refs[snapshot.property], refs[permission.plant], *(refs[r] for r in permission.display)}
        required.update(column for column, _, _ in texts.values())
        if edge:
            required.update((edge, upper))
        if other:
            required.update(other)
        for ref in (owner, upper, other.subject if other else None):
            if ref is None:
                continue
            if not (pk := _primary(rows[ref], properties)):
                return "missing_key"
            required.add(pk)
        unit = _unit_ref(session, rows, properties, owner, value)
        if unit:
            required.add(unit)
        # 两组共用的定义只取一次，不能因重复展开依赖而替换已绑定的原件。
        if any(type(r) is not CatalogRef or refs.get(DefinitionRef(*r)) is not r for r in co_required):
            return "stale"
        required.update(co_required)
        if stop := words.check() or await session.verify(tuple(r for r in rows if r in required)):
            return stop
        if permission != policy(access, stable):
            return "not_authorized"
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        return _compose(
            session, grant, permission, owner, value, unit, edge, upper, texts, weak or generic, limitation,
            proposal, contrast, other, wording=wording, requested_unit=requested,
        )
    except QuantityGap as error:
        return str(error)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError):
        return "incomplete"
