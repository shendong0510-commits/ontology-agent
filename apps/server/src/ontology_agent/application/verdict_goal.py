"""把一次局部判断提议放回当前完整目录。只交还可核实的定义与原编号，不能由提议签发实例键。"""

import re
from collections import defaultdict
from dataclasses import dataclass, replace

from ontology_agent.adapters.models.available import FACT_VERSIONS
from ontology_agent.adapters.models.protocol import DISCOVERY_VERSIONS
from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import link_ends, usable
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.window_rule import applies_at
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .first_lookup import FirstLookup
from .goal_intake import _CheckedWords, _IDENTIFIER, _uncovered, GoalIntake
from .local_goals import ProposedGoal
from .local_names import OutputRef
from .meaning_candidates import QUESTION, _overlaps
from .measure_goals import MeasureWords
from .measure_plan import _NOW
from .name_proposal import NameBasis
from .origin_choice import OriginChoice, origin_paths
from .proposed_scope import _labels, _simple


@dataclass(frozen=True, repr=False)
class BoundVerdict:
    """同一目录里的范围起点和判断主体。仍须核实原条件、规则正文和实际命中。"""

    words: _CheckedWords
    start: CatalogRef
    owner: CatalogRef
    function: CatalogRef
    output: OutputRef
    relation: CatalogRef | None
    reference: Mention
    # 只有已核的备选起点才会带入。读取前仍须用新访问重核题干、规则及明确答复。
    choice: OriginChoice | None = None


def _predicate(text: str) -> str:
    """保留否定、比较和状态本身。疑问助词既可在引文里，也可在引文之外。"""
    # 发现提议已核实句末问号的位置。含义比较去掉这一个标点，仍保留原引文复核。
    return normalized(text).removesuffix("?").rstrip("吗呢呀啊").removesuffix("了").replace("是否", "", 1).strip()


def measure_competitor(words: _CheckedWords, basis: NameBasis, focus: Mention, *, judge: bool = False) -> bool:
    """登记查询名不一定是口径名。原值、判断均须核对可见的口径和已发布的子结果。"""
    if isinstance(words, MeasureWords):
        text = normalized(focus.text)
        predicate = _predicate(text) if judge else None
        for item in words.measures.items:
            measure = item.definition["measure"]
            names = [measure.get("name"), *measure.get("aliases", ())]
            if basis.version in DISCOVERY_VERSIONS:
                names.extend((measure.get("baseline", {}).get("differenceName"), measure.get("balance", {}).get("name")))
            # 对同一已核焦点去除句末问号和疑问助词，不重造一个改过字的原文片段。
            if any(n and (normalized(n) == text or predicate and _predicate(n) == predicate) for n in names):
                return True
    return False


def _matches(focus: str, label: str, anchors: set[str]) -> bool:
    """动作名可能连写在焦点或输出上。只有另一部分也有出处，才可按完整判断匹配。"""
    predicate = _predicate(label)
    if predicate == focus:
        return True
    short, long = sorted((predicate, focus), key=len)
    if len(short) < 2:
        return False
    for part in (long.removesuffix(short), long.removeprefix(short)):
        if part != long and len(part) >= 2 and any(part in name for name in anchors):
            return True
    return False


def _about_subject(
    focus: str, label: str, subjects: set[str], rules: set[str], *, competing: bool = False,
) -> bool:
    """存在式输出按“有＋状态＋主体”核对。原问连写的动作须同时出现在函数和输出主体中。"""
    text = _predicate(label)
    if len(focus) < 2 or not text.startswith("有"):
        return False

    # 原问直接命中存在式状态时，即使另一个函数名未明示判断，也不能排除它的输出。
    prefix = "有" + focus
    if text.startswith(prefix) and (competing or any(name.endswith("是否" + focus) for name in rules)):
        rest = text.removeprefix(prefix)
        return len(rest) >= 2 and any(rest in name for name in subjects)

    # 连写时按函数里的“是否”划分。选中项不能丢掉动作前的否定或限定，竞争项仍按完整动作核对。
    for name in rules:
        before, _, state = name.partition("是否")
        if len(state) < 2 or not focus.endswith(state):
            continue
        action = focus.removesuffix(state)
        if len(action) < 2 or not before.endswith(action):
            continue
        if not competing and before not in (action, "判断" + action):
            continue
        rest = text.removeprefix("有" + state)
        if rest != text and rest.startswith(action) and any(s.endswith(rest) for s in subjects):
            return True
    return False


def _role_names(edge: dict, start: CatalogRef) -> set[str]:
    """同一关系两个方向可能表达不同角色，只从实际出发端取显示名称。"""
    side = "from" if edge["from"] == start.ref else "to"
    return _labels(edge) | _labels(edge["ends"][side])


