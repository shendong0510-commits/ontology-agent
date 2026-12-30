"""核对一批提议在完整目录里的归属。只有原问支持的限定和可查方向才可传给下一项。"""

import re
from dataclasses import dataclass, replace

from ontology_agent.adapters.models.protocol import (
    DISCOVERY_VERSIONS, EXECUTABLE_VERSIONS, FINISH_VERSIONS, NARROW_VERSIONS, V38,
)
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding import valid_mention
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .fact_paths import directed_steps, hinted_steps
from .fact_requests import explicit_requests, valid_requests
from .followup_purpose import inferred_purpose
from .goal_intake import _uncovered, leading_phrase
from .local_goals import PathStep, ProposedGoal
from .local_names import OutputRef
from .measure_plan import _NOW, _one
from .name_proposal import NameBasis
from .path_names import directions
from .path_plan import PathAccess
from .proposed_scope import ProposedPhrase, _MODIFIER, _labels, _simple
from .verdict_goal import _competes, _matches, _predicate


@dataclass(frozen=True, repr=False)
class SuccessorGoals:
    """保留用户指明的关联和仍待澄清的所求。后者不能直接产生查询。"""

    reference: ProposedPhrase
    judgment: ProposedGoal
    duration: str
    collection: PathStep
    inputs: dict[str, PathStep]
    extra: tuple[PathStep, ...]
    pending: tuple[ProposedGoal, ...]
    gaps: tuple[str, ...]
    confirm: bool
    # 同一引文兼作判断和集合所求时，另存要确认的完整引文及核准的集合端。
    shared: tuple[ProposedPhrase, PathStep] | None
    # 用户尚未确认的次问解释与原提议分开，不能当成模型已经选定的依赖。
    purposes: dict[ProposedGoal, str]

    @property
    def participants(self) -> set[DefinitionRef]:
        """只有主体或能溯到唯一一笔原记录的输入端可用于跟进。"""
        return {self.collection.end, *(h.end for h in self.inputs.values() if h.single_valued)}


# 每个引文单独核实后，只允许提问和连接成分留在引文之外。不能借“查哪些”丢掉额外限定。
_JOIN = re.compile(
    r"(?:\s|请问|请|帮我|查(?:询|下)?|看看?|一下|哪些|哪几笔|分别|各自|有|会|是否|是|的|呢|吗|了|"
    r"对应|关联|和|与|以及|及|并|再|[，,、？?。！!；;])*+"
)
_ASK = re.compile(r"^(?:对应的?|关联的?|是否|会|哪些|哪几笔)+|(?:有哪些|是谁|是什么|吗|呢|\?)+$")
_SET_WORD = r"(?:哪些|哪几笔)"
_SET_ASK = re.compile(rf"(.*?){_SET_WORD}(.+)")


def _attached_subject(goal: ProposedGoal) -> ProposedPhrase | None:
    """原词定位若把所求末尾的对象单列为主体，只允许接回紧随集合问词的这一处引文。"""
    focus = goal.focus.mention
    if not re.search(rf"{_SET_WORD}$", focus.text):
        return None
    end = focus.start + len(focus.text)
    subjects = (p for p in goal.support if p.role == "subject" and p.mention.start >= end)
    return min(subjects, key=lambda p: p.mention.start, default=None)


def aggregate_output(target: OutputRef, header: dict) -> bool:
    """只识别声明为布尔值且有聚合来源的输出。每条输入的角色和基数仍由 _sources 核实。"""
    return header.get("outputs", {}).get(target.key, {}).get("type") == "boolean" and any(
        "aggregate" in spec.get("source", {}) for spec in header.get("inputs", {}).values()
    )


def asks_collection(goal: ProposedGoal, header: dict, version: str) -> bool:
    """只有已选择聚合判据并问到集合时，才从发布输入核实省写的范围。"""
    if (
        version not in EXECUTABLE_VERSIONS or goal.operation != "judge" or not isinstance(goal.target, OutputRef)
        or not (_SET_ASK.fullmatch(goal.focus.mention.text) or _attached_subject(goal))
    ):
        return False
    return aggregate_output(goal.target, header)


