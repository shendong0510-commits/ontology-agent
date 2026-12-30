"""从一项未决的数量关系还原可供确认的读法。原提议和用户报数不能签发定位条件。"""

from dataclasses import replace

from ontology_agent.adapters.platform import MeasureItem
from ontology_agent.agent.grounding import connects
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .local_goals import ProposedGoal, ProposedPath
from .local_names import MeasureResultRef
from .measure_names import _text_column
from .proposed_scope import ProposedPhrase, _labels
from .shared_scope import upper_path


def pending_claim(goals: tuple[ProposedGoal, ...]) -> bool:
    """只允许一项明确点到差额结果的未决操作进入确认核验。缺少依据和多解不走此路。"""
    return (
        len(goals) == 1 and (goal := goals[0]).operation == "unknown"
        and goal.target is None and goal.gap == "unsupported"
        and any(isinstance(r, MeasureResultRef) and r.part == "difference" for p in goal.claims for r in p.candidates)
    )


def _paths(goal, rows, item, spec) -> tuple[ProposedPath, ...] | None:
    """原方向由提议解引用时核准。只能沿同一条关系反查限定端，明细边只证明扣减项归属。"""
    subject, detail = spec["subject"], item.definition["objectType"]
    # 小表可能省略另一条同端点关系。明细边不进入上游查找，须在此单独检查完整目录。
    related = [
        ref.ref for ref, row in rows.items()
        if ref.kind == "linkType" and connects(row, subject, detail) is not False
    ]
    if related != [spec["subjectLink"]]:
        return None
    paths = []
    for path in goal.paths:
        if len(path.steps) != 1:
            return None
        hop, = path.steps
        if hop.relation.ref == spec["subjectLink"]:
            if (hop.start.ref, hop.direction, hop.end.ref) != (subject, "forward", detail):
                return None
        else:
            path = upper_path(path, subject, rows)
            if not path:
                return None
        paths.append(path)
    return tuple(paths)


def type_overlap(text: str, rows) -> bool:
    """核对规范化的原词是否也可能在说类型。只看模型小表会漏掉同名定义。"""
    return any(
        text in label or label in text
        for ref, row in rows.items() if ref.kind == "objectType" for label in _labels(row)
    )


def upper_name(
    phrase: ProposedPhrase, upper: set[DefinitionRef], rows: dict[DefinitionRef, dict], *, by_scope: bool = False,
) -> bool:
    """按唯一的名称列核实原词。缺少候选时，调用方须另核已选路径及另一端的短号归属。"""
    if not (phrase.candidates or by_scope) or type_overlap(normalized(phrase.mention.text), rows):
        return False
    for owner in upper:
        if owner.kind != "objectType" or owner not in rows:
            continue
        names = [
            ref for ref, row in rows.items() if ref.kind == "property"
            and row["objectType"] == owner.ref and _text_column(row, upstream=True)
        ]
        if len(names) == 1 and phrase.candidates <= {owner, names[0]}:
            return True
    return False


def claim_terms(
    goal: ProposedGoal, items: tuple[MeasureItem, ...],
) -> tuple[ProposedGoal, MeasureItem] | None:
    """只核报数、差额与扣减在声明中的对应。原路径留给未决提议或显式配对各自核实。"""
    claims = {p.role: p for p in goal.claims}
    if len(goal.claims) != 2 or claims.keys() != {"condition", "quantity"}:
        return None
    difference, amount = claims["condition"], claims["quantity"]
    if len(difference.candidates) != 1 or len(goal.focus.candidates) != 1:
        return None
    result, = difference.candidates
    component, = goal.focus.candidates
    if (
        not isinstance(result, MeasureResultRef) or result.part != "difference"
        or not amount.candidates <= {result}
        or not isinstance(component, DefinitionRef) or component.kind != "property"
    ):
        return None

    # 口语差量可同时指向多份基准。只有原话明确点名不同的结果时，才能排除同主体、同扣减的另一份口径。
    matches = []
    for item in items:
        spec = item.definition["measure"]
        if component.ref in spec.get("balance", {}).get("deductions", ()):
            matches.append(item)
    item = next((i for i in matches if DefinitionRef(*i.ref) == result.query), None)
    if not item:
        return None
    spec = item.definition["measure"]
    if spec["baseline"]["differenceName"] != result.label:
        return None
    for other in matches:
        alt = other.definition["measure"]
        if other is not item and alt["subject"] == spec["subject"] and (
            normalized(difference.mention.text) != normalized(result.label)
            or normalized(alt["baseline"]["differenceName"]) == normalized(result.label)
        ):
            return None

    # 只在临时读法中调换所求与待核陈述。差额用已发布结果，量值原封不动，扣减仍须证实全称。
    word = goal.focus.mention
    if word.text.endswith(("?", "？")):
        word = replace(word, text=word.text[:-1])
    deduction = replace(goal.focus, role="condition", mention=word)
    return ProposedGoal(
        replace(difference, role="focus"), goal.support, "measure", result, None, "none",
        goal.paths, (amount, deduction),
    ), item


def claim_reading(
    goal: ProposedGoal, rows: dict[DefinitionRef, dict], items: tuple[MeasureItem, ...],
) -> ProposedGoal | None:
    """未决提议本身不含已绑定的主量，须从原有路径核准限定端后才能交回定位层。"""
    match = claim_terms(goal, items)
    if not match:
        return None
    reading, item = match
    paths = _paths(goal, rows, item, item.definition["measure"])
    if paths is None:
        return None
    upper = {p.end for p in paths if p.end.ref != item.definition["objectType"]}
    types = {s for ref, row in rows.items() if ref.kind == "objectType" for s in _labels(row)}
    support = []
    for phrase in goal.support:
        text = normalized(phrase.mention.text)
        if phrase.role == "subject" and text not in types:
            # “类型”原词也可能是某个实例的称呼。提议只确定了端点，列和值的可用性仍按完整目录核对。
            if not upper_name(phrase, upper, rows):
                return None
            phrase = replace(phrase, role="reference")
        support.append(phrase)

    return replace(reading, support=tuple(support), paths=paths)
