"""在当前签发口径内核对所求和待核陈述。猜测只供交付时对照，不参与定位或计算。"""

import re
from dataclasses import dataclass, replace
from decimal import Decimal

from ontology_agent.adapters.models.protocol import COMPARISON_VERSIONS, SEMANTIC_VERSIONS
from ontology_agent.adapters.platform import MeasureItem
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .filtered_goal import _QUALIFIER, _QUANTITY
from .local_goals import ProposedGoal, ProposedPath, valid_dependencies
from .local_names import LocalRef, MeasureResultRef
from .measure_choice import excludes_missing
from .measure_goals import MeasureWords
from .measure_plan import _NOW, _one
from .name_proposal import NameBasis
from .object_plan import _RESTRICTION, asked_unit
from .proposed_scope import ProposedPhrase, _labels, _simple
from .shared_scope import difference_condition, property_subject


@dataclass(frozen=True, repr=False)
class BatchClaim:
    """part 是口径内的结果或扣减列全名。涉及全额解释时还要独立核实基准差与其余成分。"""

    part: str
    value: Decimal | None
    unit: str | None
    word: Mention
    covers_difference: bool = False


@dataclass(frozen=True, repr=False)
class BatchTerms:
    """同一次签发下按原问顺序保留各项结果。口语指代和计算口径的对应还须确认。"""

    item: MeasureItem
    targets: tuple[str, ...]
    claims: tuple[BatchClaim, ...]
    confirm: bool
    status: Mention | None = None
    requested_unit: str | None = None


_ASK = re.compile(r"(?:各|分别)?(?:为|有|是)?多少[呢吗]?$")
_SHORT = re.compile(r"(?:还|尚|相)?(?:差|少|缺|欠)(?:额|口|了)?")
_ALL = r"(?:(?:是不是|是否)\s*)?(?:全[都部]?|都|均)\s*(?:是|为|由|算)?\s*"
_NEGATION = re.compile(r"(?:还|尚|仍)?(?:没(?:有)?|未|不)")
# 只允许提问和连接成分留在引文之外。时间边界、数值、否定、额外条件各须有独立依据。
_JOIN = re.compile(
    r"(?:\s|请问|请|帮我|查(?:询|下)?|看看?|一下|各|分别|哪些|哪几笔|有|是否|是|要(?:用)?的|的|呢|吗|多少|和|与|及|且|[，,、？?。！!])*+"
)


def short_difference(text: str) -> bool:
    """这里只识别已有的差额方向。是否对应所选基准须另查完整口径和竞争项。"""
    return bool(_SHORT.fullmatch(normalized(text).removesuffix("的")))


def group_prefix(text: str, label: str) -> str | None:
    """取紧贴已声明差额名或口语方向前面的原文。保留整个方向词，避免把修饰语并进维度名。"""
    part = re.search(rf"(?:{re.escape(label)}|{_SHORT.pattern})的?$", text)
    return text[:part.start()].rstrip() if part else None


def _parts(item: MeasureItem) -> dict[LocalRef, str]:
    """依声明反查每个名称的所属。列名只在已签发的基准、主量和扣减列中有计算意义。"""
    spec = item.definition["measure"]
    base, balance = spec["baseline"], spec.get("balance", {})
    query = DefinitionRef(*item.ref)
    parts: dict[LocalRef, str] = {
        query: "quantity", MeasureResultRef(query, "difference", base["differenceName"]): "difference",
    }
    if balance:
        parts[MeasureResultRef(query, "balance", balance["name"])] = "balance"
    for ref in item.requires:
        if ref.kind != "property":
            continue
        if ref.ref == base["quantity"]:
            parts[DefinitionRef(*ref)] = "baseline"
        elif ref.ref in balance.get("deductions", ()):
            parts[DefinitionRef(*ref)] = ref.ref
        elif ref.ref == spec["quantity"]:
            parts[DefinitionRef(*ref)] = "quantity"
    return parts


