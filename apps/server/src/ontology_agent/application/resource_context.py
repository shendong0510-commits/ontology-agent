"""把多笔正差额的实际共同参照接到一份带时点的快照。只核实逐行原值，不分配数量。"""

from collections import defaultdict
from dataclasses import dataclass

from ontology_agent.agent.evidence.anchored_quantity import QuantityGap, baseline
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .fact_paths import directed_steps
from .gap_context import ContextStep
from .goal_intake import _primary
from .object_plan import ValueAccess
from .path_names import directions, single_valued
from .verified_context import ContextName, ContextResource


@dataclass(frozen=True, repr=False)
class Resource:
    """只为已选中的参照审批一条补查。快照分区、时间与上游名称的观察时刻独立核验。"""

    role: ContextStep
    permission: ValueAccess
    amount: DefinitionRef
    unit: DefinitionRef | None
    stamp: DefinitionRef
    at: str


def resource_for(catalog, reference, scope, policy, access) -> Resource | None:
    """先找快照和量的竞争，再查权限。单笔快照必须只属于一个参照，不能重复归到两个键。"""
    if not policy or not scope or not scope.snapshots:
        return None
    rows = catalog.rows
    choices = [h for h in directed_steps(rows) if h.start == reference and scope.snapshot_for(h.end.ref)]
    if len(choices) != 1:
        return None
    hop, = choices
    edge = rows[hop.relation]
    label = dict(directions(edge))[hop.direction]
    reverse = "reverse" if hop.direction == "forward" else "forward"
    if not label or not single_valued(edge, reverse):
        return None
    owner = hop.end
    fields = {r.ref: r for r, row in catalog.columns.items() if row["objectType"] == owner.ref}
    amounts = [r for r in fields.values() if rows[r].get("role") in ("quantity", "amount")]
    key = _primary(rows[owner], fields)
    stamp = scope.snapshot_for(owner.ref)
    if len(amounts) != 1 or not key or stamp.property not in fields.values():
        return None
    amount, = amounts
    unit = fields.get(rows[amount].get("unitProperty"))
    grant = policy(access, owner)
    if (
        type(grant) is not ValueAccess or type(grant.display) is not tuple or type(grant.global_targets) is not tuple
        or reference not in grant.global_targets or any(c not in fields.values() for c in (grant.plant, *grant.display))
        or rows[grant.plant]["baseType"] != "string" or rows[stamp.property]["baseType"] != "timestamp"
        or not (unit or rows[amount].get("unit"))
    ):
        return None
    columns = tuple(dict.fromkeys(c for c in (amount, unit, *grant.display, grant.plant, stamp.property) if c))
    if any(not rows[c].get("name") for c in columns):
        return None
    role = ContextStep("resource", hop, columns, key, label, ())
    return Resource(role, grant, amount, unit, stamp.property, scope.context[stamp.field])


def references(read, items, facts):
    """交付名称按主体键索引。只有指向同一个实际键且单位相同的多笔差额才产生补查请求。"""
    field, = read.columns
    column = field.ref.ref.partition(".")[2]
    names, members = {}, defaultdict(list)
    for key, item in items.items():
        hits = facts.get(key)
        if not hits or len(hits) != 1:
            continue
        (pk, props), = hits.items()
        text = props[column]
        if type(text) is str and text.strip() and text.isprintable():
            names[key] = ContextName(text, read.role.label, ((field.definition["name"], text),))
            members[pk, item.unit].append(key)
    return names, {k: tuple(keys) for k, keys in members.items() if len(keys) > 1}


def located_names(location, index, items):
    """定位时若已查同一条边、同一名称列，沿用原键和原页，不再申请一次读取。"""
    return {key: {location.target_keys[index][key]: location.related[index][key]} for key in items}


def resources(plan: Resource, read, facts, members, names, plant):
    """核对每一行的分区、时点和同行单位。空回执不能证明余额为零，同键也不能重复计量。"""
    docs = {DefinitionRef(*d.ref): d.definition for d in read.columns}
    amount = docs[plan.amount]
    seen, result, gaps = set(), [], []
    for pk, records in facts.items():
        for key, row in records.items():
            values = {r: row[r.ref.partition(".")[2]] for r in docs}
            if key in seen or values[plan.permission.plant] != plant:
                raise QuantityGap("conflict")
            seen.add(key)
            if event_instant(values[plan.stamp]) != event_instant(plan.at):
                raise QuantityGap("snapshot_time")
            unit = values[plan.unit] if plan.unit else amount["unit"]
            keys = members.get((pk, unit))
            if not keys:
                if any(k == pk for k, _ in members):
                    gaps.append(f"{amount['name']}的单位与差额不一致。")
                continue
            raw = baseline(values[plan.amount], unit).baseline
            if raw is None:
                gaps.append(f"未记录可核实的{amount['name']}。")
                continue
            labels = tuple(
                (docs[r]["name"], str(values[r])) for r in plan.permission.display
                if r not in (plan.amount, plan.unit, plan.permission.plant, plan.stamp)
                and values[r] is not None and str(values[r]).strip()
            )
            name = names[keys[0]]
            label = " · ".join(v for _, v in labels) or read.link.target.detail.definition["name"]
            result.append(ContextResource(
                keys, label, amount["name"], raw, unit, plan.at, name.relation + "、" + read.role.label,
                (*name.values, *labels),
            ))
    if any(pk not in facts for pk, _ in members):
        gaps.append(f"未查到对应的{amount['name']}快照。")
    return tuple(result), tuple(dict.fromkeys(gaps))
