"""按当前编号、字段和分区展示权复核短号的整组历史页，不对其他记录重新发起查询。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_urlsafe
from zoneinfo import ZoneInfo

from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import event_instant

from .anchored_quantity import QueryGroup
from .event_delivery import DeliveryAccess
from .group_review import GroupReport, reread_groups
from .historical_review import HistoricalReview
from .object_plan import moment
from .path_plan import PathPolicy
from .property_delivery import _value
from .property_evidence import PropertyEvidence
from .published_event import EventIntent
from .scoped_value import ScopedValue, scoped_fact
from .verdict_review import VerdictVisit


@dataclass(frozen=True, repr=False)
class ScopedValueReport(GroupReport):
    """一次短号核实只交付一个结果。未命中也必须能按原范围、完整原页和当前许可复核。"""

    plan: ScopedValue
    intent: EventIntent
    group: QueryGroup
    fact: tuple[str, PropertyEvidence] | None
    reason: str = field(default="delivered", init=False)
    identifier: str = field(default_factory=lambda: token_urlsafe(16))

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, policy: PathPolicy | None,
    ) -> dict | None:
        """查看结论和单项依据共用重核。任何一页失效都可能改变短号的唯一性。"""
        plan = self.plan
        if (
            access != self.access or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim is not None and claim != self.identifier
        ):
            return None

        def allowed():
            return current() and policy is not None and all(policy(access, r) == p for r, p in plan.permissions)

        def verified(_session):
            return reread_groups((self.group,), history, access, allowed) and same_record(
                self.fact, scoped_fact(plan, self.intent, self.group),
            )

        valid = self.recheck(visit, history, allowed, (self.group,), verified)
        if not allowed():
            return None
        goal = dict(goalId=self.goal, kind="fact", coverage="complete")
        report = {**ref, "readOnly": True, "endReason": "delivered", "goals": [goal], "claims": []}
        if not valid:
            goal.update(coverage="unknown", gap="无法复核短号在原范围内是否唯一，已隐藏原结论。")
            report["endReason"] = "insufficient_evidence"
            return None if claim else report
        title = plan.owner.detail.definition["name"]
        label = plan.select[0].definition["name"]
        day, plant = plan.where
        values = [(c.property.definition["name"], c.value) for c in plan.where]
        values.append(("短号", plan.reference))
        if self.fact:
            code, proof = self.fact
            value = _value(proof.value)
            if proof.value is not None and plan.attribute.definition["baseType"] == "timestamp":
                value = moment(proof.value, ZoneInfo(self.zone))
            if proof.unit and proof.value is not None:
                value += " " + proof.unit
            text = f"{title} {code} 的{plan.label}为 {value}。"
            values.extend(((label, code), (plan.label, value)))
        else:
            text = f"{day.value}，{plant.property.definition['name']} {plant.value} 内没有短号为 {plan.reference} 的{title}。"
        origin = self.identifier + "_0"
        if claim is None:
            report["claims"].append(dict(goalId=self.goal, kind="fact", claimId=self.identifier,
                                         asOf=self.intent.as_of, text=text, evidenceRefs=[origin]))
            return report
        pages = self.group.result.pages
        through = min((p.freshness[0]["coveredThrough"] for p in pages), key=event_instant)
        coverage = f"数据截至 {moment(through, ZoneInfo(self.zone))}。"
        formula = f"按“{plan.separator}”分隔{label}，比对最后一段。" + ("仅一笔匹配。" if self.fact else "没有匹配项。")
        item = dict(ref=origin, state="verified", label=title, coverage=coverage,
                    values=[dict(name=k, value=v) for k, v in values])
        return dict(claimId=claim, items=[item], formula=formula, limitations=[])