def bound_pair(goals: tuple[ProposedGoal, ...]) -> tuple[ProposedGoal, ProposedGoal] | None:
    """只取唯一共用原词的量对。另问的未解项独立核对，依赖主项的追问不能随两量交换。"""
    linked = [g for g in goals if g.intent]
    if len(linked) != 1 or linked[0].intent != "pair" or not valid_dependencies(goals):
        return None
    member, = linked
    pair = (member, next(g for g in goals if g.target == member.depends_on))
    by_op = {g.operation: g for g in pair}
    if by_op.keys() != {"measure", "read"}:
        return None
    main, other = by_op["measure"], by_op["read"]
    if main.focus == other.focus and set(main.support) == set(other.support) and set(main.claims) == set(other.claims):
        return main, other


def declared_baseline(item: MeasureItem, amount: LocalRef, base: LocalRef) -> bool:
    """引文去重与取证共用带版声明。另一口径或同名数量列不能替代该基准。"""
    return (amount == DefinitionRef(*item.ref) and "baseline" in item.definition["measure"]
            and _parts(item).get(base) == "baseline")


def declared_deduction(items: tuple[MeasureItem, ...], delta: LocalRef, field: LocalRef) -> MeasureItem | None:
    """只认同一已发布差额的唯一扣减项。纠正和首次解释都不能凭两列相邻推断归因。"""
    if (isinstance(delta, MeasureResultRef) and delta.part == "difference"
            and isinstance(field, DefinitionRef) and field.kind == "property"):
        return next((i for i in items if DefinitionRef(*i.ref) == delta.query
                     and i.definition["measure"].get("balance", {}).get("deductions") == [field.ref]), None)


def _stated_quantity(text: str) -> re.Match[str] | None:
    """只规范化数字。单位从原问原样保留，不能因为匹配名称就改写大小写或换算。"""
    return _QUANTITY.fullmatch(re.sub(r"^[０-９0-9.．]+", lambda m: normalized(m[0]), text))


def align_attribution(pair, question, refs, measures, version) -> None:
    """两端同引整句或差额谓词时，将原位的报数与扣减追问分开。只更新本轮解释副本。"""
    from .inline_goals import _focus_piece, _occurrence, locate_quote

    by_op = {g["operation"]: g for g in pair}
    if by_op.keys() != {"measure", "read"}:
        return
    goal, other = by_op["measure"], by_op["read"]
    delta, field = goal["target"], other["target"]
    amounts = [p for p in (*goal["support"], *goal["claims"]) if p["role"] == "quantity"]
    causes = [p for p in goal["claims"] if p["role"] != "quantity"]
    if (len(amounts) != 1 or amounts[0]["candidates"] != [delta] or len(causes) != 1
            or causes[0]["role"] != "condition" or causes[0]["candidates"] != [field]
            or not declared_deduction(measures, refs[delta - 1], refs[field - 1])):
        return

    def locate(part):
        return locate_quote(question, part["text"], part["occurrence"], version)

    amount, cause = amounts[0], causes[0]
    focus, value, ask = map(locate, (goal["focus"], amount, cause))
    if not focus or not value or not ask:
        return
    end = value.start + len(value.text)
    if (end > ask.start or focus.start >= value.start or not value.text[0].isdecimal()
            or not (stated := _stated_quantity(value.text)) or re.search(r"\d", stated[2])):
        return
    cuts = {(w.start, w.start + len(w.text)): p["role"] for p in (*goal["support"], *goal["claims"])
            if (w := locate(p)) and focus.start <= w.start < focus.start + len(focus.text)}
    predicate = _focus_piece(question, focus, cuts)
    # 只接回数字前紧邻的唯一谓词。原单位、空白与定位值仍在原处，方向和全额归因交原核验器。
    if (not predicate or re.search(r"\d", predicate.text)
            or question[predicate.start:value.start].rstrip(" \t\u3000") != predicate.text):
        return
    statement = Mention(predicate.start, question[predicate.start:end])
    occurrence = _occurrence(question, statement)
    if locate_quote(question, statement.text, occurrence, version) != statement:
        return
    for member in pair:
        member["focus"] = dict(member["focus"], text=cause["text"], occurrence=cause["occurrence"])
        member["support"] = [p for p in member["support"] if p["role"] != "quantity"]
        member["claims"] = [dict(amount, text=statement.text, occurrence=occurrence)]


