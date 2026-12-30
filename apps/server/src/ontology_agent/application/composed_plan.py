"""把两个已提议的所求按共同对象核准。各自保留条件和时点，确认前只核定义，不按名称连接实际记录。"""

import re
from dataclasses import dataclass, replace
from zoneinfo import ZoneInfo

from ontology_agent.adapters.models.protocol import COMPLETE_VERSIONS, V38
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import usable
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .batch_plan import BatchPlan, prepare_batch
from .batch_terms import short_difference
from .discovery_binding import comparison_pair, missing_comparison, scoped_goals
from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .gap_plan import GapPlan, prepare_gaps
from .goal_intake import _primary, _uncovered
from .measure_choice import excludes_missing
from .measure_goals import MeasureWords
from .name_proposal import NameBasis
from .object_plan import ObjectPlan, ValuePolicy, moment, prepare_values
from .object_values import global_target
from .path_plan import PathPolicy, _permissions
from .proposed_scope import ProposedPhrase
from .published_event import EventIntent
from .shared_scope import (
    ENOUGH, GroupCount, difference_condition, group_condition, group_phrases, joint_limits, shared_goals,
)
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class ComposedPlan:
    """保留原核算与原值读法。join 只指出要核对哪条单值关系，运行时仍须按实际键核实。"""

    batch: BatchPlan
    resource: ObjectPlan
    join: int
    question: str
    expected: GroupCount | None
    follow: GapPlan | None = None


_CONNECT = re.compile(r"(?:\s|请问|请|查(?:询|下)?|看看?|一下|各|分别|有|是否|是|的|呢|吗|多少|和|与|及|且|再|并|[，,、？?。！!])*+")


def _part(basis: NameBasis, goals: tuple) -> NameBasis:
    """只切分本轮提议中的引用。原句、原词位置、版本和确认指纹都不变。"""
    used = {p for g in goals for p in (*g.support, *g.claims, g.focus)}
    return replace(basis, goals=goals, phrases=tuple(sorted(used, key=lambda p: p.mention.start)))


def _covered(question: str, spans: list[Mention]) -> bool:
    """两边分别核实后保留完整原词。内含的同一所指只算一次，不能靠部分交叠拼出新限定。"""
    words = []
    for word in sorted(set(spans), key=lambda m: (m.start, -len(m.text))):
        if words and word.start < (end := words[-1].start + len(words[-1].text)):
            if word.start + len(word.text) > end or question[word.start:word.start + len(word.text)] != word.text:
                return False
            continue
        words.append(word)
    gaps = _uncovered(question, 0, len(question), words, _CONNECT)
    if not gaps:
        return True
    # 比较之后还可接一个独立跟进。连接成分以外的限制仍须有明确的绑定。
    tail = gaps[0].text
    ask = ENOUGH.search(tail)
    return bool(len(gaps) == 1 and ask and _CONNECT.fullmatch(tail[:ask.start()])
                and _CONNECT.fullmatch(tail[ask.end():]))


def _difference_word(question: str, goals, measures) -> ProposedPhrase | None:
    """已有陈述时核原件。没有另摘差额时只取唯一的连续余文，交原口径核名和核方向。"""
    claims = {p for g in goals for p in g.claims}
    # 同一处未给列号的原词会保留在两端。只归并明确的差额方向，其余限定仍各自落列。
    claims.update(p for g in goals for p in g.support if difference_condition(g, p, measures) or (
        p.role == "condition" and not p.candidates and short_difference(p.mention.text)
    ))
    if claims:
        return next(iter(claims)) if len(claims) == 1 else None
    words = {p.mention for g in goals for p in (*g.support, g.focus)}
    gaps = _uncovered(question, 0, len(question), list(words), _CONNECT)
    if len(gaps) != 1:
        return None
    gap, = gaps
    text = gap.text.strip(" ，,、。？！?!")
    if not text:
        return None
    return ProposedPhrase(Mention(gap.start + gap.text.index(text), text), "condition", frozenset())