def _spoken_judgment(text: str) -> bool:
    """仅供单项判断的确认。允许短语里的非计时“点”，不消去真实时刻、比较、并列或另一所求。"""
    if (
        not re.fullmatch(r"[\u4e00-\u9fff]{1,8}", text) or any(c.isnumeric() for c in text)
        or re.search(r"[并还再仅除均都至从按另更较]|及(?=.)|范围|开始|结束|等于|大约|数量|名单|查询|列出", text)
        or any(m.group() != "点" for m in _MODIFIER.finditer(text))
    ):
        return False
    if "点" in text:
        # 数字和“几”已排除。单独成词、整半刻或明确计时的搭配仍有时刻含义。
        return text.count("点") == 1 and not re.search(r"^点|[整半钟时正零几]点|点[整半钟刻]|凌晨|傍晚", text)
    return True


def shared_predicate(
    goals: tuple[ProposedGoal, ...], judge: ProposedGoal, *, version: str = "", question: str = "",
) -> tuple[ProposedPhrase, ProposedGoal | None] | None:
    """判据必须只指向选定输出。附属集合可以省写或复用原限定，不能另加条件。"""
    collections = [g for g in goals if g.operation == "collect"]
    attached = version in EXECUTABLE_VERSIONS
    if len(collections) > 1:
        return None
    collect = collections[0] if collections else None
    terms = set(judge.support)
    conditions = [p for p in terms if p.role == "condition"]
    if not conditions and question and version in NARROW_VERSIONS:
        # 名单可由规则输入唯一确定。无论是否单列名单，都只把紧邻的判据交回原规则和参与端核验。
        focus = judge.focus.mention
        if part := _SET_ASK.fullmatch(focus.text):
            before = leading_phrase(question, focus, [p.mention for p in terms], _JOIN)
            if before or collect and not _JOIN.fullmatch(part[1]):
                start = before.start if before else focus.start
                word = replace(focus, start=start, text=question[start:focus.start + len(part[1])].rstrip())
                conditions.append(replace(judge.focus, mention=word, candidates=frozenset({judge.target})))
    if (
        {p.role for p in terms} - {"reference", "condition", "subject"}
        or len(conditions) != 1 or conditions[0].candidates != {judge.target}
        or judge.gap != "none" or any(g.claims for g in goals)
        or any(
            g.operation != "unknown" or g.target or g.paths or not g.intent and set(g.support) != terms
            for g in goals if g not in (judge, collect)
        )
    ):
        return None
    if collect:
        if (
            not isinstance(collect.target, DefinitionRef) or collect.target.kind != "objectType"
            or judge.focus != collect.focus or judge.focus.candidates != {judge.target, collect.target}
            or collect.gap != "none" or not set(collect.support) <= terms
            or not attached and set(collect.support) != terms
        ):
            return None
    elif not attached or judge.focus.candidates != {judge.target} or not (
        _SET_ASK.fullmatch(judge.focus.mention.text) or _attached_subject(judge)
    ):
        return None
    return conditions[0], collect


def _roles(hop: PathStep, rows: dict) -> set[str]:
    """同一条关系反向可能是另一角色，不能拿另一侧的显示名证明本次走向。"""
    label = dict(directions(rows[hop.relation]))[hop.direction]
    return {normalized(label)} if label else _labels(rows[hop.relation])


def _sources(judge: ProposedGoal, rows: dict, edges: tuple[PathStep, ...]) -> tuple[dict[str, PathStep], str]:
    """用发布摘要找需要签发的依赖。完整表达式、单位和同条件分支稍后须由平台核对。"""
    target = judge.target
    if not isinstance(target, OutputRef) or target not in judge.focus.candidates:
        raise QuantityGap("invalid_proposal")
    header = rows[target.function]
    outputs, inputs = header["outputs"], header["inputs"]
    if (
        header.get("category") != "rule" or header.get("implementation") != {"kind": "expression"}
        or len(outputs) != 2 or len(inputs) != 2 or outputs[target.key].get("type") != "boolean"
        or outputs[target.key]["label"] != target.label or not target.label.strip()
    ):
        raise QuantityGap("unsupported")
    duration = _one([key for key, value in outputs.items() if value["type"] == "duration"])
    hops = {}
    for name, spec in inputs.items():
        via = spec["source"]["aggregate"]
        # 聚合从判断主体查起。不能先按终点过滤掉同名端，再用剩余的一条宣称方向唯一。
        hop = _one([
            h for h in edges if h.start.ref == header["objectType"]
            and rows[h.relation].get("ends", {}).get(
                "from" if h.direction == "forward" else "to", {}
            ).get("apiName") == via["link"]
        ])
        if via["objectType"] != hop.end.ref or via["op"] != "max":
            raise QuantityGap("invalid_link")
        hops[name] = hop
    return hops, duration


