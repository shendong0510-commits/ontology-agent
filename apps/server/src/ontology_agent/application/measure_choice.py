"""用完整目录核对竞争解释。只有当前声明能证明不相容时，才排除一项候选。"""

from ontology_agent.adapters.platform import CatalogRef, MeasureItem
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .measure_goals import MeasureWords
from .measure_names import _upstream
from .proposed_scope import _labels
from .workspace_scope import ScopeGrant


def _column_comparison(where: object) -> bool:
    """现有三版核量声明都不接受属性间比较。只看合取下明确的比较，不从常量或未知运算推断。"""
    pending = [where]
    while pending:
        match pending.pop():
            case {"op": "and", "conditions": list(terms)}:
                pending.extend(terms)
            case {"op": "compare", "left": str(a), "right": str(b), "cmp": "eq" | "gt" | "gte" | "lt" | "lte"}:
                if a.strip() and b.strip():
                    return True
    return False


def excludes_missing(words: MeasureWords, item: MeasureItem) -> bool:
    """缺项本身不能证明唯一。仅排除同次目录已证明无法签发且与当前口径及结果不同名的查询。"""
    catalog = words.measures
    if catalog.state == "complete":
        return True
    if catalog.state != "missing" or not catalog.missing:
        return False
    spec = item.definition["measure"]
    names = _labels(words.rows[item.ref]) | _labels(spec) | {normalized(spec["baseline"]["differenceName"])}
    if balance := spec.get("balance"):
        names.add(normalized(balance["name"]))
    for ref in catalog.missing:
        row = words.rows[ref]
        # 登记查询只需选主键，核量列可能根本不在 select 中。
        if names & _labels(row) or not _column_comparison(row["request"]["objectSet"].get("where")):
            return False
    return True


def check_properties(
    rows: dict[CatalogRef, dict], alternatives: set[DefinitionRef], subject: str, upper: str, text_count: int,
    at: str, scope: ScopeGrant | None,
) -> None:
    """普通列可从本端筛选，也可能是满足条件的起点沿单值边读到的原值。这里只排除确定不相容的解释。"""
    types = {r.ref for r in rows if r.kind == "objectType"}
    columns = {DefinitionRef(*r): d for r, d in rows.items() if r.kind == "property"}
    if not alternatives <= columns.keys():
        raise QuantityGap("clarify")
    owners = {columns[r]["objectType"] for r in alternatives}
    if not owners <= types:
        raise QuantityGap("incomplete")
    # 已选主体或其限定端上的原值无需另一套筛选列就能查到，不能用同意核量消除这种竞争。
    if owners & {subject, upper}:
        raise QuantityGap("clarify")
    # 原值还可能在另一条单值关系的终点，起点才是筛选对象。只从完整目录按声明方向找可用端。
    links = {
        (source, target) for r, edge in rows.items() if r.kind == "linkType"
        for source in (edge["from"], edge["to"]) if (target := _upstream(edge, source))
    }
    origins = owners | {source for source, target in links if target in owners}
    for source in origins:
        reachable = {source, *(target for start, target in links if start == source)}
        if not reachable <= types:
            raise QuantityGap("incomplete")
        own = {r: d for r, d in columns.items() if d["objectType"] == source}
        # 普通列的可筛时刻不必是截止时间。量及同行单位允许读后核对，单位未知也不能据此排除。
        clocks = {r for r, d in own.items() if d["baseType"] == "timestamp" and d.get("filterable") is True}
        amount = any(d["baseType"] in ("decimal", "integer") and (
            "unit" in d or "unitProperty" in d or d.get("role") in ("quantity", "amount")
        ) for d in own.values())
        if not clocks or not amount:
            continue
        # 同一类型最多核准一个快照时刻。只有它精确占用全部可筛时间列时，才可能与业务钟点冲突。
        stamp = scope.snapshot_for(source) if scope else None
        if stamp and clocks == {stamp.property}:
            fixed = event_instant(scope.context.get(stamp.field))
            asked = event_instant(at)
            if fixed and asked and fixed <= event_instant(scope.terms.as_of) and fixed != asked:
                continue
        # 连同每条单值关联上的可筛文字计算上限。列数足够只表示仍有竞争，不授予这些列读取资格。
        possible = sum(
            d["objectType"] in reachable and d["baseType"] == "string"
            and (d.get("searchable") is True or d.get("filterable") is True)
            for d in columns.values()
        )
        if possible >= text_count:
            raise QuantityGap("clarify")
