"""工作台核量交付。每次查看都重新核实名词、口径与原件，明细失效时最多保留独立成立的基准。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_urlsafe
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ontology_agent.domain.anchored_quantity import OneOf, Ordered, Positive
from ontology_agent.domain.quantities import AtOrBefore

from .anchored_quantity import AnchoredEvidence, QueryGroup
from .event_delivery import DeliveryAccess
from .historical_review import HistoricalReview
from .group_review import GroupReport, reread_groups
from .measure_lookup import Candidate
from .object_plan import moment
from .quantity_presentation import number, subtotal
from .verdict_review import VerdictVisit

if TYPE_CHECKING:
    from .measure_plan import MeasurePlan


def _id() -> str:
    return token_urlsafe(16)


def _display(value) -> str:
    if value is None:
        return "无"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _checks(checks, labels: dict) -> str:
    """显示每一项实际比较与成立情况。不从单笔未计入推断业务原因。"""
    result = []
    for term, passed in checks:
        if isinstance(term, Ordered):
            text = f"{labels[term.before]}不晚于{labels[term.after]}"
        elif isinstance(term, AtOrBefore):
            text = f"{labels[term.field]}非空且不晚于观察时点"
        elif isinstance(term, Positive):
            text = f"{labels[term.field]}大于零"
        elif isinstance(term, OneOf):
            allowed = "或".join(f"“{value}”" for value in term.values)
            text = f"{labels[term.field]}须为{allowed}"
        else:
            text = f"{labels[term.field]}等于“{_display(term.value)}”"
        result.append(text + ("（符合）" if passed else "（不符合）"))
    return "，".join(result)


@dataclass(frozen=True, repr=False)
class MeasureReport(GroupReport):
    """保存本次实际页组和核算事实。正式标识和请求原件不进入浏览器。"""

    plan: MeasurePlan
    selected: Candidate
    groups: dict[str, QueryGroup]
    evidence: AnchoredEvidence
    reason: str = field(default="delivered", init=False)
    base_id: str = field(default_factory=_id)
    total_id: str = field(default_factory=_id)

    def _checked(self, visit: VerdictVisit, history: HistoricalReview, current: Callable[[], bool]) -> str | None:
        """原定位、上游及按键主体都通过时，后续明细失效仍可保留独立基准。"""
        groups = tuple(self.groups.values())
        count = self.recheck(visit, history, current, groups, lambda _: reread_groups(groups, history, self.access, current))
        if count == len(groups):
            return "complete"
        return "baseline" if "subject" in tuple(self.groups)[:count] else None

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool],
    ) -> dict | None:
        """每条断言只挂实际依据。页面刷新和直接打开详情走相同检查，不缓存上次委托。"""
        if (
            self.access != access or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim not in (None, self.base_id, self.total_id)
        ):
            return None
        state = self._checked(visit, history, current)
        if not current():
            return None
        goal = {"goalId": self.goal, "kind": "fact", "coverage": "unknown"}
        report = {**ref, "readOnly": True, "endReason": "insufficient_evidence", "goals": [goal], "claims": []}
        if not state:
            goal["gap"] = "暂时无法复核原口径或定位依据，已隐藏原数量。"
            return None if claim else report
        plan, evidence = self.plan, self.evidence
        if claim is not None:
            if claim == self.total_id and state != "complete":
                return None
            return self._detail(claim)

        def fact(identifier, text, count):
            # 保留原有引用顺序。合计是所问的判断，独立基准在合计撤下时仍可查看。
            report["claims"].append({
                "goalId": self.goal, "kind": "fact", "claimId": identifier, "asOf": evidence.as_of, "text": text,
                "evidenceRefs": [f"{identifier}_{i}" for i in range(count)],
                **({"role": "primary"} if identifier == self.total_id else {}),
            })

        name = plan.rule.subject.detail.definition["name"]
        limits = [f"{c.property.definition['name']} {moment(c.value, ZoneInfo(self.zone))}" for c in plan.where]
        if plan.local:
            column = plan.local.column
            limits.append(f"{column.definition['name']} {self.selected.properties[column.ref.ref.partition('.')[2]]}")
        if plan.upstream:
            limits.append(f"{plan.upstream.column.definition['name']} {self.selected.name}")
        base = f"{number(evidence.baseline)} {evidence.baseline_unit}"
        # 基准有独立依据。明细失效时，仍要让用户知道这笔基准对应的范围和条件。
        subject = f"{name} {self.selected.key}"
        baseline_name = plan.rule.baseline.definition["name"]
        baseline = f"{subject} 的{baseline_name}为 {base}。"
        scope = f"厂区 {evidence.plant_scope.plant}，" + "，".join(limits) + "。"
        fact(self.base_id, baseline + scope, 1 + int(bool(plan.link)))
        goal.update(coverage="partial", gap=f"无法复核明细或关联记录，暂不能确认{plan.label}。")
        if state == "complete":
            goal.pop("gap")
            goal["coverage"] = "complete"
            report["endReason"] = "delivered"
            total = f"{subject} 的{plan.label}为 {number(evidence.total)} {evidence.unit}。"
            if evidence.difference is not None:
                total += f"差额（{baseline_name}减{plan.label}）为 {number(evidence.difference)} {evidence.unit}。"
            fact(self.total_id, total, 1 + int(bool(plan.link)) + len(evidence.decisions))
        return report

    def _detail(self, claim: str) -> dict:
        """按主体、上游、逐笔明细及父记录展示原值与核算条件。只列参与此次核实的列。"""
        plan, evidence = self.plan, self.evidence
        items = []
        result = {"claimId": claim, "items": items, "limitations": []}

        def add(title, coverage, values):
            items.append({
                "ref": f"{claim}_{len(items)}", "state": "verified", "label": title, "coverage": coverage,
                "values": [{"name": name, "value": _display(v)} for name, v in values],
            })

        def labels(columns):
            return {d.ref.ref.partition(".")[2]: d.definition["name"] for d in columns}

        subject = plan.rule.subject.detail.definition["name"]
        values = [(label, self.selected.properties[k]) for k, label in labels(plan.lookup_select).items()]
        # 基准和合计的 asOf 都直接取自这份底稿。这里只列业务日期和实际参与定位的列。
        add(f"{subject} {self.selected.key}", "已按全部条件核实唯一一笔记录。", [
            ("业务日", plan.day), ("厂区", evidence.plant_scope.plant), *values,
        ])
        if plan.link:
            title = plan.link.target.detail.definition["name"]
            add(f"{title} {self.selected.upstream}", "已核实唯一对应的记录。", [
                ("关联", f"{subject} {self.selected.key} → {title} {self.selected.upstream}"),
                (plan.upstream.column.definition["name"], self.selected.name),
            ])
        if claim == self.base_id:
            result["formula"] = f"取这条记录的{plan.rule.baseline.definition['name']}和计量单位。"
            return result
        columns, parent = labels(plan.detail_select), labels(plan.parent_select)
        amount = plan.rule.amount.ref.ref.partition(".")[2]
        terms = []
        for decision in evidence.decisions:
            row, upper = decision.row, decision.parent
            checks = _checks(decision.checks, columns)
            data = [(columns[k], v) for k, v in row.properties]
            if upper:
                title = plan.rule.parent_link.target.detail.definition["name"]
                data.append(("关联上级", f"{title} {upper.key}"))
                data.extend((f"{title} · {parent[k]}", v) for k, v in upper.properties)
                checks = "，".join(filter(None, (checks, _checks(decision.parent_checks, parent))))
            if decision.included:
                terms.append(str(dict(row.properties)[amount]))
            detail = plan.rule.detail_link.target.detail.definition["name"]
            add(f"{detail} {row.key} · {'计入' if decision.included else '未计入'}", checks, data)
        # 只压缩算式中的数值，逐笔来源保留原始小数位。没有计入项时仍要说明计零依据。
        calculation = subtotal(terms, evidence.total, evidence.unit)
        how = "（按口径计零）" if not terms else ""
        result["formula"] = f"按明细编号去重。{plan.label} {calculation}{how}。"
        if evidence.difference is not None:
            baseline = plan.rule.baseline.definition["name"]
            result["formula"] += (
                f"{baseline}减{plan.label}，{number(evidence.baseline)} − {number(evidence.total)}"
                f" = {number(evidence.difference)} {evidence.unit}。"
            )
        return result