def status_pair(goals: tuple[ProposedGoal, ...], item: MeasureItem, version: str | None) -> ProposedGoal | None:
    """合写的口径与同行基准只提供一种候选读法。保留原主项供跟进核对，方向另由原话和声明核定。"""
    if version not in COMPARISON_VERSIONS or len(goals) != 2 or not (pair := bound_pair(goals)):
        return None
    amount, base = pair
    if (not declared_baseline(item, amount.target, base.target)
            or amount.focus.candidates != {amount.target, base.target} or amount.claims
            or set(amount.paths) != set(base.paths) or any(g.gap != "none" for g in pair)):
        return None
    return base if amount.intent else amount


def split_report(goal: ProposedGoal, item: MeasureItem) -> tuple[ProposedPhrase, ...]:
    """只核同一差额与唯一扣减项的报数。数字可提示两量，谓词须唯一指向差额。"""
    if len(goal.claims) != 3:
        return ()
    direction, value, unit = sorted(goal.claims, key=lambda p: p.mention.start)
    spec = item.definition["measure"]
    # 签发时已逐列核实扣减与计入量共用明细单位。不能用别的同名列或量值代替单位列。
    units = {spec["baseline"]["unit"], spec["unit"]}
    columns = {DefinitionRef(*r) for r in item.requires if r.kind == "property" and r.ref in units}
    if (
        direction.role != "condition" or direction.candidates != {goal.target}
        or value.role != "quantity" or unit.role != "quantity"
        or (value.candidates and goal.target not in value.candidates)
        or not value.candidates <= goal.focus.candidates or not unit.candidates <= columns
    ):
        return ()
    return direction, value, unit


def _statement(goal: ProposedGoal, question: str, item: MeasureItem | None = None) -> tuple[ProposedPhrase, ...]:
    """分写报数只在声明核准后沿原文接回。整段与分写共用数字、方向和限定核验。"""
    if item and (parts := split_report(goal, item)):
        predicate, value, unit = (p.mention for p in parts)
        text = question[predicate.start:unit.start + len(unit.text)]
        # 只跨横向空白。单位列只能说明量纲出处，不能把另一个数字一起并入单位。
        if (
            not re.fullmatch(r"[０-９0-9]+(?:[.．][０-９0-9]+)?", value.text)
            or re.search(r"\d", predicate.text) or re.search(r"\d", unit.text) or len(text.splitlines()) != 1
            or question[predicate.start + len(predicate.text):value.start].strip()
            or question[value.start + len(value.text):unit.start].strip()
        ):
            raise QuantityGap("unsupported")
        phrase = replace(parts[0], mention=Mention(predicate.start, text))
    elif len(goal.claims) == 1:
        phrase, = goal.claims
    else:
        return goal.claims
    word = phrase.mention
    number = re.search(r"[０-９0-9]", word.text)
    if not number or phrase.role not in ("condition", "quantity"):
        raise QuantityGap("unsupported")
    at = word.start + number.start()
    start = word.start
    if not number.start():
        # 不向前搜某个动词，否则会跨过否定、比较或另一项条件。原件和实际报数都保留原位。
        prior = max((p for p in (*goal.support, goal.focus) if p.mention.start < at),
                    key=lambda p: p.mention.start, default=None)
        start = prior.mention.start + len(prior.mention.text) if prior else 0
        # 紧邻的方向可能另标成条件。已指向某列的限定不能移作报数，也不跨过任何实词。
        if (prior and prior.role == "condition" and prior.candidates <= {goal.target}
                and not question[start:at].strip()):
            start = prior.mention.start
        else:
            start += _JOIN.match(question[start:at]).end()
    left = question[start:at].rstrip()
    if not left or _QUALIFIER.search(left) or _RESTRICTION.search(left):
        raise QuantityGap("unsupported")
    return (
        replace(phrase, role="condition", mention=Mention(start, left)),
        replace(phrase, role="quantity", mention=Mention(at, word.text[number.start():])),
    )


