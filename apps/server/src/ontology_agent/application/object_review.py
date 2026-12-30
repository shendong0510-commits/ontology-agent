"""一条业务键一条原值结论。共用的筛选、关联和时点须在每次查看时整组复核。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import ObjectType
from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import event_instant

from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .group_review import GroupReport
from .historical_review import HistoricalReview
from .object_plan import ObjectPlan, ValuePolicy, moment
from .object_values import ObjectFact, allowed, facts, global_target, selection
from .property_delivery import _answer_value, _value
from .snapshot_time import SnapshotEvidence, bind_snapshot
from .verdict_review import VerdictVisit


@dataclass(frozen=True, repr=False)
class ObjectReport(GroupReport):
    """空集只签发一个集合范围内的未命中说明，不能推导任一笔记录的值为零。"""

    plan: ObjectPlan
    proof: SnapshotEvidence
    items: tuple[ObjectFact, ...]
    ids: tuple[str, ...]
    reason: str = field(default="delivered", init=False)

    def permits(self, policy: ValuePolicy | None) -> bool:
        return allowed(self.plan, self.access, policy)

    def _verify(self, session: FirstLookup, history: HistoricalReview, current: Callable[[], bool]) -> int:
        """重开访问只签发一次定义和历史委托。按当前许可重绑原声明，不查询新的业务数据。"""
        proof, plan = self.proof, self.plan
        docs = session.details
        owner = ObjectType(docs[plan.owner.detail.ref], docs[plan.owner.primary_key.ref])
        binding = bind_snapshot(
            session, proof.grant, owner, docs[plan.plant.ref], access=self.access,
            current=lambda access: proof.grant if access == self.access and current() else None,
        )
        if not binding:
            return 0
        start = proof.groups[0]
        required = tuple(dict.fromkeys(d.ref for d in (*selection(plan), binding.column)))
        if start.keys or len(start.where) != 2 or tuple(d.ref for d in start.select) != required:
            return 0
        if not binding.reread(proof, history, global_target=global_target(plan)):
            return 0
        return int(same_record(self.items, facts(plan, proof.groups)))

    def _clock(self, raw: str) -> str:
        """统一按业务时区呈现，保留原始精度。北京时区由工作台统一标注。"""
        return moment(raw, ZoneInfo(self.zone))

    def _coverage(self, name: str) -> str:
        """逐页核查通过后取本类型共同覆盖下界。保留原始时点，避免按显示钟点判同。"""
        stamps = (
            w["coveredThrough"] for group in self.proof.groups for page in group.result.pages
            for w in page.freshness if w["objectType"] == name
        )
        return min(stamps, key=event_instant)

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool],
    ) -> dict | None:
        """快照和详情核对同一份证据。即使只看一笔，另一笔未决也会影响这一组的完整性。"""
        if (
            access != self.access or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim is not None and claim not in self.ids
        ):
            return None
        verified = self.recheck(
            visit, history, current, self.proof.groups, lambda session: self._verify(session, history, current),
        )
        if not current():
            return None
        goal = dict(goalId=self.goal, kind="fact", coverage="complete")
        report = {**ref, "readOnly": True, "endReason": "delivered", "goals": [goal], "claims": []}
        if not verified:
            report["endReason"] = "insufficient_evidence"
            goal.update(coverage="unknown", gap="暂时无法复核整组记录的范围、关联或时点，已隐藏原结论。")
            return None if claim else report

        plan, grant = self.plan, self.proof.grant
        observed = grant.terms.as_of
        stamp = grant.context[grant.snapshot_for(plan.owner.name).field]
        subject = plan.owner.detail.definition["name"]
        if claim is not None:
            fact = self.items[self.ids.index(claim)] if self.items else None
            return self._detail(claim, fact, stamp)

        # 固定分区保留在依据中。快照与关联记录的时间用途不同，观察时刻由工作台按 asOf 标注。
        scope = f"快照 {self._clock(stamp)}"
        if len(self.proof.groups) == 2 and event_instant(stamp) != event_instant(observed):
            scope += f"，{plan.upstream.column.definition['name']}取自观察时点的记录"
        scope += "。" + (plan.limitation or "")
        common = []
        if len(self.items) > 1:
            common = [pair for pair in self.items[0].labels if all(pair in item.labels for item in self.items)]
            context = "，".join(f"{name} {value}" for name, value in common)
            suffix = f"（{context}）" if context else ""
            goal["summary"] = f"查到 {len(self.items)} 笔{subject}{suffix}。{scope}"
        for identifier, item in zip(self.ids, self.items or (None,), strict=True):
            if item is not None:
                identity = "，".join(f"{k} {v}" for k, v in item.labels if (k, v) not in common)
                # 单笔先报所求值。逐笔对照时保留每条记录的小数位，空值不能补成零。
                if item.value.value is None:
                    answer = f"{plan.label}为空"
                else:
                    value = _answer_value(item.value) if len(self.items) == 1 else _value(item.value.value)
                    answer = f"{plan.label} {value}"
                    if item.value.unit:
                        answer += " " + item.value.unit
                if len(self.items) == 1:
                    source = f"{subject}（{identity}）" if identity else subject
                    text = f"{answer}，来自{source}。"
                else:
                    text = f"{identity or subject}，{answer}。"
            else:
                text = f"没有符合条件的{subject}记录。"
            report["claims"].append(dict(
                goalId=self.goal, kind="fact", claimId=identifier, asOf=observed,
                text=text if "summary" in goal else text + scope,
                evidenceRefs=[f"{identifier}_{i}" for i in range(len(self.proof.groups))],
            ))
        return report

    def _detail(self, claim: str, fact: ObjectFact | None, stamp: str) -> dict:
        """只列出已审定的业务列。空集可展示排除依据，不泄露被排除行的原值。"""
        plan, grant = self.plan, self.proof.grant
        title = plan.owner.detail.definition["name"]
        # 面板顶部已有本项观察时点。起点取值按独立的业务快照，恰好同刻时仍须列出。
        rows = [(plan.plant.definition["name"], grant.terms.plant), ("业务快照", self._clock(stamp))]
        # 筛选条件解释本次查了什么。即使起点为空、无需读取关联页，也要保留原定的关联条件。
        for label, term in (("筛选条件", plan.local), ("关联筛选条件", plan.upstream)):
            if term:
                op = "包含" if term.contains else "等于"
                rows.append((label, f"{term.column.definition['name']}{op}“{term.value}”"))
        if fact:
            rows.extend(fact.labels)
            rows.append((plan.label, _value(fact.value.value)))
            if fact.value.unit:
                rows.append(("单位", fact.value.unit))
        origin = "已逐笔核实筛选条件。" if fact else "没有记录满足所有条件。"
        covered = self._coverage(plan.owner.name)
        origin += ("记录已覆盖至快照时刻。" if event_instant(covered) == event_instant(stamp)
                   else f"记录覆盖至 {self._clock(covered)}。")
        items = [dict(
            ref=f"{claim}_0", state="verified", label=title, coverage=origin,
            values=[dict(name=key, value=value) for key, value in rows],
        )]
        if len(self.proof.groups) == 2:
            target = plan.link.target
            name = target.detail.definition["name"]
            values = [dict(name="关联", value=f"{title} → {name}")]
            if fact:
                values.append(dict(name=plan.upstream.column.definition["name"], value=fact.row.name))
            covered = self._coverage(target.name)
            # 关联记录用观察时点核实，不能套用起点的快照或水位。
            through = "该时点" if event_instant(covered) == event_instant(grant.terms.as_of) else f" {self._clock(covered)}"
            items.append(dict(
                ref=f"{claim}_1", state="verified", label=name, values=values,
                coverage=f"已按观察时点核实唯一关联，记录覆盖至{through}。",
            ))
        formula = f"按筛选条件逐笔读取“{plan.label}”原值，未跨记录合计。" if fact else (
            "逐笔核对筛选条件，未找到符合条件的记录，无法据此推断原值为零。"
        )
        return dict(claimId=claim, items=items, formula=formula, limitations=[plan.limitation] if plan.limitation else [])
