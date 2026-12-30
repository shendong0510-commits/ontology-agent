"""在同一次授权里核对原话和目录，为按键或按条件核实属性提供同版定义。"""

import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import CatalogRef, DefinitionDetail, ObjectType
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform._read import ReadFailure, same_value
from ontology_agent.adapters.platform.query import _projection
from ontology_agent.agent import grounding
from ontology_agent.domain.grounding import Mention

from .definition_checks import consistent_definitions
from .grounding import DefinitionSession, InitialTask
from .mention_proposals import MentionGrant, MentionInput
from .property_units import matches_unit, same_unit
from .value_mentions import ValueMention, ValueMentions, propose_value_mentions

if TYPE_CHECKING:
    from .filtered_goal import FilteredGoal


@dataclass(frozen=True, repr=False)
class PropertyGoal:
    """一项待证原值。键按定义解释，三个原词仍保留原始字形和独立出处。"""

    subject: ValueMention
    reference: ValueMention
    focus: ValueMention
    key_source: Mention
    owner: ObjectType
    key: str | int
    attribute: DefinitionDetail
    unit_property: DefinitionDetail | None = None

    @property
    def columns(self) -> tuple[DefinitionDetail, ...]:
        """单位依据不足时本项无可派发选列。只认量值定义，不能由调用方另配一个单位。"""
        return _value_columns(self.owner, self.attribute, self.unit_property)


def _value_columns(
    owner: ObjectType, attribute: DefinitionDetail, unit: DefinitionDetail | None,
) -> tuple[DefinitionDetail, ...]:
    """所求列和筛选条件沿用同一个计量声明。同行单位还须核实归属、依赖和列类型。"""
    doc = attribute.definition
    if "unit" not in doc and "unitProperty" not in doc:
        return () if unit or doc.get("role") in ("quantity", "amount") else (attribute,)
    if doc.get("baseType") not in ("integer", "decimal") or not matches_unit(
        doc, fixed=doc.get("unit"), column=unit.ref.ref if unit else None,
    ):
        return ()
    if "unit" in doc:
        return () if unit else (attribute,)
    if (
        unit is None or unit.ref.kind != "property" or unit.ref.ref == attribute.ref.ref
        or unit.ref.ref.partition(".")[0] != owner.name
        or unit.definition.get("objectType") != owner.name or owner.detail.ref not in unit.requires
        or unit.definition.get("baseType") != "string"
    ):
        return ()
    return attribute, unit


@dataclass(frozen=True, repr=False)
class GoalChoice:
    """一处需要用户区分或确认的含义。平台原件仅供运行端另行核准展示。"""

    word: ValueMention
    candidates: tuple[DefinitionDetail, ...]


@dataclass(frozen=True)
class GoalIntake:
    """保留原话、提议、已核条件和未能落实的片段。只有 bound 可提供目标。"""

    reason: str
    question: str = field(repr=False)
    observed_at: datetime = field(repr=False)
    confirmed: tuple[ValueMention, ...] = field(repr=False)
    mentions: tuple[ValueMention, ...] = field(default=(), repr=False)
    unresolved: tuple[Mention, ...] = field(default=(), repr=False)
    _goals: tuple[PropertyGoal, ...] | tuple[FilteredGoal] = field(default=(), repr=False)
    _choice: GoalChoice | None = field(default=None, repr=False)
    _check: Callable[[GoalIntake], bool] | None = field(default=None, repr=False)

    def current(self) -> tuple[PropertyGoal, ...] | tuple[FilteredGoal] | None:
        """派发和读后都要重核。开出同次业务清单不改变原始待证条件。"""
        return self._goals if self.reason == "bound" and self._check and self._check(self) else None

    def clarification(self) -> GoalChoice | None:
        """授权或竞争项变化后不再提供旧选项。"""
        return self._choice if self._choice and self._check and self._check(self) else None


# 先扣除已核语义，再检查剩余词。时间、比较、否定、范围和未知文字都不能被当作连接词。
_NEUTRAL = re.compile(r"(?:\s|请问|请|帮我|查询|查下|查|看|一下|原值|多少|什么|的|是|为|呢|呀|啊|[=：:])*+")
_CLAUSE = re.compile(r"[^，,；;。？！?!\r\n]+")
_IDENTIFIER = re.compile(r"-?[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*")


