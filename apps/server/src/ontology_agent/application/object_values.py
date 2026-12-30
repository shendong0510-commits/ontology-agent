"""从已核准的原页重建一组对象。逐键判断条件，不能靠删行或跨键求和填补缺口。"""

from dataclasses import dataclass

from ontology_agent.adapters.platform import DefinitionDetail
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .event_delivery import DeliveryAccess
from .measure_lookup import Candidate, _matches, key, matching, rows
from .object_plan import ObjectPlan, ValuePolicy
from .property_evidence import PropertyEvidence, verified_value


def allowed(plan: ObjectPlan, access: DeliveryAccess, policy: ValuePolicy | None) -> bool:
    """每次访问按当前授权检查同一批列，不把显示一个字段的许可借给另一列。"""
    return policy is not None and policy(access, DefinitionRef(*plan.owner.detail.ref)) == plan.permission


def global_target(plan: ObjectPlan) -> bool:
    return bool(plan.link and DefinitionRef(*plan.link.target.detail.ref) in plan.permission.global_targets)


def selection(plan: ObjectPlan) -> tuple[DefinitionDetail, ...]:
    """最小读取原值、同行单位、筛选列和获准区分列。快照绑定另加本次时间列。"""
    columns = (plan.attribute, plan.unit_property, plan.local.column if plan.local else None, *plan.display_columns)
    return tuple({d.ref: d for d in columns if d is not None}.values())


def candidates(plan: ObjectPlan, group: QueryGroup) -> dict[str | int, Candidate]:
    """本地不符可以排除，缺值须等关联限定核对后再判断。遇到重复键不能取第一笔。"""
    found, seen = {}, set()
    for row in rows(group):
        pk = key(plan.owner, row["key"])
        if pk in seen:
            raise QuantityGap("values_incomplete")
        seen.add(pk)
        props = row["properties"]
        match = _matches(plan.local, props)
        if match is not False:
            found[pk] = Candidate(pk, props, match is True)
    return found


@dataclass(frozen=True, repr=False)
class ObjectFact:
    """同一键上已验证的原值、单位和获准区分信息。平台标题和内部标识不能替代展示授权。"""

    row: Candidate
    labels: tuple[tuple[str, str], ...]
    value: PropertyEvidence


def facts(plan: ObjectPlan, groups: tuple[QueryGroup, ...]) -> tuple[ObjectFact, ...]:
    """首读和历史复核共用。按原组核实入选与排除，不以每条断言自己的一行证明集合完整。"""
    found = candidates(plan, groups[0])
    related = groups[1] if len(groups) == 2 else None
    if bool(plan.link and found) != bool(related):
        raise QuantityGap("values_link")
    if related and (
        related.around != plan.link or tuple(found) != related.keys or related.select != (plan.upstream.column,)
    ):
        raise QuantityGap("values_link")
    selected = matching(plan.upstream, found, related)
    result, seen = [], set()
    for row in selected.values():
        labels = {}
        for column in (*plan.display_columns, *((plan.local.column,) if plan.local else ())):
            raw = row.properties[column.ref.ref.partition(".")[2]]
            if raw is not None and str(raw).strip():
                labels[column.ref] = (column.definition["name"], str(raw))
        if plan.upstream:
            labels[plan.upstream.column.ref] = (plan.upstream.column.definition["name"], row.name)
        identity = tuple(labels.values())
        if identity in seen:
            raise QuantityGap("values_distinction")
        seen.add(identity)
        proof = verified_value(plan, row.properties, ())
        if proof.reason not in ("verified", "null"):
            raise QuantityGap(proof.reason)
        result.append(ObjectFact(row, identity, proof))
    return tuple(result)