async def prepare_composed(
    session: FirstLookup, words: MeasureWords, basis: NameBasis, intent: EventIntent,
    scope: ScopeGrant, access: DeliveryAccess, paths: PathPolicy, values: ValuePolicy,
) -> ComposedPlan | str:
    """两侧独立约束都成立后才核准共同上游。把数量对照的假设与范围合并成一次确认。"""
    rows = {DefinitionRef(*r): d for r, d in words.rows.items() if usable(d.get("status"), session.allow_trial)}
    items = {DefinitionRef(*item.ref): item for item in words.measures.items}
    # 跟进引用主量，不参与两项数量的范围划分。原提议完整保留供确认与恢复。
    later = tuple(g for g in basis.goals if g.intent in ("detail", "related"))
    primary = tuple(g for g in basis.goals if g not in later)
    offered = missing_comparison(primary, basis.version)
    if offered:
        primary = comparison_pair(primary, rows, items, {}, version=basis.version)
        if not primary:
            return "clarify"
    complete = (basis.version in COMPLETE_VERSIONS and len(primary) == 2 and any(g.intent == "pair" for g in primary)
                and primary[0].focus == primary[1].focus)
    if complete:
        if basis.version == V38:
            primary = group_phrases(primary, rows, items)
        delta = _difference_word(session.view.question, primary, items)
        if not delta or not (goals := shared_goals(primary, rows, items, delta=delta)):
            return "clarify"
    else:
        goals = scoped_goals(primary, rows, items)
    measures = tuple(g for g in goals if g.measure)
    reads = tuple(g for g in goals if g.operation == "read")
    if (
        basis.combine != "separate" or not measures or len(reads) != 1 or len(measures) + 1 != len(goals)
        or any(g.gap != "none" or g.claims for g in goals)
    ):
        return "unsupported"
    read, = reads
    if len(read.paths) != 1 or len(read.paths[0].steps) != 1 or not read.paths[0].steps[0].single_valued:
        return "invalid_link"
    upper = read.paths[0].end
    if not all(any(p.end == upper for p in g.paths) for g in measures):
        return "invalid_link"

    # 只共享两侧已指明的同一端名称。两处同步校验，名称相同仍不能证明键相同。
    coverage: list[Mention] = []
    value = None
    expected = None
    # 分组只在完整取回后检查，不是名称筛选，也不进入每笔固定的范围说明。
    subject = items[measures[0].measure].definition["measure"]["subject"]
    excluded = None
    if complete:
        # 同一主体上还有别的基准时，不能凭用户问到缺口就选定其中一套规则。
        item = items[measures[0].measure]
        if not excludes_missing(words, item) or any(
            other is not item and "baseline" in (m := other.definition["measure"]) and m["subject"] == subject
            for other in items.values()
        ):
            return "clarify"
        owner = measures[0].paths[0].start
        try:
            rights = _permissions(paths, access, (owner,), rows)[0][1]
        except QuantityGap as error:
            return str(error)
        properties = {r.ref: r for r in rows if r.kind == "property"}
        key = _primary(rows[owner], properties)
        if not key:
            return "missing_key"
        excluded = {rights.plant, key}
    for phrase in measures[0].support:
        try:
            count = group_condition(phrase, subject, rows, excluded=excluded)
        except QuantityGap as error:
            return str(error)
        if count:
            if expected or not all(phrase in g.support for g in measures):
                return "clarify"
            expected = count
            coverage.append(phrase.mention)
            measures = tuple(replace(g, support=tuple(p for p in g.support if p != phrase)) for g in measures)
            if complete:
                read = replace(read, support=tuple(p for p in read.support if p != phrase))
    if complete:
        try:
            demand, read = joint_limits(measures[0], read, rows, expected)
        except QuantityGap as error:
            return str(error)
        measures, reads = (demand,), (read,)

    async def verify_both(required):
        """两个读法都核过目录归属和授权后，才一次取齐依赖。"""
        nonlocal value
        value = await prepare_values(
            session, words, _part(basis, reads), scope, access, values, coverage=coverage,
            asking=bool(ENOUGH.fullmatch(read.focus.mention.text)), co_required=required, batch_subject=subject,
        )
        return value if isinstance(value, str) else None

    follow = None
    if later:
        source = items[measures[0].measure]
        follow = await prepare_gaps(
            session, words, _part(basis, (*measures, *later)), intent, scope, access, paths,
            (source, measures), coverage=coverage, verify_with=verify_both,
        )
        if isinstance(follow, str):
            return follow
        batch = follow.batch
    else:
        batch = await prepare_batch(
            session, words, _part(basis, measures), intent, scope, access, paths, coverage=coverage,
            verify_with=verify_both,
        )
    if isinstance(batch, str):
        return batch
    if "difference" not in batch.targets or not isinstance(value, ObjectPlan):
        return "unsupported"
    if offered and not value.local:
        # 共同上游只提供连接键，没有给出另一端自己的范围时不能补查该端。
        return "clarify"
    if expected:
        owner = batch.binding.rule.subject
        rights = dict(batch.permissions)[DefinitionRef(*owner.detail.ref)]
        if expected.column not in rights.display or expected.column in (rights.plant, DefinitionRef(*owner.primary_key.ref)):
            return "not_authorized"
    if (
        not _covered(session.view.question, coverage) or value.limitation
        or value.attribute.definition.get("baseType") not in ("decimal", "integer")
        or not (value.unit_property or value.attribute.definition.get("unit"))
    ):
        return "unsupported"
    if not value.link or not value.upstream or DefinitionRef(*value.link.target.detail.ref) != upper:
        return "invalid_link"
    index = next((i for i, u in enumerate(batch.upstream) if u.link.target.detail.ref == value.link.target.detail.ref), None)
    if index is None or batch.upstream[index].text != value.upstream:
        return "invalid_link"
    if global_target(value) != dict(batch.permissions)[upper].global_rows:
        return "not_authorized"

    zone = ZoneInfo(session.access.time_zone)
    stamp = scope.context[scope.snapshot_for(value.owner.name).field]
    spec = batch.item.definition["measure"]
    where = ""
    if term := value.local:
        op = "含" if term.contains else "为"
        where = f"（{term.column.definition['name']}{op}“{term.value}”）"
    groups = ""
    if expected:
        # 组数是要验证的范围。即使分组原词与列名相符，也不能预先认定组数已满足。
        word = f"“{expected.word}”" if expected.word else ""
        groups = f"{word}按“{expected.label}”分组，核对是否恰有 {expected.expected} 组。"
    subject = batch.binding.rule.subject.detail.definition["name"]
    selection = f"只查{batch.scope}的{subject}。" if batch.scope else f"核对{subject}。"
    continuation = follow.continuation if follow else ""
    meaning = ""
    if complete and all(g.operation == "read" for g in primary):
        meaning = f"“{delta.mention.text}”按扣减后的差额核对，不直接合计“{batch.binding.rule.baseline.definition['name']}”。"
    unit = value.attribute.definition.get("unit")
    units = f"只对照同为“{unit}”的量。" if unit else "按记录核实单位，只对照同单位的量。"
    # 共用量是待确认的假设。追查沿用已核准的范围说明，不重复嵌入另一道确认题。
    prompt = (
        f"可以假设“{value.label}”全部可用且只计一次，看能否补足差额吗？\n"
        f"{selection}{groups}{meaning}逐笔算“{spec['baseline']['differenceName']}”"
        f"（{batch.binding.rule.baseline.definition['name']}减去{spec['name']}），只合计正差额。\n"
        f"取同一{value.link.target.detail.definition['name']} {moment(stamp, zone)} 的"
        f"{value.owner.detail.definition['name']}快照{where}。{units}{continuation}"
    )
    return ComposedPlan(batch, value, index, prompt, expected, follow)
