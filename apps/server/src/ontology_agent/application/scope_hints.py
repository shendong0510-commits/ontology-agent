"""用当前目录和原话核实范围提示。只整理本次解释，不改变模型回包和取数资格。"""

import re
from dataclasses import replace

from ontology_agent.adapters.models.protocol import DECLARED_VERSIONS
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .inline_goals import _occurrence, locate_quote
from .measure_names import _text_column
from .proposed_scope import _MODIFIER, _labels


def _subject(part, question, names, version, types):
    """只拆开与对象连写的集合问词。简称须在完整可见目录中唯一，不能从提议的小表判定。"""
    from .shared_scope import _COUNT
    from .successor_goals import _SET_ASK

    if part["role"] != "subject" or not (match := _SET_ASK.fullmatch(part["text"])) or match[1]:
        return part
    original = locate_quote(question, part["text"], part["occurrence"], version)
    if not original or not (match := _SET_ASK.fullmatch(original.text)):
        return part
    text = match[2].lstrip()
    name = normalized(text)
    if not name or _COUNT.match(name) or _MODIFIER.search(name):
        return part
    exact = any(name in labels for labels in types)

    def matches(labels):
        return name in labels if exact else len(name) >= 2 and any(name in label for label in labels)

    if (sum(map(matches, types)) != 1 or any(normalized(original.text) in labels for labels in types)
            or not exact and not part["candidates"]
            or any(not 1 <= n <= len(names) or names[n - 1]["kind"] != "objectType"
                   or not matches(_labels(names[n - 1])) for n in part["candidates"])):
        return part
    word = Mention(original.start + len(original.text) - len(text), text)
    occurrence = _occurrence(question, word)
    if locate_quote(question, text, occurrence, version) != word:
        return part
    return dict(part, text=text, occurrence=occurrence)


def classification_scope(question, word, neighbor, owner, visible, *, column_only=False):
    """按完整目录和连续原文核实一处分类。保留原间隔，不把独立问句或时间当作名称。"""
    from .followup_purpose import _purpose
    from .gap_plan import _ACTION, _JOIN
    from .object_plan import _ASK, classification_value

    left, right = sorted((word, neighbor), key=lambda w: w.start)
    # 词内的日历单位按下方完整值核对。单独留有空格的单位不能跨词借用后一个字。
    joined_unit = word.text in ("年", "月", "周", "日") and left.start + len(left.text) == right.start
    if (_purpose(word.text) or _ACTION.fullmatch(word.text) or _JOIN.fullmatch(word.text)
            or _ASK.search(word.text) or _MODIFIER.fullmatch(word.text) and not joined_unit):
        return None
    columns = [r for r, row in visible.items() if r.kind == "property" and row["objectType"] == owner.ref
               and _text_column(row, upstream=False)]
    if len(columns) != 1:
        return None
    column, = columns
    try:
        return classification_value(question, left, right, visible, column,
                                    bound=neighbor if column_only else None), column
    except QuantityGap:
        return None


def classification_hint(goals, question, names, version, visible, *, correcting=False):
    """同位自指的未解项只可能补充紧邻的分类值。只给类型时保留纠错要求，不能据此选列。"""
    if version not in DECLARED_VERSIONS or not visible or len(goals) != 2:
        return None
    by_op = {g["operation"]: g for g in goals}
    if by_op.keys() != {"read", "unknown"}:
        return None
    main, other = by_op["read"], by_op["unknown"]
    terms = [p for p in main["support"] if p["role"] == "condition"]
    if (other["gap"] != "missing" or other["paths"] or other["claims"] or main["claims"]
            or len(other["support"]) != 1 or len(terms) != 1):
        return None
    loose, bound = other["support"][0], terms[0]

    def locate(part):
        return locate_quote(question, part["text"], part["occurrence"], version)

    word, neighbor = locate(loose), locate(bound)
    if (loose["role"] != "condition" or loose["candidates"] or not word or not neighbor
            or word != locate(other["focus"])):
        return None
    owner = names[main["target"] - 1].get("owner")
    if not owner or not 1 <= owner <= len(names):
        return None
    # 先核完整可见目录。小表只表明提议指向哪一端，不能用它排除未入表的另一个分类列。
    owners = [r for r, row in visible.items() if r.kind == "objectType" and _labels(row) == _labels(names[owner - 1])]
    if len(owners) != 1:
        return None
    scope = classification_scope(question, word, neighbor, owners[0], visible)
    if not scope:
        return None
    value, column = scope
    hints = set(bound["candidates"])
    # 列和它的属主是一个线索。第二列、另一端类型或空候选不能据此归并。
    if not (correcting and hints == {owner}):
        fields = hints - {owner}
        if len(fields) != 1 or not 1 <= (hint := fields.pop()) <= len(names):
            return None
        candidate = names[hint - 1]
        if (candidate["kind"] != "property" or candidate.get("owner") != owner
                or _labels(candidate) != _labels(visible[column])):
            return None
    return dict(main, support=[*main["support"], loose]), value, column, owners[0]