def _primary(row: dict, properties: dict[str, CatalogRef]) -> CatalogRef | None:
    """只从类型声明取得主键引用，不能按常见列名补齐。"""
    primary = row.get("primaryKey")
    name = primary.get("property") if type(primary) is dict else None
    return properties.get(name) if type(name) is str else None


def _unit_ref(
    session: DefinitionSession, rows: dict[CatalogRef, dict], properties: dict[str, CatalogRef],
    owner: CatalogRef, column: CatalogRef,
) -> CatalogRef | None:
    """unitProperty 未必在 requires 中。只将同对象上有效的单位列放入详情请求。"""
    name = rows[column].get("unitProperty")
    unit = properties.get(name) if type(name) is str else None
    if (
        unit and unit != column and "unit" not in rows[column]
        and name.partition(".")[0] == owner.ref and rows[unit].get("objectType") == owner.ref
        and grounding.usable(rows[unit].get("status"), session.allow_trial)
    ):
        return unit
    return None


def _key_source(
    question: str, start: int, end: int, words: tuple[ValueMention, ...], labels: set[str],
) -> Mention | None:
    """主键名须直接修饰同一分句里的键值，前置、后置均可。返回原文中的名称出处。"""
    ref = next(i for i, word in enumerate(words) if word.role == "reference")
    value = words[ref].mention
    # 裸键只接受单个标识符，避免提议把其他条件也吞进字符串键。
    if not _IDENTIFIER.fullmatch(value.text):
        return None
    before = words[ref - 1].end if ref else start
    after = words[ref + 1].mention.start if ref + 1 < len(words) else end
    left = question[before:value.start].rstrip()
    right = question[words[ref].end:after].lstrip()
    if left and left[-1] in "是为=：:":
        left = left[:-1].rstrip()
    if right and right[0] in "是为=：:":
        right = right[1:].lstrip()
    for label in sorted(labels, key=len, reverse=True):
        if left.endswith(label):
            return Mention(before + len(left) - len(label), label)
        if right.startswith(label):
            return Mention(after - len(right), label)
    return None


def _uncovered(
    question: str, start: int, end: int, spans: list[Mention], neutral: re.Pattern = _NEUTRAL,
) -> tuple[Mention, ...]:
    """不依赖三个角色的先后顺序。逐段保留未落实的原文，不能只取模型选中的条件。"""
    missing = []
    for word in sorted(spans, key=lambda w: w.start):
        gap = question[start:word.start]
        if not neutral.fullmatch(gap):
            missing.append(Mention(start, gap))
        # 整句所求可包含单独标出的主体。内层引文不能让已覆盖的句尾重新变成缺口。
        start = max(start, word.start + len(word.text))
    if not neutral.fullmatch(question[start:end]):
        missing.append(Mention(start, question[start:end]))
    return tuple(missing)


def leading_phrase(question: str, focus: Mention, spans: list[Mention], neutral: re.Pattern) -> Mention | None:
    """只取前一个已标片段到所求之间的连续原话。是否能随所求确认，仍由对应的声明和语义核验决定。"""
    start = max((w.start + len(w.text) for w in spans if w.start < focus.start), default=0)
    raw = question[start:focus.start]
    if neutral.fullmatch(raw) or not _CLAUSE.fullmatch(raw):
        return None
    return Mention(start + len(raw) - len(raw.lstrip()), raw.strip())


@dataclass(frozen=True, repr=False)
class _Matches:
    """在完整目录内独立召回同名和弱匹配，候选未核实前不签发可读目标。"""

    refs: tuple[CatalogRef, ...]
    reason: str


def _matches(
    session: DefinitionSession, rows: dict[CatalogRef, dict], word: Mention, owner: CatalogRef | None = None,
) -> _Matches:
    kind = "property" if owner else "objectType"
    choices = {}
    inactive = False
    for ref, row in rows.items():
        if ref.kind != kind or owner and row.get("objectType") != owner.ref:
            continue
        # 自由说明不能证明意图。只在当前访问中按平台名称、别名和完整标识检索。
        names = dict(name=row.get("name"), id=ref.ref, aliases=row.get("aliases", ()))
        if hits := grounding.match_terms(word, names):
            if not grounding.usable(row.get("status"), session.allow_trial):
                inactive = True
                continue
            choices[ref] = hits
    if not choices:
        return _Matches((), "inactive" if inactive else "no_match")
    if len(choices) > session.max_candidates:
        return _Matches((), "limit")
    reason = grounding.interpretation(tuple(choices.values()), complete=True)
    return _Matches(tuple(choices), "bound" if reason == "bound" else "clarify")