def _collection(
    basis: NameBasis, rows: dict, edges: tuple[PathStep, ...], inputs: tuple[PathStep, ...],
    judge: ProposedGoal, reference: ProposedPhrase,
) -> tuple[PathStep, bool]:
    """按共同短号所属类型找集合。反向核实同一关系，不给模型提议的任意相邻边签发键。"""
    scoped = {h.end for h in inputs if "scopedIdentifier" in rows[h.end]}
    named = {r for r in scoped if any(
        p.role == "subject" and normalized(p.mention.text) in _labels(rows[r]) for p in basis.phrases
    )}
    # 不相关对象也可能声明短号。只在原提议和两项时间来源共同支持的端点上核对。
    scope = {end for end in scoped if any(
        end in (p.steps[0].start, p.steps[0].end) for p in basis.paths
    )}
    # 判断可以只选用规则，短号属于它的一个聚合来源。此时只考虑同一条声明的反向读取。
    source = _one(list(named or scope or scoped))
    back = _one([h for h in inputs if h.end == source])
    into = _one([h for h in edges if h.start == source and h.relation == back.relation and h.end == back.start])
    if any(p.steps[0] in (into, back) for p in basis.paths):
        return into, False
    # 已列的另一条聚合输入只说明那项时间从何取得，不能代表短号的起点。所有显式路线仍须逐步核对。
    if (not explicit_requests(basis) or reference not in judge.support
            or not back.single_valued or len(scoped) != 1):
        raise QuantityGap("invalid_link")
    # 规则固定了输入的正式端名。经另一个输入绕回主体的路径不能承担这个角色，不参与补边。
    # 同端不同角色仍在下方按完整目录排歧。
    return into, True


def _participant(name, collection, inputs, rows):
    """所问对象须唯一对应判断主体或单值输入。不能借聚合值给某一条来源记录归因。"""
    name = normalized(name).removesuffix("?").strip()
    choices = [collection]
    if all(h.single_valued for h in inputs.values()):
        choices.extend(h for h in inputs.values() if h.end != collection.start)
    # 简称须指向唯一参与端，不能把其他类型的正式名借来解释这条规则。
    selected = _one([
        h for h in choices if any(name == label or len(name) >= 2 and name in label
                                  for label in _labels(rows[h.end]) | _roles(h, rows))
    ])
    if any(ref != selected.end and ref.kind == "objectType" and name in _labels(row) for ref, row in rows.items()):
        raise QuantityGap("clarify")
    return selected


def _included_selection(basis, question, judge, collection, inputs, rows, *, condition=None):
    """按原句核实集合问词后的参与端。判据可单列，主体不能跨过其他引文或断句。"""
    word = judge.focus.mention
    end = min((p.mention.start for p in basis.phrases if p.mention.start > word.start), default=len(question))
    attached = _attached_subject(judge)
    if attached:
        if end != attached.mention.start or question[word.start + len(word.text):end].strip():
            raise QuantityGap("unsupported")
        end += len(attached.mention.text)
    text = re.split(r"[，,、？?。！!；;\r\n]", question[word.start:end], maxsplit=1)[0].rstrip()
    part = _SET_ASK.fullmatch(text)
    if not part or not (part[1] or condition):
        return None
    selected = _participant(part[2], collection, inputs, rows)
    if attached and (
        part[2].strip() != attached.mention.text or not attached.candidates <= {selected.end, selected.relation}
    ):
        raise QuantityGap("invalid_proposal")
    if condition:
        return _joined_predicate(basis, question, condition, word, part[1]), selected
    return replace(judge.focus, mention=replace(word, text=text)), selected