def align_scope(batch, goals, question, names, version, visible):
    """首问与纠正共用。合并显式跟进的同位副本时，只重排依赖下标，主项号仍取自原菜单。"""
    from .followup_purpose import _purpose

    if visible:
        types = [_labels(row) for ref, row in visible.items() if ref.kind == "objectType"]
        for goal in goals:
            goal["support"] = [_subject(p, question, names, version, types) for p in goal["support"]]
    dependencies = batch.get("dependencies", ())
    if not dependencies and batch["combine"] == "separate":
        if hint := classification_hint(goals, question, names, version, visible):
            return [hint[0]]
    if not dependencies or batch["combine"] != "separate":
        return goals
    linked = {i for i, _, _ in dependencies}
    primary = [g for i, g in enumerate(goals) if i not in linked and g["operation"] not in ("unknown", "collect")]
    if len(primary) != 1:
        return goals
    main, = primary

    def locate(part):
        return locate_quote(question, part["text"], part["occurrence"], version)

    def repeated(part):
        word = locate(part)
        return word and any(p["role"] == part["role"] and word == locate(p)
                            and set(part["candidates"]) <= set(p["candidates"]) for p in main["support"])

    # 有独立范围的次问仍是另一项要求。只复用跟进目的核验，绝不从未解项补出新依赖。
    remove = set()
    for i, goal in enumerate(goals):
        if (i in linked or goal["operation"] != "unknown" or goal["gap"] != "missing" or goal["paths"]
                or goal["claims"] or not all(repeated(p) for p in goal["support"])):
            continue
        focus = locate(goal["focus"])
        if not focus or not (purpose := _purpose(focus.text)):
            continue
        same = [(kind, source) for j, kind, source in dependencies if locate(goals[j]["focus"]) == focus]
        if same == [(purpose, main["target"])]:
            remove.add(i)
    if not remove:
        return goals
    kept = [i for i in range(len(goals)) if i not in remove]
    batch["dependencies"] = tuple((kept.index(i), kind, source) for i, kind, source in dependencies)
    return [goals[i] for i in kept]


def scoped_reference(question, phrases, goals, visible):
    """普通条件必须明指唯一的范围编号声明或其编号列。显式筛选值、其他编号与陈述保留原用途。"""
    from .filtered_goal import _EQUAL

    # 与发现端一致，只处理混合短号。原始数字、量值和时间不能因列提示而变成编号。
    codes = list(re.finditer(r"(?<![a-zA-Z0-9])[a-zA-Z]+[0-9][a-zA-Z0-9]*", question))
    if len(codes) != 1 or any(p.role == "reference" for p in phrases):
        return phrases
    match, = codes
    word = Mention(match.start(), match.group())
    supports = {n for g in goals for n in g["support"]}
    options = [n for n in supports if (p := phrases[n - 1]).mention == word and p.role == "condition" and p.candidates]
    if len(options) != 1 or any(word == phrases[n - 1].mention for g in goals for n in g["claims"]):
        return phrases
    index = options[0] - 1
    term = phrases[index]
    types = {DefinitionRef(*r): row for r, row in visible.items() if r.kind == "objectType"}
    columns = {DefinitionRef(*r): row for r, row in visible.items() if r.kind == "property"}
    scoped = {r for r, row in types.items() if "scopedIdentifier" in row}
    # 另一项独立问题即使提到同一类型，也不能替这处条件确定主体。
    shared = [g for g in goals if index + 1 in g["support"]]
    mentions = [phrases[n - 1] for g in shared for n in g["support"] if phrases[n - 1].role == "subject"]
    subjects = {normalized(p.mention.text) for p in mentions}
    named = {r for r, row in types.items() if subjects & _labels(row)}
    owners = named & scoped if named else scoped
    if len(owners) != 1:
        return phrases
    owner, = owners
    spec = types[owner]["scopedIdentifier"]
    if not isinstance(spec, dict) or not valid_segment(question, word, spec.get("separator")):
        return phrases
    fields = [r for r, row in columns.items() if r.ref == spec.get("code") and row.get("objectType") == owner.ref
              and row.get("role") == "code" and row.get("baseType") == "string"]
    if len(fields) != 1 or not term.candidates <= {owner, *fields}:
        return phrases
    # 只有类型提示时，原值或核量也可能按同类型的普通文本列筛选。判断起点另有关系与角色核实。
    if (term.candidates == {owner} and owner not in named and not any(p.candidates == {owner} for p in mentions)
            and any(g["operation"] in ("read", "measure") for g in shared)
            and any(r not in fields and row.get("objectType") == owner.ref
                    and (_text_column(row, upstream=False) or _text_column(row, upstream=True))
                    for r, row in columns.items())):
        return phrases
    # 先看原文是否已指明另一个可筛列。只给类型号不能把同名的别类对象排除掉。
    left = normalized(question[:word.start])
    if (_EQUAL.search(left) or any(normalized(word.text) in _labels(row) for row in visible.values())
            or any(subjects & _labels(types[r]) & _labels(types[owner]) for r in named - {owner})
            or any(left.endswith(tuple(_labels(row))) for r, row in columns.items() if r not in fields
                   and (row.get("filterable") or row.get("searchable")))):
        return phrases
    return (*phrases[:index], replace(term, role="reference"), *phrases[index + 1:])