def _consistent(
    session: DefinitionSession, rows: dict[CatalogRef, dict], originals: dict[CatalogRef, DefinitionDetail],
) -> str | None:
    """逐件核对本次身份、必要依赖与可变内容。详情仅可补充目录略去的说明。"""
    if any(session.details.get(ref) is not item for ref, item in originals.items()):
        return "stale"
    return consistent_definitions(session, rows, originals)


@dataclass(frozen=True, repr=False)
class _CheckedWords:
    """原词和目录共用本次许可。分类后仍须持续核权，不可跨访问复用。"""

    intake: GoalIntake
    rows: dict[CatalogRef, dict]
    check: Callable[[], str | None]
    # 已读取完整目录并不等于获准检索链接。check 同时复核此次许可未变。
    kinds: tuple[str, ...] = ()

    def stopped(self, reason: str, *unresolved: Mention) -> GoalIntake:
        return replace(self.intake, reason=reason, unresolved=unresolved)


@dataclass(frozen=True, repr=False)
class _PropertyPlan:
    """仅凭原词和目录得到的候选，还没有读取详情或签发目标。"""

    required: tuple[CatalogRef, ...]
    units: dict[CatalogRef, CatalogRef]
    groups: tuple[
        tuple[ValueMention, ValueMention, ValueMention, Mention, CatalogRef, CatalogRef, tuple[CatalogRef, ...]], ...
    ]
    choice: tuple[ValueMention, tuple[CatalogRef, ...]] | None


async def _retained_words(
    session: DefinitionSession, grant: MentionGrant, terms: tuple[ValueMention, ...],
) -> ValueMentions:
    """补答只按原位置复核，不调模型或扣提议额度。本次访问仍只允许一批原词。"""
    task, kinds, limit = grant.task, grant.kinds, grant.max_mentions
    trial, type_limit = session.allow_trial, grant.max_type_options
    if session._proposal_started:
        return ValueMentions("already_started")
    if type(terms) is not tuple or type(limit) is not int or not 0 < len(terms) <= limit:
        return ValueMentions("limit")
    directory = None

    def check() -> str | None:
        if stop := session.check():
            return stop
        if grant.allow_question is not True:
            return "not_authorized"
        if (
            not isinstance(task, InitialTask) or grant.task is not task or session.view is not task
            or grant.kinds != kinds or type(grant.max_mentions) is not int or grant.max_mentions != limit
            or type(grant.max_type_options) is not type(type_limit) or grant.max_type_options != type_limit
            or session.allow_trial is not trial
            or directory is not None and session.directory is not directory
        ):
            return "stale"
        return None

    if stop := check():
        return ValueMentions(stop)
    end = 0
    for term in terms:
        if (
            type(term) is not ValueMention or term.role not in ("subject", "reference", "focus")
            or type(term.mention) is not Mention or term.mention.expansions
            or not grounding.valid_mention(task.question, term.mention) or term.mention.start < end
            or term.mention.text.strip() != term.mention.text
        ):
            return ValueMentions("invalid_mention")
        end = term.end
    session._proposal_started = True
    if stop := await session.open() or check():
        return ValueMentions(stop)
    directory = session.directory
    if session.directory_zone(task.zone) is None:
        return ValueMentions("invalid_zone")
    issued = ValueMentions("checked", terms, lambda batch: batch is issued and not check())
    return issued