def _joined_predicate(basis, question, condition, focus, prefix):
    """只把判据与所求间的短谓语一起交用户确认。不能跨越其他引文，或把动词当作无意义的连接词。"""
    word = condition.mention
    text = question[word.start:focus.start + len(prefix)].rstrip()
    tail = text[len(word.text):].strip()
    if (
        not text.startswith(word.text) or not _spoken_judgment(normalized(text))
        or tail and not re.fullmatch(r"[会能将可][\u4e00-\u9fff]{1,2}", tail)
        or any(word.start < p.mention.start < focus.start for p in basis.phrases)
    ):
        raise QuantityGap("unsupported")
    return replace(condition, mention=replace(word, text=text))


def _shared_selection(
    basis: NameBasis, question: str, judge: ProposedGoal, collection: PathStep, inputs: dict[str, PathStep], rows: dict,
) -> tuple[ProposedPhrase, PathStep] | None:
    """共用判断只允许提议原集合或规则的单值输入。不能把另一条直达关系改走明细。"""
    pair = shared_predicate(basis.goals, judge, version=basis.version, question=question)
    if not pair and basis.version in FINISH_VERSIONS:
        # 新版可把判断焦点作为另一项的条件。两者若隔着有含义的动词，须把整段交用户确认。
        pairs = [
            (term, goal) for goal in basis.goals if goal.operation == "collect" and goal.target
            for term in goal.support if term.role == "condition" and term.mention == judge.focus.mention
            and term.candidates <= {judge.target} and set(goal.support) - {term} == set(judge.support)
        ]
        if len(pairs) == 1:
            word, goal = pairs[0]
            end = word.mention.start + len(word.mention.text)
            if not _JOIN.fullmatch(question[end:goal.focus.mention.start]):
                pair = word, goal
    if not pair and explicit_requests(basis) and not any(g.operation == "collect" for g in basis.goals):
        return _included_selection(basis, question, judge, collection, inputs, rows)
    if not pair:
        return None
    condition, collect = pair
    if not collect and _attached_subject(judge):
        # 判据被分列后，所求可能只剩集合问词。紧邻的对象仍按相同声明核对，不能借此另选路线。
        return _included_selection(basis, question, judge, collection, inputs, rows, condition=condition)
    focus = (collect or judge).focus.mention
    # 先独立核实原话所指。附列过集合时，声明的方向、参与端和每一跳都须与它相符。
    part = _SET_ASK.fullmatch(focus.text)
    name = part[2] if part else _ASK.sub("", normalized(focus.text))
    selected = _participant(name, collection, inputs, rows)
    if collect and (
        collect.target != selected.end or len(collect.paths) != 1 or not judge.paths and not explicit_requests(basis)
        or collect.paths[0].steps not in ((selected,), (collection, selected))
    ):
        raise QuantityGap("invalid_link")

    return _joined_predicate(basis, question, condition, focus, part[1] if part else ""), selected


def _judgment(judge: ProposedGoal, rows: dict, collection: PathStep, predicate: ProposedPhrase | None) -> bool:
    """从正式名称核实谓词。无直接名称依据的短问只能提出具体判断，不能当作明确点名。"""
    target = judge.target
    subjects = _labels(rows[collection.end])
    labels = _labels(rows[target.function]) | subjects | _roles(collection, rows)
    focus = predicate or judge.focus
    raw = normalized(focus.mention.text)
    if predicate and (selection := _SET_ASK.fullmatch(raw)):
        # 集合已由本次声明单独核过。这里只核判据，确认仍展示完整原句。
        raw = selection[1].strip()
    text = _predicate(_ASK.sub("", raw))
    explicit = _matches(text, target.label, labels) or text in _labels(rows[target.function])
    if not text or not explicit and not _spoken_judgment(text):
        raise QuantityGap("unsupported")
    if not explicit and focus.candidates - {target, target.function}:
        raise QuantityGap("clarify")
    # 连写后的完整谓语不能掩盖原判据与起点状态、其他布尔输出的重名。
    terms = {text}
    if predicate:
        terms.update(_predicate(p.mention.text) for p in judge.support if p.role == "condition")
        if predicate.mention.start == judge.focus.mention.start:
            terms.add(_predicate(judge.focus.mention.text))
    for ref, row in rows.items():
        outputs = row.get("outputs", {}) if ref.kind == "function" else {}
        if not explicit:
            # 目录小表可能遗漏另一列、角色或对象。不能把其中的正式名称连同限定吞作口语。
            names = _labels(row)
            if ref.kind == "linkType":
                names.update(normalized(label) for _, label in directions(row) if label)
            names.update(normalized(o["label"]) for k, o in outputs.items()
                         if o.get("label") and (ref, k) != (target.function, target.key))
            if any(text == name or len(name) >= 2 and name in raw for name in names):
                raise QuantityGap("clarify")
        if ref.kind not in ("property", "function", "query"):
            continue
        owner = _labels(rows[collection.start]) if predicate and row.get("objectType") == collection.start.ref else subjects
        if any(_competes(
            outputs, _labels(row), owner, [_roles(collection, rows)], term, set(),
            target.key if ref == target.function else None,
        ) for term in terms):
            raise QuantityGap("clarify")
        if not explicit and row.get("objectType") == collection.end.ref and ref != target.function and any(
            o.get("type") == "boolean" for o in outputs.values()
        ):
            raise QuantityGap("clarify")
    return not explicit


