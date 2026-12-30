"""按同一签发口径核准一批主体的定位范围。首问和补答都重建当前访问的读法，不在确认前查行。"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, time
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ontology_agent.adapters.models.protocol import DISCOVERY_VERSIONS, NARROW_VERSIONS, V38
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

from .batch_terms import BatchClaim, BatchTerms, _ALL, _JOIN, batch_terms, shared_claim
from .bounded_discovery import observation_context
from .event_delivery import DeliveryAccess
from .fact_paths import direct_step, directed_steps, hinted_steps
from .filtered_goal import _label, _named
from .first_lookup import FirstLookup
from .goal_intake import _IDENTIFIER, _consistent, _primary, _uncovered
from .ground_claims import claim_reading, claim_terms, pending_claim, type_overlap, upper_name
from .local_goals import PathStep, ProposedPath
from .measure_binding import BatchBinding, bind_batch_measure, step
from .measure_goals import MeasureWords
from .measure_names import _text_column, _upstream
from .measure_plan import TextLimit, _EXTRA_ACTION, _NOW, _THIS, _one, _text_sides
from .name_proposal import NameBasis
from .object_plan import _RESTRICTION, _literal, moment
from .path_plan import PathAccess, PathPolicy, _end, _permissions
from .proposed_scope import ProposedPhrase, _labels
from .published_event import EventIntent
from .quantity_presentation import number
from .range_lookup import RangeSpec
from .scoped_identifier import identifier_range
from .shared_scope import clock_scope, property_subject, upper_path
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class BatchCode:
    """在完整业务日和分区核唯一短号。关联页只证明指向，不能独自证明这个短号唯一。"""

    column: DefinitionDetail
    separator: str
    where: tuple[Condition, ...]


@dataclass(frozen=True, repr=False)
class BatchLimit:
    """每一项上游约束都要求独立的单值关系。匹配一条边不能省略对另一条边的核实。"""

    link: LinkStep
    select: tuple[DefinitionDetail, ...]
    word: Mention
    text: TextLimit | None
    identifier: BatchCode | None


@dataclass(frozen=True, repr=False)
class BatchPlan:
    """执行端只从 where、local 和 upstream 取条件。claims 是用户待核陈述，不是筛选依据。"""

    item: MeasureItem
    binding: BatchBinding
    permissions: tuple[tuple[DefinitionRef, PathAccess], ...]
    display: tuple[DefinitionRef, ...]
    label: str
    question: str | None
    where: tuple[Condition, ...]
    lookup_select: tuple[DefinitionDetail, ...]
    local: tuple[TextLimit, ...]
    upstream: tuple[BatchLimit, ...]
    targets: tuple[str, ...]
    claims: tuple[BatchClaim, ...]
    scope: str
    proposal: NameBasis | None = None
    requested_unit: str | None = None


class _Limit(NamedTuple):
    """定位需要的列与原词。待合并取回详情后再构造真实查询条件。"""

    column: DefinitionRef
    word: Mention
    contains: bool
    code: RangeSpec | None


class _Period(NamedTuple):
    """同日业务列的实际过滤条件和已经落实的原文范围。confirm 仅表示端点或列需确认。"""

    field: DefinitionRef
    op: str
    at: str
    start: str
    span: Mention
    confirm: bool


class _Catalog:
    """用同一份可用目录比较名称、选择定位列并查回本次签发的原引用。"""

    def __init__(self, session: FirstLookup, words: MeasureWords):
        self.all = words.rows
        self.refs = {DefinitionRef(*r): r for r, d in words.rows.items() if usable(d.get("status"), session.allow_trial)}
        self.rows = {r: words.rows[source] for r, source in self.refs.items()}
        self.types = {r.ref: r for r in self.refs if r.kind == "objectType"}
        self.columns = {r: d for r, d in self.rows.items() if r.kind == "property"}
        self.names = {s for d in self.columns.values() for s in (d.get("name"), *d.get("aliases", ())) if s}


def _period(
    question: str, phrase: ProposedPhrase, previous: int, following: int, catalog: _Catalog,
    subject: str, day: str, zone: ZoneInfo, today: bool,
) -> _Period:
    """按原词恢复同日业务时间。含糊的“前”只提议包含端点，明确早于和明确不晚于不混用。"""
    word = phrase.mention
    clock = _one(list(_CLOCK.finditer(word.text)))
    start = word.start + clock.start()
    end = word.start + clock.end()
    prefix = question[previous:start]
    operator = re.search(r"(不晚于|不迟于|截至|截止到?|早于|小于|等于|[为是=＝])\s*$", prefix)
    left = previous + operator.start() if operator else start
    suffix = re.match(r"\s*(及以前|之前|前)?\s*(?:[（(](不?含)[)）])?", question[end:following])
    right = end + suffix.end()
    if operator and suffix[1] or right < word.start + len(word.text):
        raise QuantityGap("invalid_clock")
    if operator:
        exact = ("等于", "为", "是", "=", "＝")
        op = "eq" if operator[1] in exact else "lt" if operator[1] in ("早于", "小于") else "lte"
    else:
        op = "lte" if suffix[1] else "eq"
    if suffix[2]:
        if not suffix[1] or suffix[1] == "及以前" and suffix[2] == "不含":
            raise QuantityGap("invalid_clock")
        op = "lt" if suffix[2] == "不含" else "lte"
    # 比较运算符已经另核。沿用紧邻列名匹配，实际覆盖区间仍取原文。
    label = _label(question[previous:left] + "=", previous, catalog.names)
    field = _one([
        r for r, row in catalog.columns.items() if row["objectType"] == subject and row["baseType"] == "timestamp"
        and (_named(row, label) if label else row.get("role") == "deadline")
    ])
    if catalog.rows[field].get("filterable") is not True or phrase.candidates and phrase.candidates != {field}:
        raise QuantityGap("invalid_clock")
    # 只有原位核过的截止词可与钟点分开。其余情况对照完整原问，防止把半点或分钟截成整点。
    parsed = _clock(question, ClockProposal(start, clock[0], field.ref), span=(left, right))
    midnight = local_instant(date.fromisoformat(day), time(), zone)
    at = local_instant(date.fromisoformat(day), parsed, zone) if parsed else None
    if not at or not midnight:
        raise QuantityGap("invalid_clock")
    low = label.start if label else left
    if today and (bound := re.search(r"(?:今天|今日|当日|当天)\s*$", question[previous:low])):
        low = previous + bound.start()
    if low > word.start:
        raise QuantityGap("invalid_clock")
    weak = not label or suffix[1] in ("前", "之前") and not suffix[2]
    return _Period(field, op, at.isoformat(), midnight.isoformat(), Mention(low, question[low:right]), weak)


def _paths(
    session: FirstLookup, basis: NameBasis, terms: BatchTerms, catalog: _Catalog,
    limits: dict[str, _Limit], paired: bool,
) -> tuple[dict[str, PathStep], set[str]]:
    """同一主体可从上游描述至另一上游或明细。逐步核实原方向，只为已核实的限定补缺边。"""
    spec = terms.item.definition["measure"]
    subject = spec["subject"]
    start = catalog.types[subject]
    detail = catalog.types[terms.item.definition["objectType"]]
    edges = directed_steps(catalog.rows)
    if not paired and any(len(path.steps) != 1 for path in basis.paths):
        raise QuantityGap("invalid_link")

    def check_link(hop: PathStep) -> None:
        """同一对端点存在其他已开放关系时，不能只信局部表中的一个名称。"""
        links = session._link_rows(catalog.refs[start], catalog.refs[hop.end])
        if isinstance(links, str):
            raise QuantityGap(links)
        if _one([r for r, _ in links.items]) != catalog.refs[hop.relation]:
            raise QuantityGap("invalid_link")

    # 口径已指定明细归属。间接可达不改变该声明，显式提示也必须同向、同端。
    declared = next((
        h for h in edges if h.relation.ref == spec["subjectLink"]
        and (h.start, h.direction, h.end) == (start, "forward", detail)
    ), None)
    hints = {}
    for hop in hinted_steps(basis.paths, edges):
        if hop.relation.ref == spec["subjectLink"]:
            if hop != declared:
                raise QuantityGap("invalid_link")
            continue
        upper = upper_path(ProposedPath(hop.start, (hop,)), subject, catalog.rows)
        if not upper or upper.end.ref not in limits:
            raise QuantityGap("invalid_link")
        hop, = upper.steps
        if hints.setdefault(hop.end.ref, hop) != hop:
            raise QuantityGap("invalid_link")
    values = {*terms.targets, *(c.part for c in terms.claims)}
    if paired and values.intersection(spec.get("balance", {}).get("deductions", ())):
        if not declared:
            raise QuantityGap("invalid_link")
        check_link(declared)
    result = {}
    confirm = set()
    for target in limits:
        if target == subject:
            continue
        hop = hints.get(target)
        if not hop:
            if not paired:
                raise QuantityGap("invalid_link")
            hop, indirect = direct_step(start, catalog.types[target], edges, owner_rows=catalog.rows)
            if indirect:
                # 编号和名称可能各自限定不同的上游。仅当原问没有点名中间对象或间接角色，
                # 才可把直连作为待确认的读法。提议明示的每一跳已在上面逐一核准。
                question = normalized(session.view.question)
                middle = {r for h in indirect for r in (h.start, h.end)} - {start, hop.end}
                names = {n for r in middle for n in _labels(catalog.rows[r])}
                for h in indirect:
                    row = catalog.rows[h.relation]
                    names.update(_labels(row))
                    names.add(normalized(_end(row, h.direction)))
                if any(name in question for name in names):
                    raise QuantityGap("clarify")
                confirm.add(target)
        if not hop.single_valued:
            raise QuantityGap("invalid_link")
        check_link(hop)
        result[target] = hop
    return result, confirm


def _locate(
    session: FirstLookup, catalog: _Catalog, phrase: ProposedPhrase, label: Mention | None, intent: EventIntent,
    subject: str, eligible: set[str], side: str | None, occupied: set[DefinitionRef],
) -> tuple[str, _Limit]:
    """按列名或唯一可用的文字角色核对归属。模型选定的边不能排除同样可用的另一条边。"""
    word, hints = phrase.mention, phrase.candidates
    rows, types = catalog.rows, catalog.types
    if any(r not in rows or r.kind not in ("objectType", "property") for r in hints):
        raise QuantityGap("invalid_proposal")
    owners = {rows[r]["objectType"] if r.kind == "property" else r.ref for r in hints}
    hint = _one(list(owners)) if owners else side
    if hint and hint not in eligible:
        raise QuantityGap("invalid_link")
    codes = [name for name in eligible if name != subject and "scopedIdentifier" in rows[types[name]]]
    if codes and _IDENTIFIER.fullmatch(word.text) and not label and (hint is None or hint in codes):
        target = _one(codes)
        if hint and hint != target:
            raise QuantityGap("invalid_proposal")
        spec = identifier_range(session, catalog.all, catalog.refs[types[target]], word, intent.terms())
        if isinstance(spec, str):
            raise QuantityGap(spec)
        field = DefinitionRef(*spec.identifier)
        if not hints <= {types[target], field}:
            raise QuantityGap("invalid_proposal")
        return target, _Limit(field, word, False, spec)
    choices = [
        r for r, row in catalog.columns.items() if (owner := row["objectType"]) in eligible
        and r not in occupied and _text_column(row, upstream=owner != subject)
        and (_named(row, label) if label else not hint or (owner == subject) == (hint == subject))
    ]
    field = _one(choices)
    target = rows[field]["objectType"]
    if side and side != target:
        raise QuantityGap("invalid_link")
    if not hints <= {types[target], field} or not _literal(word.text, linked=not label, name=target != subject):
        raise QuantityGap("unsupported")
    return target, _Limit(field, word, label is None, None)


def _limits(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, terms: BatchTerms, intent: EventIntent,
    catalog: _Catalog, paired: bool, day: str, zone: ZoneInfo,
    coverage: list[Mention] | None,
) -> tuple[dict[str, _Limit], _Period | None]:
    """在同一原话核对所有所求的支持条件，拒绝把两组不同限制合并为一个交集。"""
    question = session.view.question
    subject = terms.item.definition["measure"]["subject"]
    rows, types = catalog.rows, catalog.types
    eligible = {subject, *(_upstream(d, subject) for r, d in rows.items() if r.kind == "linkType")} - {None}
    covered, locators, previous = [], [], 0
    grouped = basis.version == V38 and all(g.operation == "measure" for g in basis.goals)
    if basis.version in NARROW_VERSIONS:
        # 改选时可只引所求，不重述任务的观察时点。业务时刻的列、运算符和端点仍交给 _period。
        labels = {n for row in catalog.columns.values() for n in _labels(row)}
        for match in re.finditer(_NOW, question):
            word = Mention(match.start(), match[0])
            if observation_context(question, word, labels, basis.version):
                covered.append(word)
    named = set()
    period = None
    claims = {phrase for goal in basis.goals for phrase in goal.claims}
    today = day == words.intake.observed_at.astimezone(zone).date().isoformat()
    # 单项核量的未标列限定沿用两端角色判定。它只区分本端与上游，每端仍须在完整目录中唯一落列。
    sides: dict[ProposedPhrase, str | None] = {}
    single = len(basis.paths) == len(basis.goals) == 1 and terms.targets == ("quantity",) and not terms.claims
    if single and (upper := upper_path(basis.paths[0], subject, rows)):
        sides.update(_text_sides(basis.goals[0], rows, subject, upper.end.ref))
    by_scope = set()
    if single or paired or grouped:
        # 名称短值可以只提示上游类型。每条明示关系都独立核对，仍由 _locate 排除全目录内的同类列。
        for phrase in basis.phrases:
            if phrase.role != "subject":
                continue
            raw = normalized(phrase.mention.text)
            unmarked = (paired or grouped) and not phrase.candidates
            if unmarked and (
                len(raw) < 2 or _IDENTIFIER.fullmatch(raw) or re.fullmatch(_THIS, raw)
                or re.search(_NOW, raw) or _EXTRA_ACTION.search(raw)
                or any(raw in _labels(row) for row in rows.values())
            ):
                continue
            if unmarked and not paired:
                # 未点名列的主体也可能是定位值。保留类型及简称的原读法，其余值先不指定哪一端，
                # 等同组具名条件落列后由 _locate 核实原词和唯一归属。
                if not raw.isnumeric() and not type_overlap(raw, rows):
                    sides.setdefault(phrase, None)
                continue
            names = [owner for owner in eligible - {subject}
                     if upper_name(phrase, {types[owner]}, rows, by_scope=unmarked)]
            if names:
                sides[phrase] = _one(names)
                if unmarked:
                    by_scope.add(sides[phrase])
    day_term = None
    for index, phrase in enumerate(basis.phrases):
        word = phrase.mention
        end = word.start + len(word.text)
        prefix = question[previous:word.start]
        property_value = property_subject(phrase)
        if phrase.role == "focus" or phrase in claims or word == terms.status:
            # 陈述的提示词只在对应原文紧前方有效，不能借一句猜测吞掉其它限定。
            written = next((c for c in terms.claims if c.word == word), None)
            cue = None
            if written:
                lead = _ALL if written.covers_difference else r"(?:据说有?|听说有?|少的|差的|缺的|了)\s*"
                cue = re.search(rf"{lead}$", prefix)
            low = previous + cue.start() if cue else word.start
            covered.append(Mention(low, question[low:end]))
        elif phrase.role == "subject" and phrase not in sides and not property_value:
            matches = [r for r in types.values() if _named(rows[r], word)]
            if not matches and terms.status and len(text := normalized(word.text)) >= 2:
                # 缩称必须在整份可见目录中只指向一个主体。模型的小表和可达关系不能排除竞争。
                matches = [r for r in types.values() if any(text in name for name in _labels(rows[r]))]
            chosen = _one(matches)
            if chosen.ref not in eligible or phrase.candidates and phrase.candidates != {chosen}:
                raise QuantityGap("invalid_proposal")
            named.add(chosen.ref)
            covered.append(word)
        elif phrase.role == "time" and re.fullmatch(_NOW, word.text) and not phrase.candidates:
            if basis.version in NARROW_VERSIONS and not observation_context(question, word, labels, basis.version):
                raise QuantityGap("invalid_clock")
            covered.append(word)
        else:
            if not all(phrase in goal.support for goal in basis.goals):
                raise QuantityGap("unsupported")
            if phrase.role == "time" and word.text in ("今天", "今日", "当日", "当天"):
                if not today or day_term:
                    raise QuantityGap("invalid_day")
                day_term = phrase
                covered.append(word)
            elif phrase.role == "time" and not period:
                after = basis.phrases[index + 1:]
                following = after[0].mention.start if after else len(question)
                clock = clock_scope(phrase, subject) if basis.version == V38 else phrase
                period = _period(question, clock, previous, following, catalog, subject, day, zone, today)
                covered.append(period.span)
                end = period.span.start + len(period.span.text)
            elif phrase.role in ("reference", "condition") or phrase in sides or property_value:
                label = _label(prefix, previous, catalog.names)
                if property_value and not label and any(_named(rows[r], word) for r in types.values()):
                    raise QuantityGap("clarify")
                side = sides.get(phrase)
                unknown = grouped and not (phrase.candidates or side or label)
                locators.append((unknown, phrase, label, side))
                covered.append(Mention(label.start, question[label.start:end]) if label else word)
            else:
                raise QuantityGap("unsupported")
        previous = end
    # 先核对具名或有归属依据的值，再看未标明来源的值。只扣去已落实的列，不能按角色
    # 排除该端的其他可用列。两个未标值若可互换，第一项就有多个候选，仍须澄清。
    texts = {}
    for unknown, phrase, label, side in sorted(locators, key=lambda entry: entry[0]):
        occupied = {limit.column for limit in texts.values()} if unknown else set()
        target, limit = _locate(session, catalog, phrase, label, intent, subject, eligible, side, occupied=occupied)
        if target in texts:
            raise QuantityGap("unsupported")
        texts[target] = limit
    # 点名上游本身不能授予额外读取资格，每一端还要有实际定位条件。
    if named - {subject} - texts.keys():
        raise QuantityGap("invalid_link")
    if by_scope:
        # 没有列提示时，两种原词必须分别落在已选的不同上游。短号须实际核准，名称仍须唯一可查。
        # 每一跳的方向、角色和竞争在 _paths 统一复核，不能从旁路或本端文字推断归属。
        selected = {r.ref for path in basis.paths for h in path.steps for r in (h.start, h.end)}
        codes = {owner for owner, limit in texts.items() if limit.code}
        if not codes or not (codes | by_scope) <= selected:
            raise QuantityGap("clarify")
    if not texts and not period:
        raise QuantityGap("unsupported")
    if day_term:
        dates = {DefinitionRef(*t.code.day.field) for t in texts.values() if t.code}
        if period:
            dates.add(period.field)
        if not dates or not day_term.candidates <= dates:
            raise QuantityGap("invalid_day")
    if coverage is not None:
        # 组合入口会合并两边已经逐字核实的区间，再对整句检查未解释的限定。
        coverage.extend(covered)
    elif _uncovered(question, 0, len(question), covered, _JOIN):
        raise QuantityGap("unsupported")
    return texts, period


def _scope(
    where: tuple[Condition, ...], local: tuple[TextLimit, ...], upstream: tuple[BatchLimit, ...],
    day: str, zone: ZoneInfo, confirm: set[str],
) -> str:
    """只列影响读法的业务限定。默认分区仍用于取证和核权，原值留在展开的依据里。"""
    clauses = []
    for limit in upstream:
        if limit.link.target.name in confirm:
            role = _end(limit.link.link.definition, limit.link.direction)
            clauses.append(f"按“{role}”直接关联{limit.link.target.detail.definition['name']}")
        if code := limit.identifier:
            name = limit.link.target.detail.definition["name"]
            column = code.column.definition["name"]
            # 类型末尾与字段开头共用一个词时只读一次，保留字段本身的完整含义。
            overlap = next((n for n in range(min(len(name), len(column)), 1, -1)
                            if name.endswith(column[:n])), 0)
            title = name + column[overlap:] if overlap else f"{name}的{column}"
            clauses.append(f"{day} {title}末段为“{limit.word.text}”")
    for text in (*local, *(u.text for u in upstream if u.text)):
        clauses.append(f"{text.column.definition['name']}{'含' if text.contains else '为'}“{text.value}”")
    if len(where) > 1:
        stop = where[-1]
        when = moment(stop.value, zone)
        title = stop.property.definition["name"]
        if stop.op == "eq":
            clauses.append(f"{title}为 {when}")
        else:
            clauses.append(f"{title}从当日零点至 {when}（{'含' if stop.op == 'lte' else '不含'}结束时刻）")
    return "，".join(clauses)


def gap_method(binding: BatchBinding, label: str) -> str:
    """解释哪些记录需要追查。口语状态和追加差额核对使用同一判据。"""
    baseline = binding.rule.baseline.definition["name"]
    return f"逐笔用{baseline}减去已计入的“{label}”，差额大于 0 表示仍有缺口。"


def _question(terms: BatchTerms, binding: BatchBinding, scope: str) -> str:
    """首行只问一次核对方式。范围和待核报数分开陈述，后面可直接追加追查条件。"""
    rule = binding.rule
    spec = terms.item.definition["measure"]
    labels = {"quantity": spec["name"], "baseline": rule.baseline.definition["name"],
              "difference": spec["baseline"]["differenceName"], "balance": spec.get("balance", {}).get("name")}
    subject = rule.subject.detail.definition["name"]
    selection = f"只查{scope}的{subject}。" if scope else f"核对{subject}。"
    if terms.requested_unit:
        return (
            f"用{labels['baseline']}减去{spec['name']}，逐笔核对“{labels['difference']}”吗？\n"
            f"{selection}核对每笔的单位是否为“{terms.requested_unit}”。"
        )
    if terms.targets == ("quantity",) and not terms.claims:
        amount, unit = rule.amount.definition["name"], rule.unit.definition["name"]
        return (
            f"按“{spec['name']}”逐笔汇总符合条件的{amount}吗？\n"
            f"{selection}单位取“{unit}”。"
        )
    if rule.balance:
        labels.update((c.ref.ref, c.definition["name"]) for c in rule.balance.deductions)
    # 同一项既是所求又带用户报数时，合为一个待核问题。原始提议和执行条件保持不变。
    checks = {part: [] for part in terms.targets}
    for claim in terms.claims:
        questions = checks.setdefault(claim.part, [])
        if claim.value is not None:
            questions.append(f"是否为 {number(claim.value)} {claim.unit}")
        if claim.covers_difference:
            questions.append("能否覆盖全部差额")
    if terms.status and not checks.get("difference"):
        checks.pop("difference", None)
    targets = "，".join(labels[key] + ("、".join(dict.fromkeys(parts)) or "是多少")
                       for key, parts in checks.items())
    if terms.status:
        also = f"同时核对{targets}。" if targets else ""
        return (
            f"“{terms.status.text}”按“{labels['difference']}”判断吗？\n"
            f"{selection}{gap_method(binding, spec['name'])}{also}"
        )
    method = (f"用{labels['baseline']}减去{spec['name']}，逐笔核对差额吗？" if "difference" in checks
              else f"按“{spec['name']}”逐笔核对吗？")
    return f"{method}\n{selection}核实{targets}。"


def _paired_claim(question: str, terms: BatchTerms, difference: Mention) -> bool:
    """声明必须是相邻的一组差额和量值。不能隔句借用数字，也不能把例外或时间当成单位。"""
    stated = next((c for c in terms.claims if c.value is not None), None)
    if (not stated or stated.part != "difference" or _RESTRICTION.search(stated.unit)
            or re.search(r"[%％/]|百分点|百分之|^(?:倍|成)(?:数|半|[零一二三四五六七八九\d]*)$", stated.unit)
            or not any(c.covers_difference for c in terms.claims)):
        return False
    first, second = sorted((difference, stated.word), key=lambda word: word.start)
    gap = question[first.start + len(first.text):second.start].strip()
    return gap in (("", "了", "是", "为", "有") if first == difference else ("", "的"))


async def prepare_batch(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent, scope: ScopeGrant | None,
    access: DeliveryAccess, policy: PathPolicy,
    *, coverage: list[Mention] | None = None,
    verify_with: Callable[[tuple[CatalogRef, ...]], Awaitable[str | None]] | None = None,
    follow_up: bool = False,
) -> BatchPlan | str:
    """同批取得签发依赖和定位列。等待前后逐类型核权，返回当前读法或具体停因。"""
    if stop := words.check():
        return stop
    if basis.version not in DISCOVERY_VERSIONS or not basis.goals:
        return "unsupported"
    if not {"objectType", "property", "linkType", "query"} <= set(words.kinds):
        return "not_authorized"
    zone = session.directory_zone(session.view.zone)
    if (
        not zone or type(intent) is not EventIntent or intent.error()
        or event_instant(intent.as_of) != words.intake.observed_at or not (day := intent.business_date(zone.key))
        or (session.view.task_id, session.view.authorization) != (access.owner.run_id, access.authorization)
        or (session.access._application, session.access._ontology) != (access.owner.application, access.owner.ontology)
        or scope is not None and (
            type(scope) is not ScopeGrant or not scope.same_terms(intent) or scope.context.get("asOf") != intent.as_of
        )
    ):
        return "missing_scope"
    try:
        catalog = _Catalog(session, words)
        refs, rows, types = catalog.refs, catalog.rows, catalog.types
        properties = {r.ref: r for r in catalog.columns}
        paired = any(g.intent == "pair" for g in basis.goals)
        claim = basis.goals[0] if pending_claim(basis.goals) else shared_claim(words, basis)
        proposal = basis if claim else None
        if proposal:
            if paired:
                match = claim_terms(claim, words.measures.items)
                reading = match[0] if match else None
            else:
                reading = claim_reading(claim, rows, words.measures.items)
            if reading is None:
                return "invalid_proposal"
            phrases = (*reading.support, reading.focus, *reading.claims)
            basis = replace(basis, goals=(reading,), phrases=tuple(sorted(phrases, key=lambda p: p.mention.start)))
        terms = batch_terms(words, basis, rows)
        # 组合和陈述核验使用中间读法，不能绕过原话与差额方向的专门确认。
        if terms.status and (proposal or coverage is not None and not follow_up):
            return "unsupported"
        if proposal and not _paired_claim(session.view.question, terms, reading.focus.mention):
            return "unsupported"
        item, spec = terms.item, terms.item.definition["measure"]
        limits, period = _limits(session, words, basis, terms, intent, catalog, paired, day, zone, coverage)
        paths, confirm = _paths(session, basis, terms, catalog, limits, paired)
        subject = spec["subject"]
        counted = [subject, item.definition["objectType"]]
        if parent := spec.get("parent"):
            counted.append(parent["objectType"])
        owners = tuple(dict.fromkeys(types[name] for name in (*counted, *paths)))
        if scope and not scope.ordinary(*(r.ref for r in owners)):
            return "snapshot_required"
        permissions = _permissions(policy, access, owners, rows)
        rights = dict(permissions)
        if any(rights[types[obj]].global_rows for obj in counted):
            return "not_authorized"
        selected = [properties[spec["baseline"][key]] for key in ("quantity", "unit")]
        selected.extend(rights[types[subject]].display)
        if subject in limits:
            selected.append(limits[subject].column)
        if period:
            selected.append(period.field)
        # 分区、筛选和显示各自核准。主键仅用来校验归属，不能由已取得主键推导展示权。
        display = dict.fromkeys((
            DefinitionRef(*item.ref), *owners, *selected, properties[spec["quantity"]], properties[spec["unit"]],
            *(DefinitionRef(*r) for r in sorted(item.requires) if r.kind == "linkType"),
            *(properties[name] for name in spec.get("balance", {}).get("deductions", ())),
            *(hop.relation for hop in paths.values()), *(lim.column for lim in limits.values()),
            *(p.plant for _, p in permissions if p.plant),
        ))
        for obj, lim in limits.items():
            if code := lim.code:
                if rights[types[obj]].plant != DefinitionRef(*code.conditions[0].field):
                    return "not_authorized"
                display[DefinitionRef(*code.day.field)] = None
        keys = {r: _primary(rows[r], properties) for r in owners}
        if not all(keys.values()):
            return "missing_key"
        required = {*item.requires, *(refs[r] for r in (*display, *keys.values()) if r.kind != "query")}
        # 与其他目标共用上游时同批取详情，避免重复签发让先取得的原件失效。
        verify = verify_with or session.verify
        if stop := words.check() or await verify(tuple(r for r in words.rows if r in required)):
            return stop
        if _permissions(policy, access, owners, rows) != permissions:
            return "not_authorized"
        if stop := words.check() or _consistent(session, words.rows, session.details):
            return stop
        if words.measure(DefinitionRef(*item.ref)) is not item:
            return "stale"
        binding = bind_batch_measure(session, item)
        docs = {r: session.details[ref] for r, ref in refs.items() if ref in session.details}
        owner = binding.rule.subject
        where = (Condition(docs[permissions[0][1].plant], "eq", intent.plant),)
        if period:
            clock = docs[period.field]
            if period.op != "eq":
                where += (Condition(clock, "gte", period.start),)
            where += (Condition(clock, period.op, period.at),)
        _filters(session.access, owner, where)
        lookup = tuple(docs[r] for r in dict.fromkeys(selected))
        _projection(session.access, owner, lookup)
        local = tuple(TextLimit(docs[t.column], t.word.text, t.contains) for obj, t in limits.items() if obj == subject)
        upstream = []
        for obj, hop in paths.items():
            target = ObjectType(docs[hop.end], docs[keys[hop.end]])
            link = step(session, owner, target, docs[hop.relation], hop.direction)
            limit = limits[obj]
            column = docs[limit.column]
            _projection(session.access, target, (column,))
            text = code = None
            if declaration := limit.code:
                filters = tuple(Condition(session.details[t.field], "eq", t.value) for t in declaration.terms)
                _filters(session.access, target, filters)
                code = BatchCode(column, declaration.separator, filters)
            else:
                text = TextLimit(column, limit.word.text, limit.contains)
            upstream.append(BatchLimit(link, (column,), limit.word, text, code))
        description = _scope(where, local, tuple(upstream), day, zone, confirm)
        prompt = None
        if confirm or proposal or terms.confirm or period and period.confirm or any(t.contains or t.code for t in limits.values()):
            prompt = _question(terms, binding, description)
        return BatchPlan(item, binding, permissions, tuple(display), spec["name"], prompt, where, lookup,
                         local, tuple(upstream), terms.targets, terms.claims, description, proposal, terms.requested_unit)
    except QuantityGap as gap:
        return str(gap)
    except ReadFailure as error:
        return error.stop
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration):
        return "incomplete"