def reported_difference(
    goal: ProposedGoal, question: str, item: MeasureItem | None,
) -> tuple[ProposedPhrase, ...]:
    """纠正与取证共用方向和报数归属。只标明扣减项的数字不能当成差额。"""
    claims = _statement(goal, question, item) if item else goal.claims
    if (len(claims) != 2 or {p.role for p in claims} != {"condition", "quantity"}
            or any(not p.candidates <= {goal.target} for p in claims)):
        raise QuantityGap("unsupported")
    return claims


def shared_claim(words: MeasureWords, basis: NameBasis) -> ProposedGoal | None:
    """共用一句全额追问时，按同一口径拆出差额陈述和扣减项。只供后续核对，不改原提议。"""
    goals = basis.goals
    if len(goals) != 2 or goals[0].focus != goals[1].focus or not any(g.claims for g in goals):
        return None
    delta = _one([g for g in goals if g.operation == "measure"])
    detail = _one([g for g in goals if g.operation == "read"])
    paired = any(g.intent == "pair" for g in goals)
    if (
        basis.combine != "separate" or delta.gap != "none" or detail.gap != "none"
        or not isinstance(delta.target, MeasureResultRef) or delta.target.part != "difference"
        or not isinstance(detail.target, DefinitionRef) or detail.target.kind != "property"
        or delta.focus.candidates != {delta.target, detail.target}
        or set(delta.support) != set(detail.support) or not set(detail.claims) <= set(delta.claims)
        or not paired and set(delta.claims) != set(detail.claims)
        or not paired and any(p.role not in ("reference", "subject") for p in delta.support)
    ):
        raise QuantityGap("unsupported")
    item = words.measure(delta.measure)
    if not item or not excludes_missing(words, item):
        raise QuantityGap("incomplete")
    spec = item.definition["measure"]
    if not declared_deduction((item,), delta.target, detail.target):
        raise QuantityGap("unsupported")
    claims = reported_difference(delta, words.intake.question, item if paired else None)

    paths = basis.paths
    if not paired:
        # 旧提议没有显式依赖，仍须由两项各自的路径证明作用于同一组主体。
        prefixes = {p.steps for p in delta.paths}
        suffix = _one(list({p.steps[-1] for p in detail.paths if p.steps[-1].relation.ref == spec["subjectLink"]}))
        if not prefixes or {p.steps for p in detail.paths} != {(*steps, suffix) for steps in prefixes}:
            raise QuantityGap("invalid_link")
        paths = (*delta.paths, ProposedPath(suffix.start, (suffix,)))
    # 原文报数只与差额比较。将两处明确的目标分给各自的引文，其余竞争、方向与名称仍交原核验器。
    claims = tuple(replace(p, candidates=frozenset({delta.target})) if p.role == "condition" else p
                   for p in claims)
    support = tuple(p for p in detail.support if all(p.mention != c.mention for c in claims))
    return replace(detail, focus=replace(detail.focus, candidates=frozenset({detail.target})),
                   paths=paths, claims=claims, support=support)