async def _checked_words(
    session: DefinitionSession, grant: MentionGrant, model: Callable[[MentionInput], Awaitable[object]] | None,
    *, observed_at: datetime, confirmed: tuple[ValueMention, ...] = (), retained: tuple[ValueMention, ...] = (),
) -> _CheckedWords | GoalIntake:
    """首问消费一次许可，补答复核已保存的位置。原话、时间和确认条件由所有解释共用。"""
    question = grant.task.question
    terms = ()

    def stopped(reason: str, *unresolved: Mention) -> GoalIntake:
        return GoalIntake(reason, question, observed_at, confirmed, terms, unresolved)

    if type(observed_at) is not datetime or observed_at.utcoffset() is None:
        return stopped("invalid_time")
    if type(grant.kinds) is not tuple or "objectType" not in grant.kinds or "property" not in grant.kinds:
        return stopped("not_authorized")
    if type(confirmed) is not tuple or any(
        type(t) is not ValueMention or type(t.mention) is not Mention or t.mention.expansions
        or not grounding.valid_mention(question, t.mention) for t in confirmed
    ):
        return stopped("invalid_condition")

    rows = {}

    def keep_directory() -> None:
        # G23 在模型派发前已核准目录。留存当时的竞争项，不把目录加入模型输入。
        directory = session.directory
        if directory.items is not None:
            rows.update(zip(directory.refs, deepcopy(directory.items), strict=True))

    if model is None:
        batch = await _retained_words(session, grant, retained)
        if batch.reason == "checked":
            keep_directory()
    else:
        def propose(packet: MentionInput) -> Awaitable[object]:
            keep_directory()
            return model(packet)

        batch = await propose_value_mentions(session, grant, propose)
    if batch.reason != "checked":
        return stopped(batch.reason)
    terms = batch.current() or ()
    if not terms:
        return stopped("stale")
    if missing := tuple(t.mention for t in confirmed if t not in terms):
        return stopped("missing_condition", *missing)
    # 分句可能漏掉以分隔符开头的提议，先拒绝这类片段和跨句片段。
    if outside := tuple(t.mention for t in terms if not _CLAUSE.fullmatch(t.mention.text)):
        return stopped("unsupported", *outside)
    directory = session.directory
    if directory.stop:
        return stopped("incomplete")

    def check() -> str | None:
        """等待前后及交接时都保留原话许可、任务和本次完整目录。"""
        if stop := session.check():
            return stop
        if grant.allow_question is not True:
            return "not_authorized"
        if batch.current() is not terms or not same_value(list(rows.values()), list(directory.items)):
            return "stale"
        return None

    if stop := check():
        return stopped(stop)
    return _CheckedWords(GoalIntake("checked", question, observed_at, confirmed, terms), rows, check, grant.kinds)


def _property_plan(session: DefinitionSession, words_input: _CheckedWords) -> _PropertyPlan | GoalIntake:
    """逐句核对是否明确索要记录原值。此处只看目录，不能抢先签发某一种解释。"""
    rows, stopped = words_input.rows, words_input.stopped
    question, terms = words_input.intake.question, words_input.intake.mentions
    properties = {ref.ref: ref for ref in rows if ref.kind == "property"}
    required = set()
    units = {}
    groups = []
    choice = None
    # 一句一组独立原值。少一个角色也不准跨句借用，任何额外限定都必须有去向。
    for clause in _CLAUSE.finditer(question):
        start, end = clause.span()
        words = tuple(t for t in terms if start <= t.mention.start < end)
        if not words and _NEUTRAL.fullmatch(clause.group()):
            continue
        roles = {t.role: t for t in words}
        if len(words) != 3 or roles.keys() != {"subject", "reference", "focus"}:
            return stopped("unsupported", Mention(start, clause.group()))
        subject, reference, focus = roles["subject"], roles["reference"], roles["focus"]
        types = _matches(session, rows, subject.mention)
        if not types.refs:
            return stopped(types.reason, subject.mention)
        required.update(types.refs)
        labels = {"主键"}
        keys = {owner: _primary(rows[owner], properties) for owner in types.refs}
        for candidate in keys.values():
            if candidate:
                header = rows[candidate]
                labels.update(v for v in (header.get("name"), *header.get("aliases", ())) if v)
        marker = _key_source(question, start, end, words, labels)
        if marker is None:
            return stopped("unsupported", reference.mention)
        if gaps := _uncovered(question, start, end, [marker, *(word.mention for word in words)]):
            return stopped("unsupported", *gaps)
        if types.reason == "clarify":
            choice = subject, types.refs
            break
        owner, = types.refs
        key = keys[owner]
        if key is None:
            return stopped("missing_key", reference.mention)
        # 别名也可能被另一列使用。即使原文逐字命中，也不能借此把普通属性当成主键。
        if marker.text != "主键" and _matches(session, rows, marker, owner).refs != (key,):
            return stopped("unverified_key", marker)
        required.add(key)
        columns = _matches(session, rows, focus.mention, owner)
        if not columns.refs:
            return stopped(columns.reason, focus.mention)
        required.update(columns.refs)
        groups.append((subject, reference, focus, marker, owner, key, columns.refs))
        if columns.reason == "clarify":
            choice = focus, columns.refs
            break
        column, = columns.refs
        if unit := _unit_ref(session, rows, properties, owner, column):
            units[column] = unit
    if not choice:
        required.update(units.values())
    return _PropertyPlan(tuple(ref for ref in rows if ref in required), units, tuple(groups), choice)