def _coverage(
    basis: NameBasis, question: str, rows: dict, used: set[PathStep], today: bool, predicate: ProposedPhrase | None,
    judge: ProposedGoal,
) -> bool:
    """起点、判断主体和另一个来源可在同句中出现。未落实的字段值、时间或否定不能归作主体泛称。"""
    # 同一个位置可以是判断焦点，也可以在其他目标中作条件。覆盖只计一次，含义须按目标各自核对。
    phrases = {p for g in basis.goals for p in (*g.support, g.focus)}
    words = {p.mention for p in phrases}
    if (
        words != {p.mention for p in basis.phrases}
        or any(not valid_mention(question, p.mention) or p.mention.expansions for p in phrases)
    ):
        raise QuantityGap("unsupported")
    if predicate and (subject := _attached_subject(judge)) and not any(g.operation == "collect" for g in basis.goals):
        # 合写时引文覆盖主体。分写仍保留其独立位置，两者都已核过唯一归属，不能再要求复述全名。
        if predicate.mention.start == judge.focus.mention.start:
            words.remove(subject.mention)
        phrases.remove(subject)
    spans = [*words, predicate.mention] if predicate else list(words)
    if _uncovered(question, 0, len(question), spans, _JOIN):
        raise QuantityGap("unsupported")
    labels = {r: _labels(rows[r]) for h in used for r in (h.start, h.end)}
    for hop in used:
        labels.setdefault(hop.relation, set()).update(_roles(hop, rows))
    confirm = False
    for part in phrases:
        if part.role in ("reference", "focus"):
            continue
        if part.role == "condition" and part.candidates <= {judge.target} and (
            predicate and part.mention.start == predicate.mention.start
            or part.mention == judge.focus.mention and basis.version in FINISH_VERSIONS
        ):
            continue
        text = normalized(part.mention.text)
        if part.role == "time" and not part.candidates:
            if re.fullmatch(_NOW, text) or today and text in ("今天", "今日", "当日", "当天"):
                continue
            raise QuantityGap("invalid_time")
        if part.role not in ("subject", "condition") or not part.candidates <= labels.keys():
            raise QuantityGap("unsupported")
        matches = {ref for ref, names in labels.items() if text in names}
        if matches:
            if part.candidates and not part.candidates <= matches:
                raise QuantityGap("invalid_proposal")
        elif not predicate and part.role == "subject" and _simple(text) and len(part.candidates) == 1 and not any(
            text in _labels(row) for row in rows.values()
        ):
            confirm = True
        else:
            raise QuantityGap("unsupported")
    return confirm


def _party_name(owner: DefinitionRef, right: PathAccess | None, rows: dict) -> bool:
    """按同版的对象、属性与展示权核对人员或组织用途。没有声明时不能从名称或编号猜。"""
    obj = rows.get(owner, {})
    if (
        type(right) is not PathAccess or type(right.party_names) is not tuple or not right.party_names
        or type(right.display) is not tuple or owner.kind != "objectType" or obj.get("kind") != owner.kind
        or obj.get("version") != owner.version or obj.get("id") != owner.ref
    ):
        return False
    seen = set()
    for pair in right.party_names:
        if type(pair) is not tuple or len(pair) != 2:
            return False
        field, role = pair
        if (
            type(field) is not DefinitionRef or field.kind != "property" or field not in right.display
            or type(role) is not str or role not in ("person", "organization") or field in seen
        ):
            return False
        detail = rows.get(field, {})
        name = detail.get("name")
        if (
            detail.get("kind") != field.kind or detail.get("objectType") != owner.ref
            or field.ref.partition(".")[0] != owner.ref
            or detail.get("version") != field.version or detail.get("id") != field.ref
            or detail.get("baseType") != "string" or detail.get("role") != "name"
            or "unit" in detail or "unitProperty" in detail or type(name) is not str or not name.strip()
        ):
            return False
        seen.add(field)
    return True


