"""在一次查看内重核共同上游、逐笔差额和快照。独立来源失效时只撤下依赖它的判断。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_urlsafe
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import ObjectType, reread_query
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .batch_reads import Location
from .composed_reads import compare_amounts
from .event_delivery import DeliveryAccess
from .filtered_property import _digest
from .gap_review import GapReport
from .historical_review import HistoricalReview
from .object_plan import ObjectPlan, ValuePolicy, moment
from .object_values import allowed, facts, global_target, selection
from .path_plan import PathPolicy
from .quantity_presentation import number
from .shared_scope import GroupCount
from .snapshot_time import SnapshotEvidence, bind_snapshot
from .verdict_review import VerdictVisit


@dataclass(frozen=True, repr=False)
class ComposedReport(GapReport):
    """仍由工作台的同一份底稿交付。目标编号稳定，引用随它实际支持的结论和来源变化。"""

    join: int
    resource: ObjectPlan
    proof: SnapshotEvidence | None
    value_gap: str | None
    expected: GroupCount | None
    resource_goal: str = field(default_factory=lambda: token_urlsafe(16))
    comparison_goal: str = field(default_factory=lambda: token_urlsafe(16))

    def _values(self, session, location, reread, current):
        """同次访问按原时间声明和原定范围核实快照，不允许把按任意键取得的子集当作可用上限。"""
        proof, plan = self.proof, self.resource
        if not proof or not current():
            return (), "unavailable"
        docs = session.details
        if any(d.ref not in docs for d in (plan.owner.detail, plan.owner.primary_key, plan.plant,
                                          plan.link.link, *selection(plan))):
            return (), "denied"
        owner = ObjectType(docs[plan.owner.detail.ref], docs[plan.owner.primary_key.ref])
        binding = bind_snapshot(
            session, proof.grant, owner, docs[plan.plant.ref], access=self.access,
            current=lambda a: proof.grant if a == self.access and current() else None,
        )
        start = proof.groups[0]
        if (
            not binding or start.keys or len(start.where) != 2
            or start.result.pages[0].data_snapshot != self.groups[0].result.pages[0].data_snapshot
            or tuple(d.ref for d in start.select) != tuple(dict.fromkeys(d.ref for d in (*selection(plan), binding.column)))
            or not binding.matches(proof, global_target=global_target(plan))
        ):
            return (), "changed"
        for group in proof.groups:
            if not current() or not reread(group):
                return (), "changed"
        try:
            verified = facts(plan, proof.groups)
        except QuantityGap as exc:
            return (), str(exc)
        # 两份查询的名称列是观察时点的同一列。只认实际共同键，名称相同不代表归属相同。
        expected = location.shared_target(self.join)
        matched = tuple(f for f in verified if f.row.upstream == expected)
        if not matched:
            return (), "different" if verified else "no_value"
        column = plan.upstream.column.ref.ref.partition(".")[2]
        expected_names = {location.related[self.join][pk][column] for pk in location.found}
        if expected_names != {f.row.name for f in matched}:
            return (), "conflict"
        return matched, None

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, policy: PathPolicy | None, values: ValuePolicy | None,
    ) -> dict | None:
        """一次定义复核和一次历史委托。共同定位失效时不读后继，只有资源失效时保留各笔独立差额。"""
        ids = (*self.ids, self.resource_goal, self.comparison_goal)
        if (
            not policy or access != self.access or not current() or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim and not any(claim.startswith(i + "_") for i in ids)
        ):
            return None
        plan, location = self.plan, Location(self.plan, self.intent)
        rights = self._rights(policy)
        if rights is None:
            return None
        changed = {r.ref for r, _ in plan.permissions} - rights.keys()

        def authorized():
            return current() and self._rights(policy) == rights

        def visible():
            return authorized() and allowed(self.resource, access, values)

        items, resources, missing, follow = (), (), self.value_gap, None
        # 主项、独立快照和后续跟进共用一个委托。额度不足时不拆开核对快照的取值与归属。
        groups = self.groups
        remaining = history.max_requests
        if type(remaining) is not int:
            return None
        remaining -= sum(1 + len(g.result.pages) for g in groups)
        if self.proof and not missing:
            cost = sum(1 + len(g.result.pages) for g in self.proof.groups)
            if not visible():
                missing = "denied"
            elif cost > remaining:
                missing = "budget"
            else:
                remaining -= cost

        def verify(session, declaration, issued=None):
            nonlocal items, resources, missing, follow
            done = False
            with history.delegate(access) as token:
                if type(token) is not str or not token:
                    return 0

                def reread(pages, *, linked):
                    if not authorized() or any(row["objectType"] in changed for row in pages.pages[0].row_scope):
                        return None
                    return reread_query(
                        pages, linked=linked, application=access.owner.application, url=history.url, token=token,
                        max_requests=1 + len(pages.pages), max_bytes=history.max_bytes, timeout=history.timeout,
                    )

                def checked(group):
                    pages = group.result
                    result = reread(pages, linked=group.around is not None)
                    return (
                        result and not result.stop and result.requests == 1 + len(pages.pages)
                        and result.request_ids == pages.request_ids and same_record(result.row_scope, pages.pages[-1].row_scope)
                    )

                for group in self.groups[:self.located]:
                    if not checked(group):
                        return 0
                    location.accept(group)
                if location.due or bool(location.found) != bool(self.record):
                    return 0
                if self.record:
                    owner = DefinitionRef(*plan.binding.rule.detail_link.target.detail.ref)
                    column = dict(plan.permissions)[owner].plant
                    partition = next((d for r, d in session.details.items() if DefinitionRef(*r) == column), None)
                    batch = self.record.review(
                        session, declaration, plant_scope=self.plant, partition=partition, reread=reread,
                    )
                    if tuple(row.key for row in batch.items) != tuple(location.found):
                        return 0
                    items = batch.items
                    if not missing and location.shared_target(self.join) is not None:
                        try:
                            resources, missing = self._values(session, location, checked, visible)
                        except (QuantityGap, AttributeError, KeyError, TypeError, ValueError):
                            # 快照缺页或关联原件损坏，只影响资源与对照，仍按已核主项复查跟进。
                            resources, missing = (), "changed"
                    follow = self._review_more(session, items, rights, reread, remaining, issued, location)
                done = True
            return int(done and authorized())

        ok = self.recheck(visit, history, authorized, groups, verify, query=plan.item.ref)
        if not authorized():
            return None
        goal = dict(goalId=self.goal, kind="fact", coverage="complete")
        result = dict(ref, readOnly=True, endReason="delivered", goals=[goal], claims=[])
        if not ok:
            goal.update(coverage="unknown", gap="无法复核这批记录的共同范围和归属，已撤下差额与数量对照。")
            result["endReason"] = "insufficient_evidence"
            return None if claim else result
        # 复用逐笔交付及其原有引用。新增判断的入口只在依赖仍有效时签发。
        single = claim and any(claim.startswith(i + "_") for i in self.ids)
        quantities = []
        detail = self._present(
            location, items, result, claim if single else None, rights, follow,
            dimension=self.expected.column if self.expected else None, quantities=quantities,
        )
        if single:
            return detail if authorized() else None
        if not visible():
            resources, missing = (), "denied"
        # 只有每笔都仍可指认且分组列本身获准，才从本次已复核的定位原件恢复分组依据。
        distinct = ()
        if self.expected and len(quantities) >= len(items):
            problem = "当前无权查看分组字段，无法核实比较范围。"
            if self.expected.column in rights[location.owner.name].display:
                distinct, problem = self.expected.check(location.found)
            if problem:
                result["goals"].insert(0, dict(
                    goalId=self.comparison_goal, kind="fact", coverage="unknown", gap=problem,
                ))
                distinct = ()
        answer = self._show(result, items, resources, missing, claim, distinct, quantities)
        return answer if authorized() and (not resources or visible()) else None

    def _show(self, result, items, resources, missing, claim, groups, original):
        """先列共同覆盖判断，再列实际原值和各笔计算。追溯用本次仍可见的来源与公式。"""
        plan = self.resource
        label = plan.label
        if self.expected and not groups and not resources:
            return None if claim else result
        if not resources:
            issues = {
                "empty": "没有符合条件的主体，未继续查快照。",
                "identity": "记录指向不同的关联对象，未按同一份资源比较。",
                "different": "快照与所问记录指向不同对象，同名不能合并。",
                "conflict": "同一关联对象的名称记录冲突，不能合并核对。",
                "no_value": f"快照范围内没有符合条件的{label}记录，不能按零计算。",
                "denied": "当前无权查看快照，无法核对能否覆盖差额。",
                "budget": "读取额度不足，无法核实完整快照和覆盖结果。",
                "missing_unit": "快照记录缺少单位，无法比较。",
                "values_distinction": "可见字段不足以区分快照记录，无法逐笔核实。",
            }
            gap = issues.get(missing, "无法核实快照的范围、归属或时点，已保留可核实的差额。")
            result["goals"].append(dict(goalId=self.resource_goal, kind="fact", coverage="unknown", gap=gap))
            return None if claim else result

        def publish(goal, text, sources, formula, dependencies=(), *, advice=""):
            # 辅助列只在某笔详情中变化时，旧对照也须失效。底层引用只参与校验，不写入业务文字。
            ident = goal + "_" + _digest([text, sources, formula, *dependencies])[:16]
            evidence = [dict(s, ref=f"{ident}_{i}") for i, s in enumerate(sources)]
            fact = dict(
                goalId=goal, kind="fact", claimId=ident, text=text, asOf=self.intent.as_of,
                role="primary" if goal == self.comparison_goal else "supporting",
                evidenceRefs=[s["ref"] for s in evidence],
            )
            if claim == ident:
                return dict(claimId=ident, items=evidence, formula=formula, limitations=[])
            result["claims"].insert(0, fact)
            if advice:
                # 独立显示建议，复用本次对照的原件。任一笔或快照撤回时旧建议随之失效。
                action = ident + "_" + _digest(advice)[:12]
                if claim == action:
                    return dict(claimId=action, items=evidence, formula=formula, limitations=[])
                result["claims"].append(dict(fact, kind="advice", claimId=action, text=advice))

        grant = self.proof.grant
        zone = ZoneInfo(self.zone)
        stamp = moment(grant.context[grant.snapshot_for(plan.owner.name).field], zone)
        owner = plan.owner.detail.definition["name"]
        target = plan.link.target.detail.definition["name"]
        subject = self.plan.binding.rule.subject.detail.definition["name"]
        via = self.plan.upstream[self.join].link.link.definition["name"]
        relation = plan.link.link.definition["name"]
        details = []
        result["endReason"] = "delivered"
        result["goals"].insert(0, dict(goalId=self.resource_goal, kind="fact", coverage="complete"))
        for fact in reversed(resources):
            amount = fact.value
            rendered = "为空" if amount.value is None else f"{number(amount.value)} {amount.unit}"
            # 同一上游在两侧都已核实。快照按自己的整组许可展示，不能借共用的筛选词披露完整上游名称。
            local = fact.labels[:-1]  # facts 最后一项是关联条件的实际名称。
            term = plan.upstream
            condition = f"{term.column.definition['name']}{'含' if term.contains else '为'}“{term.value}”"
            identity = "、".join(f"{k} {v}" for k, v in local)
            suffix = f"（{identity}）" if identity else ""
            text = f"{stamp} 的{owner}{suffix}，{label} {rendered}。"
            raw = "无" if amount.value is None else f"{amount.value} {amount.unit}"
            source = dict(
                label=owner, state="verified",
                coverage=f"{subject}经“{via}”、{owner}经“{relation}”指向同一{target}。",
                values=[dict(name=k, value=v) for k, v in (
                    *local, ("关联条件", condition), (plan.plant.definition["name"], self.intent.plant),
                    ("快照时点", stamp), ("关联核实时点", moment(grant.terms.as_of, zone)), (label, raw),
                )],
            )
            details.append(source)
            if proof := publish(self.resource_goal, text, [source], f"读取{owner}的{label}原值和同行单位。"):
                return proof

        if len(original) < len(items) or self.expected and not groups:
            # 快照原值仍有独立依据，但任何基于隐藏记录的对照都可能反推其数量。
            return None if claim else result
        comparison = compare_amounts(items, resources, label)
        goal = dict(goalId=self.comparison_goal, kind="fact", coverage="complete")
        result["goals"].insert(0, goal)
        if comparison.gap:
            goal.update(gap=comparison.gap, coverage="partial" if comparison.text else "unknown")
        if comparison.text:
            rendered = [dict(
                label="逐笔差额", state="verified", coverage=self.plan.scope,
                values=[dict(name="记录", value=c["text"]) for c in original],
            ), *details]
            dependencies = [c["claimId"] for c in original]
            text = comparison.text
            if groups:
                label = self.expected.label
                text += f"已按{label}核实 {len(groups)} 组。"
                rendered.insert(0, dict(
                    label="分组依据", state="verified", coverage=f"按{label}去重，符合所问的 {self.expected.expected} 组。",
                    values=[dict(name=label, value=v) for v in groups],
                ))
            if proof := publish(self.comparison_goal, text, rendered, comparison.formula, dependencies,
                                advice=comparison.advice):
                return proof
        return None if claim else result