def _verify_name(text: str, part: str, labels: dict[str, set[str]], competing: set[str]) -> bool | None:
    """正式名称无需确认，简称要确认。主量和差额没有直接名称依据时，另核能否提出读法。"""
    raw = normalized(text)
    term = _ASK.sub("", raw).strip().removesuffix("吗").removesuffix("的")
    variants = {raw, term} - {""}
    if variants & competing or any(variants & names for key, names in labels.items() if key != part):
        raise QuantityGap("clarify")
    if variants & labels[part]:
        return False
    if part == "difference":
        if _SHORT.fullmatch(term):
            return True
        # “少做了”还含一个动作。动作须有本口径的名称依据，缺量的判断需用户核准。
        action = re.fullmatch(r"(?:还|尚)?(?:少|缺)([\u4e00-\u9fff]{1,4}?)了?", term)
        if action and any(action[1] in name for name in labels["quantity"]):
            return True
    # 口语中动作可能没有“数量”后缀。只去掉量纲问法，不能把任意子串当成正式属性。
    core = term.removesuffix("了")

    def shared(names):
        return len(core) >= 2 and any(re.sub(r"(?:数量|总数|总量|量|数)$", "", name) == core for name in names)

    if shared(competing):
        raise QuantityGap("clarify")
    matches = [key for key, names in labels.items() if shared(names)]
    if not matches and part in ("difference", "quantity"):
        return None
    if _one(matches) != part:
        raise QuantityGap("unsupported")
    return True


def _quantity_action(goal: ProposedGoal, item: MeasureItem, words: MeasureWords, rows, labels) -> None:
    """动作只能支持一次具名确认。按完整目录排除相同动作的其他口径、原值和计算结果。"""
    if goal.focus.candidates != {goal.target} or goal.claims or not excludes_missing(words, item):
        raise QuantityGap("unsupported")
    spec = item.definition["measure"]
    raw = normalized(goal.focus.mention.text).removesuffix("?")
    term = _ASK.sub("", raw).strip().removesuffix("了")
    core = re.sub(r"^已(?:经)?", "", term).strip()
    # 动作须在名称起首，完成助词可省。不能把“未完成”当成“完成”，或把差额方向并入动作。
    if (len(core) < 2 or not _simple(core) or _QUALIFIER.search(core) or _RESTRICTION.search(core)
            or _QUALIFIER.search(spec["name"])
            or not any(re.sub(r"^已(?:经)?", "", name).startswith(core)
                       and not _QUALIFIER.search(name) and not _RESTRICTION.search(name)
                       for name in labels["quantity"])):
        raise QuantityGap("unsupported")
    rivals = set().union(*(group for part, group in labels.items() if part != "quantity"))
    for other in words.measures.items:
        if other is item:
            continue
        measure = other.definition["measure"]
        if measure["subject"] == spec["subject"]:
            raise QuantityGap("clarify")
        rivals.update(_labels(measure))
        rivals.update(normalized(name) for name in (measure.get("baseline", {}).get("differenceName"),
                                                     measure.get("balance", {}).get("name")) if name)
    for ref, row in rows.items():
        # 同动作的状态、时刻不提供另一项数量。明细原值本身仍须与主量区分。
        if ref.kind == "property" and row.get("baseType") in ("decimal", "integer"):
            rivals.update(_labels(row))
        elif ref.kind in ("function", "query") and ref != goal.target:
            rivals.update(_labels(row))
            rivals.update(normalized(o["label"]) for o in row.get("outputs", {}).values() if o.get("label"))
    if any(core in name or len(name) >= 2 and name in core for name in rivals):
        raise QuantityGap("clarify")


def _unique_difference(item: MeasureItem, words: MeasureWords) -> None:
    """口语方向不能排除同一主体的另一份基准。"""
    if not excludes_missing(words, item):
        raise QuantityGap("incomplete")
    if any(other is not item and "baseline" in (m := other.definition["measure"])
           and m["subject"] == item.definition["measure"]["subject"] for other in words.measures.items):
        raise QuantityGap("clarify")


