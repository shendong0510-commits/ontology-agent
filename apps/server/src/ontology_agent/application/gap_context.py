"""按本次可用的定义和展示许可，给未指定方向的跟进找出可核实的状态、事件和组织。"""

from collections import defaultdict
from collections.abc import Set
from dataclasses import dataclass
from typing import Literal

from ontology_agent.agent.grounding import link_ends
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .batch_plan import _Catalog
from .event_delivery import DeliveryAccess
from .goal_intake import _primary
from .local_goals import PathStep
from .path_names import directions
from .path_plan import PathAccess, PathPolicy
from .successor_goals import _party_name, directed_steps
from .successor_plan import _time_role
from .workspace_scope import ScopeGrant

type ContextKind = Literal["state", "event", "organization", "name", "resource"]
_TIMES = {"state": ("plannedTime", "forecast"), "event": ("actualTime",)}


@dataclass(frozen=True, repr=False)
class ContextStep:
    """只保留待核准的定义引用。主键用于核归属，不能据此取得展示权。"""

    kind: ContextKind
    hop: PathStep
    columns: tuple[DefinitionRef, ...]
    key: DefinitionRef
    label: str
    clocks: tuple[tuple[DefinitionRef, str], ...]


def _candidate(kind: ContextKind, fields: dict, right: PathAccess | None) -> bool:
    """先按目录和用途找竞争关系。另一终点的列不可展示，不等于它没有同样的业务角色。"""
    if kind == "organization":
        roles = getattr(right, "party_names", ())
        wanted = ("organization",)
    else:
        if not any(row.get("role") == "status" for row in fields.values()):
            return False
        wanted = _TIMES[kind]
        if any(row.get("role") in wanted for row in fields.values()):
            return True
        roles = getattr(right, "time_roles", ())
    return type(roles) is tuple and any(
        type(pair) is tuple and len(pair) == 2 and type(pair[0]) is DefinitionRef
        and pair[0] in fields and pair[1] in wanted for pair in roles
    )


def _readable(row: dict) -> bool:
    name = row.get("name")
    return type(name) is str and bool(name) and name.isprintable() and name == name.strip()


def _identifies(ref: DefinitionRef, row: dict, key: DefinitionRef, units: set) -> bool:
    """只带获准的业务编号和普通区分字段。未声明为编号的主键、同行单位不能当成标识。"""
    if not _readable(row) or ref.ref in units or "unit" in row or "unitProperty" in row:
        return False
    if row.get("role") == "code":
        return row["baseType"] in ("string", "integer")
    return ref != key and row["baseType"] == "string" and row.get("role") in (None, "identifier")


def _approve(
    kind: ContextKind, hop: PathStep, rows: dict, fields: dict, right: PathAccess | None, scope: ScopeGrant | None,
) -> ContextStep | None:
    """分别核分区、出站名、当前版本和读取列。调用方仍须用同次签发的详情复核查询。"""
    owner = hop.end
    link = rows[hop.relation]
    label = dict(directions(link))[hop.direction]
    key = _primary(rows[owner], {r.ref: r for r in fields})
    if (
        not label or not link_ends(link, hop.start.ref, owner.ref, None)
        or link.get("cardinality") not in ("one-to-one", "one-to-many")
        or not key or fields[key].get("baseType") not in ("string", "integer")
        or not _readable(rows[owner]) or scope and not scope.ordinary(owner.ref)
        or type(right) is not PathAccess or type(right.global_rows) is not bool
        or type(right.display) is not tuple or len(set(right.display)) != len(right.display)
        or any(c not in fields for c in right.display)
        or right.plant is not None and (right.global_rows or fields[right.plant].get("baseType") != "string")
    ):
        return None

    clocks = ()
    if kind == "organization":
        if not _party_name(owner, right, rows):
            return None
        columns = tuple(c for c, role in right.party_names if role == "organization")
        if len(columns) != 1 or key in columns:
            return None
    else:
        statuses = [c for c, row in fields.items() if row.get("role") == "status"]
        if len(statuses) != 1 or statuses[0] not in right.display or key in statuses:
            return None
        status, = statuses
        uses = _TIMES[kind]
        declared = dict(right.time_roles)
        clocks = tuple(
            (c, _time_role(c, right, rows)) for c in right.display
            if fields[c]["baseType"] == "timestamp" and fields[c].get("role", declared.get(c)) in uses
        )
        # 同角色的多列保留各自的业务名称，不按顺序认定哪一个时刻更有代表性。
        if not clocks or len({normalized(fields[c]["name"]) for c, _ in clocks}) != len(clocks):
            return None
        required = {status, *(c for c, _ in clocks)}
        units = {row.get("unitProperty") for row in fields.values()}
        columns = tuple(c for c in right.display if c in required or _identifies(c, fields[c], key, units))
        if fields[status]["baseType"] not in ("string", "boolean"):
            return None
    if any(not _readable(fields[c]) or "unit" in fields[c] or "unitProperty" in fields[c] for c in columns):
        return None
    return ContextStep(kind, hop, columns, key, label, clocks)


def discover_context(
    catalog: _Catalog, parent: DefinitionRef, excluded: Set[DefinitionRef],
    policy: PathPolicy, access: DeliveryAccess, scope: ScopeGrant | None,
) -> tuple[ContextStep, ...]:
    """从已声明上级至多走两跳。第一层需唯一，事件和组织各自核权，任一缺证不撤掉其他支路。"""
    if not policy or scope and not scope.ordinary(parent.ref):
        return ()
    edges = directed_steps(catalog.rows)
    columns = defaultdict(dict)
    for ref, row in catalog.columns.items():
        owner = row.get("objectType")
        if ref.ref.partition(".")[0] == owner and row.get("version") == ref.version:
            columns[owner][ref] = row
    visited = {*excluded, parent}

    def choose(start: DefinitionRef, kind: ContextKind) -> ContextStep | None:
        choices = []
        for hop in edges:
            if hop.start != start or hop.end in visited or kind != "event" and not hop.single_valued:
                continue
            right = policy(access, hop.end)
            fields = columns[hop.end.ref]
            if _candidate(kind, fields, right):
                choices.append((hop, fields, right))
        if len(choices) != 1:
            return None
        hop, fields, right = choices[0]
        try:
            return _approve(kind, hop, catalog.rows, fields, right, scope)
        except (AttributeError, KeyError, TypeError, ValueError):
            # 旧版许可、未核实的属性或不完整的关系只使这项附加读取失效。
            return None

    state = choose(parent, "state")
    if not state:
        return ()
    visited.add(state.hop.end)
    event = choose(state.hop.end, "event")
    organization = choose(state.hop.end, "organization")
    return tuple(step for step in (state, event, organization) if step is not None)