def _competes(
    outputs: dict, names: set[str], subjects: set[str], roles: list[set[str]],
    predicate: str, qualifiers: set[str], selected: str | None,
) -> bool:
    """每条可用关系分别解释候选。不能拼接两种角色，也不能借已选规则的动作词证明另一输出。"""
    for role in roles or [set()]:
        context = subjects | role
        evidence = context | names
        missing = {word for word in qualifiers if not any(word in name for name in evidence)}
        if selected is None and not missing and any(_matches(predicate, label, context) for label in names):
            return True
        for key, field in outputs.items():
            label = field.get("label")
            if key == selected or not label or any(word not in normalized(label) for word in missing):
                continue
            if _matches(predicate, label, evidence) or _about_subject(
                predicate, label, subjects, names, competing=True,
            ):
                return True
    return False


def verdict_goal(
    session: FirstLookup, words: _CheckedWords, goal: ProposedGoal, *, discovery: NameBasis | None = None,
) -> BoundVerdict | GoalIntake:
    """只接收本次一项判断提议。先检查完整原话与竞争，再查资格，不能靠缺权限消歧。"""
    stop, question = words.stopped, words.intake.question
    if reason := words.check():
        return stop(reason)
    target, focus = goal.target, goal.focus.mention
    origins = discovery is not None and bool(goal.paths)
    if goal.operation != "judge" or not isinstance(target, OutputRef) or goal.claims:
        return stop("unsupported", focus)
    if goal.gap != "none" and not (origins and goal.gap == "ambiguous"):
        return stop("unsupported", focus)
    if origins and goal.focus.candidates - {target, target.function}:
        return stop("verdict_conflict", focus)
    refs = [p for p in goal.support if p.role == "reference"]
    if origins and len(refs) > 1:
        return stop("origin_references", *(p.mention for p in refs))
    if len(refs) != 1 or not _IDENTIFIER.fullmatch(refs[0].mention.text):
        return stop("unsupported", focus)
    ref, = refs
    # 裸观察词只引用本次任务时点。保留原文覆盖，不能让它参与编号起点的竞争。
    observed = [p for p in goal.support if p.role == "time"]
    if observed and (
        len(observed) != 1 or observed[0].candidates or not discovery or discovery.version not in FACT_VERSIONS
        or not re.fullmatch(_NOW, observed[0].mention.text)
    ):
        return stop("unsupported", focus)
    others = [p for p in goal.support if p is not ref and p not in observed]
    rows = {r: row for r, row in words.rows.items() if usable(row.get("status"), session.allow_trial)}
    current = {DefinitionRef(*r): r for r in rows}
    function = current.get(target.function)
    if not function or target not in goal.focus.candidates:
        return stop("invalid_proposal", focus)
    rule = rows[function]
    selected = rule.get("outputs", {}).get(target.key, {})
    if (
        rule.get("category") != "rule" or selected.get("type") != "boolean"
        or selected.get("label") != target.label
    ):
        return stop("unsupported", focus)
    types = {r.ref: r for r in rows if r.kind == "objectType"}
    owner = types.get(rule.get("objectType"))
    if not owner:
        return stop("incomplete", focus)

    labels = {r: _labels(row) for r, row in rows.items()}
    anchors = labels[owner] | labels[function]

    def matches_output(predicate: str) -> bool:
        # 存在式标签须同时有函数与主体依据。分词和最终核实使用同一判据。
        return _matches(predicate, target.label, anchors) or _about_subject(
            predicate, target.label, labels[owner], labels[function],
        )

    pronoun = None
    if origins and not others and focus.text.startswith(("这", "那", "该")) and not matches_output(_predicate(focus.text)):
        # 只在已核所求之前切开，优先保留最长的完整谓语。指代仍须与漏标时一样核实原位置和竞争。
        for i in range(1, len(focus.text)):
            if not _simple(focus.text[:i].rstrip().removesuffix("的")):
                break
            if not focus.text[i].isspace() and matches_output(_predicate(focus.text[i:])):
                focus = Mention(focus.start + i, focus.text[i:])
                if measure_competitor(words, discovery, focus, judge=True):
                    return stop("verdict_conflict", focus)
                break
    spans = [focus, ref.mention, *(p.mention for p in others)]
    if observed:
        word = observed[0].mention
        end = word.start + len(word.text)
        if question[end:end + 1] in ("，", ","):
            end += 1
        spans.append(Mention(word.start, question[word.start:end]))
    end = len(question.rstrip().rstrip("？?！!。").rstrip("吗呢呀啊").removesuffix("了"))
    if gaps := _uncovered(question, 0, end, spans, QUESTION):
        if not origins or others or len(gaps) != 1:
            return stop("unsupported", *gaps)
        gap, = gaps
        text = gap.text.strip().removesuffix("的").rstrip()
        if (
            gap.start != ref.mention.start + len(ref.mention.text) or gap.start + len(gap.text) != focus.start
            or not text.startswith(("这", "那", "该")) or not _simple(text)
        ):
            return stop("unsupported", gap)
        pronoun = Mention(gap.start + gap.text.index(text), text)

    edge = choice = None
    explicit = set()
    if origins:
        source = discovery
        if observed:
            source = replace(discovery, goals=(replace(goal, support=(ref, *others)),))
        paths = origin_paths(session, source, owner, rows, pronoun=pronoun)
        if isinstance(paths, str):
            return stop(paths, ref.mention)
        start, edge, choice = paths
        if choice and observed:
            choice = replace(choice, proposal=discovery)
        # 唯一一处主体词已按起点核过，不能再把它当作终点或规则的限定词。
        others = []
    else:
        scoped = {r for r in types.values() if "scopedIdentifier" in rows[r]}
        explicit = {r for r in scoped if any(normalized(p.mention.text) in labels[r] for p in others)}
        starts = explicit or scoped
        if len(starts) != 1:
            return stop("clarify" if starts else "unsupported", ref.mention)
        start, = starts
    declaration = rows[start]["scopedIdentifier"]
    if not isinstance(declaration, dict) or not valid_segment(question, ref.mention, declaration.get("separator")):
        return stop("unsupported", ref.mention)

    if start != owner and not edge:
        links = session._link_rows(start, owner)
        if isinstance(links, str):
            return stop(links)
        if len(links.items) != 1:
            return stop("clarify" if links.items else "unsupported", focus)
        (edge, row), = links.items
        if not row or not link_ends(row, start.ref, owner.ref, None):
            return stop("invalid_link")
    if goal.relation is not None and (not edge or current.get(goal.relation) != edge):
        return stop("invalid_proposal", focus)

    # 目标主体可由类型名、端名、所属函数或输出中的动作得到支持。编号本身不证明业务含义。
    if edge:
        anchors.update(_role_names(rows[edge], start))
    predicate = _predicate(focus.text)
    named_target = not edge or goal.relation is not None or origins
    # 允许只问简称和判断。若另有泛称，仍须逐段核实，不能拿简称覆盖掉未绑定的词。
    generic = False
    qualifiers = set()
    for part in others:
        word = normalized(part.mention.text)
        if part.role not in ("subject", "condition"):
            return stop("unsupported", part.mention)
        if any(word in labels[r] for r in types.values() if r not in (start, owner)):
            return stop("clarify", part.mention)
        if word in labels[start]:
            continue
        if (
            part.role == "subject" and not explicit and not generic and _simple(word)
            and (part.candidates == {DefinitionRef(*start)} or any(word in name for name in labels[start]))
        ):
            # 短泛称可能另有正式归属。不能只因模型指向唯一带范围编号的类型就略过这段原话。
            outside = {r: row for r, row in rows.items() if r not in (start, owner, function, edge)}
            matches = _overlaps(part.mention, outside)
            if isinstance(matches, str):
                return stop(matches, part.mention)
            if matches or any(word in labels[r] for r in outside):
                return stop("clarify", part.mention)
            generic = True
        elif len(word) >= 2 and (any(word in name for name in anchors) or word in normalized(target.label)):
            anchors.add(word)
            qualifiers.add(word)
            named_target = True
        else:
            return stop("unsupported", part.mention)
    if not named_target and any(
        predicate[i:i+2] in name for name in labels[owner] for i in range(len(predicate) - 1)
    ):
        named_target = True
    if not named_target or not predicate:
        return stop("unsupported", focus)
    if not matches_output(predicate):
        return stop("verdict_unmatched" if origins else "unsupported", focus)

    # 对照完整目录，包括未投影的判断、查询和原值。无关系线索时仍检查候选自己的名称与归属。
    roles_by_subject = defaultdict(list)
    for candidate, row in rows.items():
        if candidate.kind != "linkType" or start.ref not in (row.get("from"), row.get("to")):
            continue
        end = row.get("to") if row.get("from") == start.ref else row.get("from")
        if end in types and link_ends(row, start.ref, end, None):
            roles_by_subject[end].append(_role_names(row, start))
    for candidate, row in rows.items():
        if candidate.kind not in ("function", "query", "property"):
            continue
        if candidate.kind == "function" and applies_at(row, words.intake.observed_at) is False:
            continue
        subject = row.get("objectType")
        outputs = row.get("outputs", {}) if candidate.kind == "function" else {}
        if _competes(
            outputs, labels[candidate], labels.get(types.get(subject), set()), roles_by_subject.get(subject, []),
            predicate, qualifiers, target.key if candidate == function else None,
        ):
            return stop("clarify", focus)
    if "function" not in words.kinds or edge and "linkType" not in words.kinds:
        return stop("not_authorized")
    return BoundVerdict(words, start, owner, function, target, edge, ref.mention, choice)