def related_request(raw: str, hop: PathStep, rows: dict, right: PathAccess | None = None) -> bool:
    """点名的角色只核当前出站端。泛问“谁”须另有受信的人员或组织名称列，仍要确认角色。"""
    label = dict(directions(rows[hop.relation])).get(hop.direction)
    if not label:
        return False
    text = _ASK.sub("", normalized(raw)).strip().removeprefix("谁是")
    if text.count("谁") == 1:
        rest = text.replace("谁", "")
        return (not rest or _simple(rest)) and _party_name(hop.end, right, rows)
    role = normalized(label)
    return text == role or _simple(text) and len(text) >= 2 and text in role


def _followup_scope(
    basis: NameBasis, judge: ProposedGoal, collection: PathStep, inputs: dict[str, PathStep],
    reference: ProposedPhrase,
) -> tuple[ProposedGoal, ...]:
    """判断和同范围的命中集合可共同界定一次跟进。不能从并列集合中猜测次问的所指。"""
    members = [g for g in basis.goals if g.operation == "collect"]
    if len(members) > 1:
        return ()
    if not members:
        return (judge,)
    member, = members
    # 集合限于判断主体或声明的单值输入，且须与判断共用定位或判据。显式路线稍后逐跳复核。
    if (
        member.target == collection.start
        or member.target != collection.end and not any(h.end == member.target and h.single_valued for h in inputs.values())
        or not (reference in member.support and reference in judge.support or any(
            p.role == "condition" and p.mention == judge.focus.mention and p.candidates <= {judge.target}
            for p in member.support
        ))
    ):
        return ()
    return judge, member


class JudgmentRouteGap(QuantityGap):
    """已核准唯一判断输入，但提议绕经了另一条关系。只有这类选路错误可由模型改选。"""