def _difference_value(
    goal: ProposedGoal, item: MeasureItem, words: MeasureWords, labels, competing,
) -> BatchTerms | None:
    """问量词后是要核实的单位。口语方向只指向已选差额，不能据此筛掉零值或超额的主体。"""
    word = goal.focus.mention
    text = word.text.rstrip("？?").removesuffix("呢").removesuffix("吗").rstrip()
    if "多少" not in text:
        return None
    if text.count("多少") != 1:
        raise QuantityGap("clarify")
    start = text.index("多少")
    unit = asked_unit(Mention(word.start + start, text[start:]))
    # 普通问量沿用已核准的名称和组合读法，组合焦点可以同时引用基准与差额。
    observing = re.match(_NOW, text)
    if not unit and not observing:
        return None
    if goal.focus.candidates != {goal.target}:
        raise QuantityGap("clarify")
    # 先核完整名称。只有未命名的观察用语可省，业务时刻仍须作为独立条件核对。
    raw = text[:start + len("多少")]
    weak = _verify_name(raw, "difference", labels, competing)
    if weak is None and observing:
        weak = _verify_name(raw[observing.end():], "difference", labels, competing)
    if weak is None:
        raise QuantityGap("unsupported")
    if weak:
        _unique_difference(item, words)
        if labels["difference"] & competing:
            raise QuantityGap("clarify")
    return BatchTerms(item, ("difference",), (), weak or bool(unit), requested_unit=unit)


def status_words(raw, owner, rows, version, *, head=None):
    """从同一处所求分出完整主体前缀和状态。归并重复集合与读前核实均须排除其他类型。"""
    from .path_plan import _JOIN as path_word

    # 复用集合问词，只把它与指称分开。主体简称的右界仍须由分列的判据或否定原词给出。
    ask = path_word.match(raw) if version in SEMANTIC_VERSIONS and raw.startswith("哪") else None
    types = [(r, name) for r in rows if r.kind == "objectType" for name in _labels(rows[r]) if len(name) >= 2]
    names = [(r, name) for r, name in types if name in raw]
    if not names:
        head = head if head is not None else _NEGATION.split(raw, maxsplit=1)[0]
        short = head[ask.end() if ask else _JOIN.match(head).end():].strip()
        if (len(short) >= 2 and not any(c.isnumeric() for c in short)
                and not _QUALIFIER.search(short) and not _RESTRICTION.search(short)):
            names = [(r, short) for r, name in types if short in name]
    if _one(list({r for r, _ in names})) != owner:
        raise QuantityGap("invalid_proposal")
    left, name, right = raw.partition(max((name for _, name in names), key=len))
    prefix = left + name if _JOIN.fullmatch(left[ask.end() if ask else 0:]) else ""
    predicate = _one([s.strip() for s in ("" if prefix else left, right) if not _JOIN.fullmatch(s)])
    return prefix, predicate


def _status(
    goal: ProposedGoal, item: MeasureItem, words: MeasureWords, rows, labels, competing, *, word: Mention | None = None,
    paired: bool = False, version: str | None = None,
) -> Mention:
    """口语不能证明用户指哪项量。主体和完整声明须独立排除竞争，原词只供确认，不作筛选。"""
    spec = item.definition["measure"]
    subjects = [p for p in goal.support if p.role == "subject" and not property_subject(p)]
    owner = _one([r for r in rows if r.kind == "objectType" and r.ref == spec["subject"]])
    # 合写量对已由 status_pair 逐端核过候选。单列差额最多可另带其所属类型。
    if (goal.claims or (not paired and not goal.focus.candidates <= {goal.target, owner})
            or subjects and _one(subjects).candidates != {owner}):
        raise QuantityGap("invalid_proposal")
    _unique_difference(item, words)

    full = word or goal.focus.mention
    raw = normalized(full.text).removesuffix("?")
    if not subjects:
        head = normalized(goal.focus.mention.text) if word else None
        _, raw = status_words(raw, owner, rows, version, head=head)
    # 合写的两量本身没有方向。与整句所求一样，肯定式须有差额依据，否定缺口也不能读成正差额。
    core = raw[negative.end():] if (negative := _NEGATION.match(raw)) else raw
    if (paired or not subjects) and not negative and _verify_name(raw, "difference", labels, competing) is None:
        raise QuantityGap("unsupported")
    if (negative and _SHORT.match(core) or not _simple(core)
            or _QUALIFIER.search(core) or _RESTRICTION.search(core)
            or re.search(r"排|按|累计|不[含算计]|忽略", raw)):
        raise QuantityGap("unsupported")
    # 同名非差额属性和引文中另一个明确列名，即使未进小表也不能用一次同意消除。
    names = competing.union(*(v for k, v in labels.items() if k != "difference"))
    for row in rows.values():
        names.update(_labels(row))
    if labels["difference"] & names or any(n == core or len(n) >= 2 and n in raw for n in names):
        raise QuantityGap("clarify")
    return full


