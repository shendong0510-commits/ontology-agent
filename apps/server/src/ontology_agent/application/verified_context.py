"""沿已核记录补充可读参照。名称和快照都保留各自的业务出处与展示条件。"""

from dataclasses import dataclass
from decimal import Decimal

from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .fact_paths import directed_steps
from .goal_intake import _primary
from .local_goals import PathStep
from .measure_names import _text_column
from .path_names import directions
from .path_plan import PathAccess, PathPolicy
from .workspace_scope import ScopeGrant


@dataclass(frozen=True, repr=False)
class ContextName:
    """仅把本次已核实且可读的名称和关系交给展示层。"""

    label: str
    relation: str
    values: tuple[tuple[str, str], ...]


@dataclass(frozen=True, repr=False)
class ContextResource:
    """一条快照只对应一份数量，成员键只用于关联需要共同核对的主项。"""

    members: tuple[str | int, ...]
    label: str
    quantity: str
    amount: Decimal
    unit: str
    at: str
    relation: str
    values: tuple[tuple[str, str], ...]


def reference_name(
    start: DefinitionRef, rows: dict[DefinitionRef, dict], policy: PathPolicy, access: DeliveryAccess,
    scope: ScopeGrant | None, *, exclude: set[DefinitionRef],
) -> tuple[PathStep, DefinitionRef] | None:
    """只补查唯一单值的全局参照。人员与组织的名称按专门角色核实，不能替代普通参照。"""
    own = policy(access, start) if policy else None
    if type(own) is not PathAccess or any(rows.get(c, {}).get("role") == "name" for c in own.display):
        return None
    choices = []
    for hop in directed_steps(rows):
        if hop.start != start or hop.end in exclude or not hop.single_valued:
            continue
        right = policy(access, hop.end)
        if (
            type(right) is not PathAccess or right.global_rows is not True or right.plant or right.party_names
            or scope and not scope.ordinary(hop.end.ref)
        ):
            continue
        fields = {r.ref: r for r, row in rows.items() if r.kind == "property" and row.get("objectType") == hop.end.ref}
        key = _primary(rows[hop.end], fields)
        for ref in fields.values():
            if ref != key and _text_column(rows[ref], upstream=True):
                choices.append((hop, ref, right))
    if len(choices) != 1:
        return None
    hop, ref, right = choices[0]
    if (
        type(right.display) is not tuple or ref not in right.display
        or any(r not in rows or rows[r].get("objectType") != hop.end.ref for r in right.display)
        or not dict(directions(rows[hop.relation])).get(hop.direction)
        or "unit" in rows[ref] or "unitProperty" in rows[ref] or not rows[ref].get("name")
    ):
        return None
    return hop, ref