def declared_successors(
    basis: NameBasis, question: str, rows: dict, edges: tuple[PathStep, ...],
) -> SuccessorGoals:
    """预览与执行共用当前目录的输入和角色。结果不证明业务日期、运行权限或实例覆盖。"""
    if (
        basis.version not in DISCOVERY_VERSIONS or basis.combine != "separate" or not valid_requests(basis)
        or any(g.claims or g.operation not in ("judge", "collect", "read", "unknown") for g in basis.goals)
    ):
        raise QuantityGap("unsupported")
    judge = _one([g for g in basis.goals if g.operation == "judge"])
    reference = _one(list({p for g in basis.goals for p in g.support if p.role == "reference"}))
    if judge.gap == "unsupported":
        raise QuantityGap("invalid_proposal")
    inputs, duration = _sources(judge, rows, edges)
    collection, inferred = _collection(basis, rows, edges, tuple(inputs.values()), judge, reference)
    core = {collection, *inputs.values()}
    types = {h.end for h in core}
    if not any(
        reference in goal.support and (
            goal is judge or goal.operation == "collect" and goal.target == collection.end
            and any(collection in path.steps for path in goal.paths)
        ) for goal in basis.goals
    ):
        raise QuantityGap("invalid_proposal")
    shared = _shared_selection(basis, question, judge, collection, inputs, rows)
    predicate = shared[0] if shared else None
    confirm = _judgment(judge, rows, collection, predicate) or bool(shared) or inferred or judge.gap != "none"
    primary = _followup_scope(basis, judge, collection, inputs, reference)
    extra, pending, gaps, purposes = [], [], [], {}
    off_route = set()
    for goal in basis.goals:
        raw, target = goal.focus.mention.text, goal.target
        text = _ASK.sub("", normalized(raw)).strip()
        if target is None:
            # 只给独立的关联提问建议可查端。含否定、计数、时间的未知所求不能据此触发旁支。
            if goal.paths or goal.gap == "none":
                raise QuantityGap("invalid_link")
            if re.search(r"排除|剔除|除外|以外|除了|去掉|不含|不计|仅限", text):
                raise QuantityGap("unsupported")
            # 优先使用已经点选的跟进。未解次问还得核实原话和唯一主旨，不能直接授予读取资格。
            if (goal.operation in ("collect", "unknown") and not goal.focus.candidates
                    and goal.gap in ("missing", "ambiguous")
                    and not (goal.intent == "detail" and (_MODIFIER.search(text) or any(c.isnumeric() for c in text)))
                    and (goal.intent in ("related", "detail") or not explicit_requests(basis))):
                pending.append(goal)
            elif purpose := inferred_purpose(basis, goal, primary):
                purposes[goal] = purpose
            else:
                gaps.append(raw)
            continue
        if target not in goal.focus.candidates:
            raise QuantityGap("invalid_proposal")
        terminal = collection.end if goal is judge else (
            target if goal.operation == "collect"
            else _one([r for r in rows if r.kind == "objectType" and r.ref == rows[target]["objectType"]])
        )
        if not goal.paths and terminal not in types:
            raise QuantityGap("invalid_link")
        roles = set()
        hops = hinted_steps(goal.paths, edges)
        if goal is judge:
            # 判断主体也可处在“短号端→主体→输入端”的中间。每步都必须是该规则的原始角色。
            off_route = set(hops) - core
            if off_route and basis.version != V38:
                raise QuantityGap("invalid_link")
            continue
        if any(path.start not in types or terminal not in (path.start, path.end) for path in goal.paths):
            raise QuantityGap("invalid_link")
        for hop in hops:
            if hop not in core:
                if hop.start not in types or hop.end != terminal or terminal in types:
                    raise QuantityGap("invalid_link")
                extra.append(hop)
            if hop.end == terminal:
                roles.update(_roles(hop, rows))
        # 共享判据已独立核实，集合仍须按它自己的名称和方向复核，不能把口语谓语混入对象名。
        if shared and goal.operation == "collect" and target == shared[1].end and (part := _SET_ASK.fullmatch(raw)):
            text = _ASK.sub("", normalized(part[2])).strip()
        if goal.gap == "unsupported" or not text:
            raise QuantityGap("unsupported")
        # 标量列的实际名称和授权需单独核实。不能拿一条关系的名字代替任一可展示字段。
        if goal.operation == "read" and text not in _labels(rows[target]):
            raise QuantityGap("unsupported")
        if text not in _labels(rows[target]) | roles:
            if shared and (len(text) < 2 or not any(text in name for name in _labels(rows[target]) | roles)):
                raise QuantityGap("unsupported")
            if not _simple(text) or any(text in _labels(row) for row in rows.values()):
                raise QuantityGap("unsupported")
            confirm = True
        if any(ref != target and ref.kind == target.kind and text in _labels(row) for ref, row in rows.items()):
            raise QuantityGap("clarify")
        confirm |= goal.gap != "none"
    # 方向明确仍要检查同一对类型之间的竞争。只写目标类别不能在两种不同角色之间代选。
    named = {normalized(p.mention.text) for p in basis.phrases}
    for hop in (collection, *extra):
        peers = [e for e in edges if e.start == hop.start and e.end == hop.end]
        if len(peers) > 1 and [p for p in peers if named & _roles(p, rows)] != [hop]:
            raise QuantityGap("clarify")
    if off_route:
        # 等目录内的真实竞争全部排除后才允许纠错。用户点名的角色不能随错误的路线一起撤销。
        if any(named & _roles(h, rows) for h in off_route):
            raise QuantityGap("invalid_link")
        raise JudgmentRouteGap("invalid_link")
    return SuccessorGoals(reference, judge, duration, collection, inputs, tuple(dict.fromkeys(extra)),
                          tuple(pending), tuple(gaps), confirm, shared, purposes)


def successor_goals(
    basis: NameBasis, question: str, rows: dict, edges: tuple[PathStep, ...], *, today: bool,
) -> SuccessorGoals:
    """执行前依本次业务日复核完整原话。预览通过不能替代范围和日期核验。"""
    plan = declared_successors(basis, question, rows, edges)
    used = {plan.collection, *plan.inputs.values(), *plan.extra}
    predicate = plan.shared[0] if plan.shared else None
    if _coverage(basis, question, rows, used, today, predicate, plan.judgment):
        return replace(plan, confirm=True)
    return plan