def batch_terms(words: MeasureWords, basis: NameBasis, rows: dict[DefinitionRef, dict]) -> BatchTerms:
    """所求必须回到同一份口径。猜测中的列或孤立的基准值不能触发未获准的明细查询。"""
    goals = basis.goals
    if basis.combine != "separate" or any(
        g.operation not in ("measure", "read") or g.gap != "none" or g.target not in g.focus.candidates
        for g in goals
    ):
        raise QuantityGap("unsupported")
    query = _one(list({g.measure for g in goals if g.measure}))
    item = words.measure(query)
    if not item or query not in rows or any(DefinitionRef(*ref) not in rows for ref in item.requires):
        raise QuantityGap("incomplete")
    spec = item.definition["measure"]
    if "baseline" not in spec:
        raise QuantityGap("missing_baseline")
    parts = _parts(item)
    labels = {"quantity": _labels(spec)}
    for ref, part in parts.items():
        if isinstance(ref, MeasureResultRef):
            labels[part] = {normalized(ref.label)}
        elif part != "quantity":
            labels[part] = _labels(rows[ref])
    competing = set()
    for ref, row in rows.items():
        if ref not in parts and ref.kind in ("property", "function", "query"):
            competing.update(_labels(row))
            competing.update(normalized(o["label"]) for o in row.get("outputs", {}).values() if o.get("label"))
    for other in words.measures.items:
        if other is item:
            continue
        declaration = other.definition["measure"]
        competing.update(_labels(declaration))
        for name in (declaration.get("baseline", {}).get("differenceName"), declaration.get("balance", {}).get("name")):
            if name:
                competing.add(normalized(name))

    if source := status_pair(goals, item, basis.version):
        # 只用两端证明口径，不能以书写次序决定减法。差额取证和交付均保留基准与计入量。
        status = _status(source, item, words, rows, labels, competing, paired=True, version=basis.version)
        return BatchTerms(item, ("difference",), (), True, status)

    targets, claims = [], []
    confirm = False
    question = words.intake.question
    deductions = spec.get("balance", {}).get("deductions", ())

    status = None

    def verify_name(word: Mention, part: str, goal: ProposedGoal | None = None) -> bool:
        """全额判断可由独立所求或所求引用的陈述提出，二者都必须点到已登记的扣减列。"""
        nonlocal status
        raw = word.text
        if part in deductions:
            raw = re.sub(rf"^{_ALL}", "", word.text)
            covers = raw != word.text or bool(re.search(rf"{_ALL}$", question[:word.start]))
            if covers or goal is None:
                claims.append(BatchClaim(part, None, None, word, covers))
            # 只有问某项是否覆盖全部差额时，才可用单字动作加完成助词提出具名确认。
            # 目录中另有同字起首的动作时，不能靠小表或已经选中的扣减列消除竞争。
            if covers and re.fullmatch(r"[\u4e00-\u9fff]了", raw) and not _QUALIFIER.search(raw):
                stem = raw[0]
                hits = [r for r, row in rows.items() if any(n.startswith(stem) for n in _labels(row))]
                if _one(hits).ref != part or any(n.startswith(stem) for n in competing):
                    raise QuantityGap("clarify")
                if any(key != part and any(n.startswith(stem) for n in names) for key, names in labels.items()):
                    raise QuantityGap("clarify")
                return True
        check = _verify_name(raw, part, labels, competing)
        if check is not None:
            return check
        if goal is None or goal.operation != "measure":
            raise QuantityGap("unsupported")
        if part == "quantity" and len(goals) == 1:
            _quantity_action(goal, item, words, rows, labels)
        elif part == "difference" and all(
            other is goal or other.intent == "pair" and other.depends_on == goal.target for other in goals
        ):
            # 差额的业务说法仍须确认。同一声明中另选的数量各自核名和报数，不能替差额作证。
            status = _status(goal, item, words, rows, labels, competing, version=basis.version)
        else:
            raise QuantityGap("unsupported")
        return True

    for goal in goals:
        part = parts.get(goal.target)
        if not part or goal.operation == "read" and part == "quantity":
            # 一列明细原值不等于该口径的合计。
            raise QuantityGap("unsupported")
        directions = [p.mention for p in goal.support if difference_condition(goal, p)]
        if part == "difference" and len(goals) == 1 and not directions and not goal.claims:
            numeric = _difference_value(goal, item, words, labels, competing)
            if numeric:
                return numeric
        if directions:
            # 单量可把差额原词和问量词分列。两处都只允许同一方向，不能按条件删掉零值或超额记录。
            if len(goals) != 1 or goal.claims:
                raise QuantityGap("invalid_proposal")
            status = _one(directions)
            focus = goal.focus.mention
            end = focus.start + len(focus.text)
            if not _JOIN.fullmatch(focus.text) and _verify_name(focus.text, part, labels, competing) is None:
                # 同一问句末尾的判据已被拆出。只在原位接回连续引文，按整句复核主体与方向。
                if end > status.start or question[end:status.start].strip():
                    raise QuantityGap("unsupported")
                whole = Mention(focus.start, question[focus.start:status.start + len(status.text)])
                _status(goal, item, words, rows, labels, competing, word=whole, version=basis.version)
            else:
                if goal.focus.candidates != {goal.target}:
                    raise QuantityGap("invalid_proposal")
                _unique_difference(item, words)
                verify_name(status, part)
            confirm = True
        else:
            confirm |= verify_name(goal.focus.mention, part, goal)
        targets.append(part)

    # 同一处原词可在别的目标中另作限定。报数归属只从逐项目标的陈述引用取得。
    for phrase in dict.fromkeys(p for goal in goals for p in goal.claims):
        cited = {parts[g.target] for g in goals if phrase in g.claims}
        word = phrase.mention
        if not phrase.candidates <= parts.keys():
            raise QuantityGap("invalid_proposal")
        part = _one(list({parts[r] for r in phrase.candidates} or cited))
        amount = _stated_quantity(word.text)
        if amount and not _QUALIFIER.search(amount[2]):
            if Decimal(amount[1]) < 0 or (
                part != "difference" and re.search(r"(?:少|差|缺)的\s*$", question[:word.start])
            ):
                raise QuantityGap("unsupported")
            claims.append(BatchClaim(part, Decimal(amount[1]), amount[2], word))
        elif part in deductions:
            confirm |= verify_name(word, part)
        else:
            raise QuantityGap("unsupported")
    if any(c.covers_difference for c in claims) and "difference" not in targets and not any(
        c.part == "difference" for c in claims
    ):
        raise QuantityGap("unsupported")
    return BatchTerms(item, tuple(dict.fromkeys(targets)), tuple(claims), confirm, status)