async def _property_details(
    session: DefinitionSession, words_input: _CheckedWords, required: tuple[CatalogRef, ...],
    units: dict[CatalogRef, CatalogRef], *, choosing: bool = False,
) -> dict[CatalogRef, DefinitionDetail] | GoalIntake:
    """一次取齐属性与单位详情，归属和版本冲突不能等到查行后再补救。"""
    rows, check, stopped = words_input.rows, words_input.check, words_input.stopped
    if stop := check() or await session.verify(required):
        # 缺项时整批详情不会签发。只说明无法同时核实量值和单位，不能让用户猜缺哪列。
        return stopped("missing_unit" if stop == "missing" and units and not choosing else stop)
    originals = dict(session.details)
    if stop := check() or _consistent(session, rows, originals):
        # 只归因于能对照目录的单位冲突。其他依赖可能未列在目录中，不能据此推断缺单位。
        if stop == "conflict" and any(
            not same_unit(rows[ref], item.definition)
            or ref in units.values() and any(
                not same_value(value, item.definition.get(key)) for key, value in rows[ref].items()
            )
            for ref, item in originals.items() if ref in rows
        ):
            return stopped("missing_unit")
        return stopped(stop)
    if session.access.data_snapshot is not None:
        return stopped("stale")
    return originals


async def _issue_properties(
    session: DefinitionSession, words_input: _CheckedWords, plan: _PropertyPlan,
) -> GoalIntake:
    """按目录序一次取齐类型、主键、所问属性及同行单位，多个目标复用相同原件。"""
    rows, check, stopped = words_input.rows, words_input.check, words_input.stopped
    choice, units = plan.choice, plan.units
    originals = await _property_details(session, words_input, plan.required, units, choosing=bool(choice))
    if isinstance(originals, GoalIntake):
        return originals
    goals = []
    for subject, reference, focus, marker, owner, key, columns in plan.groups:
        obj = ObjectType(originals[owner], originals[key])
        attributes = tuple(originals[ref] for ref in columns)
        try:
            value = key_value(key_type(session.access, obj), reference.mention.text)
            _projection(session.access, obj, attributes)
        except ReadFailure as error:
            return stopped(error.stop)
        if value is None:
            return stopped("invalid_key", reference.mention)
        if not choice:
            unit = originals.get(units.get(columns[0]))
            goals.append(PropertyGoal(subject, reference, focus, marker, obj, value, attributes[0], unit))

    def current(item: GoalIntake) -> bool:
        return item is issued and not check() and not _consistent(session, rows, originals)

    ask = GoalChoice(choice[0], tuple(originals[ref] for ref in choice[1])) if choice else None
    issued = replace(
        words_input.intake, reason="clarify" if ask else "bound",
        _goals=tuple(goals), _choice=ask, _check=current,
    )
    return issued


async def intake_goals(
    session: DefinitionSession, grant: MentionGrant, model: Callable[[MentionInput], Awaitable[object]],
    *, observed_at: datetime, confirmed: tuple[ValueMention, ...] = (),
) -> GoalIntake:
    """沿用独立属性入口。一次提议后只核实属性所需定义，不发对象请求、不占首读。"""
    words = await _checked_words(session, grant, model, observed_at=observed_at, confirmed=confirmed)
    if isinstance(words, GoalIntake):
        return words
    plan = _property_plan(session, words)
    return plan if isinstance(plan, GoalIntake) else await _issue_properties(session, words, plan)
