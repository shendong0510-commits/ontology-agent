"""逐笔展示比较的依据。按当前许可回看原页，某一分支失效时只保留仍有完整来源的核对。"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .event_delivery import DeliveryAccess
from .filtered_property import _digest
from .group_review import GroupReport, reviewed_groups
from .historical_review import HistoricalReview
from .measure_lookup import key
from .object_plan import moment
from .path_comparison import Key, PathIndex, Prefix, _prefix, combined
from .path_plan import PathAccess, PathPlan, PathPolicy, follows_proposal
from .path_presentation import EventLine, distinct_labels, missing_sources, source_gaps, summary
from .property_delivery import _value
from .published_event import EventIntent
from .verdict_review import VerdictVisit


def _fields(plan: PathPlan, row: dict, rights: dict, *, populated: bool = False) -> list[tuple[str, str]]:
    """业务列只取本次和原始展示许可的交集。内部主键、平台标题、原始来源编号不作默认区分字段。"""
    name = row["objectType"]
    fields = []
    for doc in plan.columns[name]:
        if doc == plan.actual or DefinitionRef(*doc.ref) not in rights[name].display:
            continue
        value = row["properties"][doc.ref.ref.partition(".")[2]]
        # 详情可以说明原值为空，空白本身无法区分主体。
        if not populated or value is not None and str(value).strip():
            fields.append((doc.definition["name"], _value(value)))
    return fields


def _linked_names(index: PathIndex, path: Prefix, rights: dict, verified: set[int]) -> dict[Key, str]:
    """按已核首跳找可见名称。同一对象可反复出现，不同对象重名时不能借内部键补名。"""
    subject = index.steps[path].target
    position = index.at.get(path)
    if subject.name not in rights or position not in verified:
        return {}
    fields, keys = {}, {}
    for origin, row in index.maps[position].items():
        if row is None:
            continue
        target = keys[origin] = key(subject, row["key"])
        fields[target] = _fields(index.plan, row, rights, populated=True)
    titles = distinct_labels(fields)
    return {origin: titles[target] for origin, target in keys.items()}


def _common_bridge(plan: PathPlan) -> Prefix | None:
    """从事件出发时，只有每项都经同一条、同一方向的首跳才能补充共同归属。"""
    if plan.subject or len(plan.pairs) < 2:
        return None
    common = None
    for pair in plan.pairs:
        direct, via = sorted((pair.left, pair.right), key=lambda route: len(route.steps))
        if len(direct.steps) != 1 or len(via.steps) != 2:
            return None
        path = _prefix(via)[:1]
        if common and path != common:
            return None
        common = path
    return common


def _lines(
    index: PathIndex, subjects: dict[Key, str], rights: dict, verified: set[int], zone: ZoneInfo,
) -> dict[Key, EventLine]:
    """能凭主体指认唯一事件时，把事件编号留在依据里。同一主体有多笔才补上事件识别信息。"""
    plan = index.plan
    clock = plan.actual.definition["name"]
    stamps, fields = {}, defaultdict(dict)
    for origin, row in index.maps[0].items():
        at = moment(row["properties"][plan.actual.ref.ref.partition(".")[2]], zone)
        stamps[origin] = at
        fields[subjects.get(origin)][origin] = [*_fields(plan, row, rights, populated=True), (clock, at)]
    events = {k: v for group in fields.values() for k, v in distinct_labels(group).items()}
    bridge = _common_bridge(plan)
    linked = _linked_names(index, bridge, rights, verified) if bridge else {}
    lines = {}
    for origin, at in stamps.items():
        subject, event = subjects.get(origin), events[origin]
        title = f"{plan.label} {event or '无法区分'}"
        if subject:
            title = subject if len(fields[subject]) == 1 else f"{subject}（{title}）"
        elif plan.subject:
            name = plan.subject.detail.definition["name"]
            owner = f"{name}无法区分" if subject is not None else "归属尚未核实"
            title = f"{owner}，{title}"
        identified = bool(event and (not plan.subject or subject))
        pairs = index.compare(origin, verified)
        # 归属仅帮助辨认这笔事件，不参与分组、区分或计数。缺项时仍按原事件交付可核结论。
        if identified and (name := linked.get(origin)) and all(change is not None for _, _, change in pairs):
            title += f"（{index.steps[bridge].target.detail.definition['name']} {name}）"
        lines[origin] = EventLine(title, at, identified, pairs)
    return lines


@dataclass(frozen=True, repr=False)
class PathReport(GroupReport):
    """保留原始清单和按起点登记的变化结果。每次查看只创建一个定义访问和一次历史委托。"""

    plan: PathPlan
    intent: EventIntent
    groups: tuple[QueryGroup, ...]
    ids: tuple[str, ...]
    outcomes: tuple
    reason: str = field(default="delivered", init=False)

    def _rights(self, policy: PathPolicy) -> dict[str, PathAccess]:
        """分区和行权不可换用。可单独收回展示列，不能因新获许可而增补原来未批准的列。"""
        rights = {}
        for ref, prior in self.plan.permissions:
            fresh = policy(self.access, ref)
            if (
                type(fresh) is PathAccess and fresh.plant == prior.plant and fresh.global_rows is prior.global_rows
                and type(fresh.display) is tuple
            ):
                display = tuple(col for col in prior.display if col in fresh.display)
                rights[ref.ref] = PathAccess(prior.plant, display, prior.global_rows)
        return rights

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, policy: PathPolicy | None,
    ) -> dict | None:
        """原件失效不能以新查询替换。共享依赖复核一次，部分可用时按每个来源重新合并判断。"""
        if (
            not policy or access != self.access or not current() or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim is not None and not any(claim.startswith(i + "_") for i in self.ids)
        ):
            return None
        rights = self._rights(policy)
        if self.plan.owner.name not in rights:
            return None

        def authorized():
            return current() and self._rights(policy) == rights

        index = PathIndex(self.plan, self.intent)
        verified = set()

        def eligible(position: int, checked: set[int]) -> bool:
            if not position:
                return True
            group = self.groups[position]
            return group.around.target.name in rights and any(
                number == position and index.at[prefix[:-1]] in checked
                for prefix, number in index.at.items()
            )

        def verify(session):
            # 从头核对请求形状和每步来源，不把已保存的布尔值当成证据。
            if not follows_proposal(self.plan, session):
                return 0
            for group in self.groups:
                index.accept(group)
            if not same_record(index.outcomes(), self.outcomes):
                return 0
            verified.update(reviewed_groups(self.groups, history, access, authorized, eligible=eligible))
            return int(0 in verified)

        approved = self.recheck(visit, history, authorized, self.groups, verify)
        goal = dict(goalId=self.goal, kind="fact", coverage="complete")
        result = {**ref, "readOnly": True, "endReason": "delivered", "goals": [goal], "claims": []}
        if not authorized():
            return None
        if not approved:
            goal.update(coverage="unknown", gap="无法复核原记录和查询范围，已撤回原判断。")
            result["endReason"] = "insufficient_evidence"
            return None if claim else result
        subjects = {}
        if self.plan.subject:
            path = next(p for p, step in index.steps.items() if len(p) == 1 and step.target == self.plan.subject)
            subjects = _linked_names(index, path, rights, verified)
        if index.maps[0] and self.plan.subject and not subjects:
            reason = "无权查看" if self.plan.subject.name not in rights else "无法核实"
            goal.update(coverage="unknown", gap=f"{reason}这些事件的主体归属，暂不能判断变化。")
            result["endReason"] = "insufficient_evidence"
            return None if claim else result
        plan = self.plan
        zone = ZoneInfo(self.zone)
        lines = _lines(index, subjects, rights, verified, zone)
        names = [
            pair.label if all(step.target.name in rights for route in (pair.left, pair.right)
                              for step in route.steps) else ""
            for pair in plan.pairs
        ]
        events = list(lines.values())
        gaps = source_gaps(plan, names, events)
        if lines and not any(v is not None for line in lines.values() for v in line.changes):
            # 空桥或公共来源被撤回后，即使还能列出起点也不能交付任何比较结论。
            goal.update(coverage="unknown", gap="".join(gaps) + "无法判断变化。")
            result["endReason"] = "insufficient_evidence"
            return None if claim else result
        if any(not line.identified for line in lines.values()):
            label = plan.label
            if plan.subject and not all(subjects.get(k) for k in lines):
                label = plan.subject.detail.definition["name"]
            gaps.append(f"可见信息不足以区分部分{label}记录。")
        if gaps:
            goal.update(coverage="partial", gap="".join(gaps))
        plant, start, _ = plan.where
        clock = plan.actual.definition["name"]
        scope = f"{plant.property.definition['name']} {self.intent.plant}，{clock} {moment(start.value, zone)} 至观察时点。"
        if lines:
            goal["summary"] = summary(plan.label, names, plan.combine, events) + scope

        # 展示分组不改变引用与原事件的对应。详情也使用整批复核后的区分字段。
        for i, (origin, row) in enumerate(index.maps[0].items() or [(None, None)]):
            record, detail = self._record(i, row, lines.get(origin), rights, names, scope)
            if claim == record["claimId"]:
                return detail if authorized() else None
            result["claims"].append(record)
        result["claims"].sort(key=lambda record: ("primary", "unresolved", "supporting").index(record["role"]))
        return None if claim or not authorized() else result

    def _record(
        self, number: int, row: dict | None, line: EventLine | None, rights: dict, names: list[str], scope: str,
    ) -> tuple[dict, dict]:
        """业务层只说同一记录两路所指是否不同。附带状态与判断依据分开，缺项不解释为不存在。"""
        plan = self.plan
        zone = ZoneInfo(self.zone)
        observed = self.intent.as_of
        plant, start, _ = plan.where
        interval = f"{moment(start.value, zone)} 至 {moment(observed, zone)}"
        clock = plan.actual.definition["name"]
        fields = [(plant.property.definition["name"], self.intent.plant), ("核对范围", interval)]
        items = {}
        group = line.role(plan.combine) if line else "primary"

        def add(pos, label, values, coverage):
            if pos not in items:
                items[pos] = dict(state="verified", label=label, coverage=coverage,
                                  values=[dict(name=k, value=v) for k, v in values])

        def finish(text, formula):
            # 某项或附带列撤回后，原整条结论的详情引用不能改指剩下的另一份依据。
            identity = self.ids[number] + "_" + _digest([text, group, list(items.values()), formula])[:16]
            sources = [dict(item, ref=f"{identity}_{i}") for i, item in enumerate(items.values())]
            record = dict(goalId=self.goal, kind="fact", claimId=identity, text=text, asOf=observed, role=group,
                          evidenceRefs=[s["ref"] for s in sources])
            detail = dict(claimId=identity, items=sources, formula=formula, limitations=[])
            return record, detail

        if line is None:
            add(0, plan.label, fields, f"按{clock}核对，未查到符合条件的记录。")
            return finish(f"没有符合条件的{plan.label}记录。{scope}", f"范围内没有{plan.label}记录，无法比较变化。")

        labels = _fields(plan, row, rights)
        add(0, plan.label, fields + [(clock, line.occurred), *labels], "已核实分区、实际发生时刻和观察截止。")
        evidence = []
        for pair, (left, right, change), name in zip(plan.pairs, line.pairs, names, strict=True):
            if not name:
                evidence.append("该项的关联记录当前无权查看。")
                continue
            if change is None:
                missing = "、".join(missing_sources(pair, left, right))
                evidence.append(f"“{missing}”未核实，无法判断{name}是否变化。")
            else:
                evidence.append(f"“{pair.left.label}”与“{pair.right.label}”指向{'不同' if change else '同一'}{name}。")
            for route, path in ((pair.left, left), (pair.right, right)):
                for depth, (pos, target) in enumerate(path.sources):
                    step = route.steps[depth]
                    owner = self.groups[pos].start
                    relation = f"{owner.detail.definition['name']} → {step.target.detail.definition['name']}"
                    data = [("关联", relation)]
                    if target is None:
                        coverage = "未能核实对应的关联记录。"
                    else:
                        extra = _fields(plan, target, rights)
                        data.extend(extra)
                        coverage = "已核实唯一对应的记录。"
                    label = route.label if depth + 1 == len(route.steps) else step.target.detail.definition["name"]
                    add(pos, label, data, coverage)

        decision = combined(line.changes, plan.combine)
        decision_text = ""
        if plan.combine != "separate":
            mode = "任一项变化" if plan.combine == "any" else "全部变化"
            if decision is None:
                decision_text = f"“{mode}”尚不能确定。"
            else:
                decision_text = f"{'符合' if decision else '不符合'}“{mode}”。"
        text = line.statement(names, plan.combine, decision_text)
        formula = f"按同一笔{plan.label}两端的记录标识比较。" + "".join(evidence) + decision_text
        return finish(text, formula)
