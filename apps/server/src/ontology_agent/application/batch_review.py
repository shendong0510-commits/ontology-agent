"""同一批主体逐笔核算和交付。查看时重新核准定位原件与口径，只保留各笔仍有依据的数字。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import reread_query
from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import EventPlantScope, event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .batch_reads import Location
from .business_sources import BusinessSources, display_access
from .event_delivery import DeliveryAccess
from .filtered_property import _digest
from .group_review import GroupReport
from .historical_review import HistoricalReview
from .measure_review import _checks, _display
from .object_plan import ValuePolicy, moment
from .path_plan import PathAccess, PathPolicy
from .path_presentation import distinct_labels
from .published_event import EventIntent
from .quantity_presentation import number, quantities, statement, subtotal
from .scoped_batch import BatchRecord
from .verdict_review import VerdictVisit

if TYPE_CHECKING:
    from .batch_plan import BatchPlan


def _field(column) -> str:
    return column.ref.ref.partition(".")[2]


def _conditions(checks, columns) -> str:
    """按原始条件显示实际参与判断的资格，包括明确的允许值集合。"""
    return _checks(checks, {_field(c): c.definition["name"] for c in columns})


def _gap(item, missing: list[str], unchecked: bool, denied: bool) -> str:
    """只说明影响所求的缺口。明细缺证不等于已证实没有记录。"""
    gaps = set(item.gaps)
    if unchecked:
        why = "读取额度不足，还没查证这笔是否有明细"
    elif "source_changed" in gaps and denied:
        why = "当前无权复核相关记录"
    elif "source_changed" in gaps:
        why = "原明细或关联依据已无法复核"
    elif "detail_unresolved" in gaps:
        why = "未能核实这笔是否有明细"
    elif any("unit" in reason for reason in gaps):
        why = "数量单位缺失或不一致"
    elif any("conflict" in reason or "wrong_" in reason for reason in gaps):
        why = "记录或归属相互冲突"
    elif any("parent" in reason for reason in gaps):
        why = "缺少可核实的上级记录"
    elif "missing_zero_rule" in gaps:
        why = "没有符合条件的明细，口径未规定按零计算"
    elif any("precision" in reason for reason in gaps):
        why = "数值超出可精确计算的范围"
    elif any("amount" in reason or "baseline" in reason for reason in gaps):
        why = "缺少可核实的数量原值"
    elif "unknown_time" in gaps:
        why = "明细的时间条件无法核实"
    elif "unknown_condition" in gaps:
        why = "明细的计入条件无法核实"
    else:
        why = "缺少完整的核算依据"
    return f"{why}，无法确定{'、'.join(missing)}。"


def _labels(plan, location, columns, display: BusinessSources, dimension: DefinitionRef | None = None):
    """编号、名称优先。未声明角色的展示标签也可区分主体，状态、时刻和量值只在具名字段中显示。"""
    rule = plan.binding.rule
    preferred, fallback = [], []
    group = None
    for column in columns:
        if column in (rule.baseline, rule.baseline_unit, plan.where[0].property):
            continue
        if DefinitionRef(*column.ref) == dimension:
            group = column
            continue
        role = column.definition.get("role")
        if role in ("code", "name", "identifier"):
            preferred.append(column)
        elif role is None and column.definition["baseType"] == "string":
            fallback.append(column)
    fields = {}
    for pk, props in location.found.items():
        code = display.code(rule.subject, pk)
        fields[pk] = [code] if code else []
        fields[pk].extend((c.definition["name"], str(props[_field(c)])) for c in (*preferred, *fallback)
                          if props[_field(c)] is not None and str(props[_field(c)]).strip())
        # 分组是用户要核对的范围。单号已能唯一指认时仍带上本笔组别，撤列后只用其余获准字段。
        if group and (value := props[_field(group)]) and value.strip():
            if fields[pk]:
                name, first = fields[pk][0]
                fields[pk][0] = (name, f"{value} · {first}")
            else:
                fields[pk].append((group.definition["name"], value))
    # 多笔重名时可再用已核实的关联名称区分。只有关联名可用时也要明确它指哪个对象。
    if len(fields) > 1:
        for limit, facts, keys in zip(plan.upstream, location.related, location.target_keys, strict=True):
            owner = limit.link.target
            for key, labels in fields.items():
                if code := display.code(owner, keys[key]):
                    labels.append((code[0], f"{owner.detail.definition['name']} {code[1]}"))
            for column in display.columns(owner, limit.select):
                if column.definition.get("role") not in ("code", "name", "identifier"):
                    continue
                for key, labels in fields.items():
                    value = facts[key][_field(column)]
                    if value and str(value).strip():
                        labels.append((column.definition["name"], f"{owner.detail.definition['name']} {value}"))
    return distinct_labels(fields)


def _summary(name, baseline, differences):
    """只统计已经交付的逐笔事实。单位不同时也能说明分布，不能跨单位合计。"""
    known = [v for v in differences if v is not None]
    groups = ((sum(v > 0 for v in known), "有缺口"), (known.count(0), f"正好达到{baseline}"),
              (sum(v < 0 for v in known), f"超出{baseline}"), (len(differences) - len(known), "未核实差额"))
    for n, label in groups:
        if n == len(differences):
            return f"{n} 笔{name}均{label}。"
    return f"{len(differences)} 笔{name}中，" + "，".join(f"{n} 笔{label}" for n, label in groups if n) + "。"


@dataclass(frozen=True, repr=False)
class BatchReport(GroupReport):
    """只保存服务端原页、发布口径和已核记录。补答及回看都不能再请求模型或业务行。"""

    plan: BatchPlan
    intent: EventIntent
    plant: EventPlantScope
    groups: tuple[QueryGroup, ...]
    located: int
    record: BatchRecord | None
    ids: tuple[str, ...]
    unchecked: frozenset
    reason: str = field(default="delivered", init=False)
    # 仅当附加查询单独申请了状态列展示权时，基础详情也必须遵守相同的逐列权限。
    separate_display = False

    def _rights(self, policy: PathPolicy, values: ValuePolicy | None = None) -> dict[str, PathAccess] | None:
        """每一端的展示都取许可交集。行权或分区失效时，公共定位整批撤下，明细和上级按依赖收回。"""
        plan = self.plan
        common = {plan.binding.rule.subject.name, *(u.link.target.name for u in plan.upstream)}
        rights = {}
        for ref, old in plan.permissions:
            grant = display_access(old, policy(self.access, ref), check_parties=self.separate_display)
            if grant is None:
                if ref.ref in common:
                    return None
                continue
            rights[ref.ref] = grant
        return rights

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, policy: PathPolicy | None,
        values: ValuePolicy | None = None,
    ) -> dict | None:
        """先核公共定位，再让 E13 用同一委托复核各笔原件。单键补证变化不能撤下整批。"""
        if (
            not policy or access != self.access or not current() or ref.get("status") != "ended"
            or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.resumed else (1, 2))
            or claim is not None and not any(claim.startswith(i + "_") for i in self.ids)
        ):
            return None
        plan = self.plan
        rule = plan.binding.rule
        rights = self._rights(policy, values)
        if rights is None:
            return None

        def authorized():
            return current() and self._rights(policy, values) == rights

        location = Location(plan, self.intent)
        evidence = []
        follow = None

        def verify(session, item, issued=None):
            nonlocal follow
            # 先重放公共定位及所有排除。没有有效定位就不能向旧主体附加任何数量。
            done = False
            with history.delegate(access) as token:
                if type(token) is not str or not token:
                    return 0

                def reread(pages, *, linked):
                    if not authorized():
                        return None
                    if any(row["objectType"] not in rights for row in pages.pages[0].row_scope):
                        return None
                    return reread_query(
                        pages, linked=linked, application=access.owner.application, url=history.url, token=token,
                        max_requests=1 + len(pages.pages), max_bytes=history.max_bytes, timeout=history.timeout,
                    )

                for group in self.groups[:self.located]:
                    checked = reread(group.result, linked=group.around is not None)
                    if (
                        not checked or checked.stop or checked.requests != 1 + len(group.result.pages)
                        or checked.request_ids != group.result.request_ids
                        or not same_record(checked.row_scope, group.result.pages[-1].row_scope)
                    ):
                        return 0
                    location.accept(group)
                if location.due or bool(location.found) != bool(self.record):
                    return 0
                if self.record:
                    partition = dict(plan.permissions)[DefinitionRef(*rule.detail_link.target.detail.ref)].plant
                    field = next((d for r, d in session.details.items() if DefinitionRef(*r) == partition), None)
                    batch = self.record.review(session, item, plant_scope=self.plant, partition=field, reread=reread)
                    if tuple(e.key for e in batch.items) != tuple(location.found):
                        return 0
                    evidence.extend(batch.items)
                    # 主项先占用全部必要回执。后继沿用这次签发和委托，不得重新获得一份回查额度。
                    remaining = history.max_requests - sum(1 + len(g.result.pages) for g in self.groups)
                    follow = self._review_more(session, evidence, rights, reread, remaining, issued, location)
                done = True
            return int(done and authorized())

        ok = self.recheck(visit, history, authorized, self.groups, verify, query=plan.item.ref)
        if not authorized():
            return None
        goal = dict(goalId=self.goal, kind="fact", coverage="complete")
        result = {**ref, "readOnly": True, "endReason": "delivered", "goals": [goal], "claims": []}
        if not ok:
            goal.update(coverage="unknown", gap="无法复核原来的记录范围和归属，已撤下这批数量。")
            result["endReason"] = "insufficient_evidence"
            return None if claim else result
        response = self._present(location, evidence, result, claim, rights, follow)
        return response if authorized() else None

    def _review_more(self, session, evidence, rights, reread, budget, issued, location):
        """普通批次只需主项原件。有独立所求的子类可核对后继，不能影响主项重读。"""
        return None

    def _present(self, location, evidence, result, claim, rights, follow=None, *, details=None, dimension=None):
        """逐笔保留能独立核实且能指认的结论。隐藏的主体不参与分布统计和共享比较。"""
        plan = self.plan
        owner = plan.binding.rule.subject
        name = owner.detail.definition["name"]
        goal = result["goals"][0]
        display = BusinessSources(self.definitions, rights)
        columns = display.columns(owner, plan.lookup_select)
        labels = _labels(plan, location, columns, display, dimension)
        denied = len(rights) != len(plan.permissions)
        multiple = len(evidence) > 1
        differences = []
        for index, item in enumerate(evidence or (None,)):
            values, unresolved = {}, False
            if item is None:
                title, text = name, f"没有符合全部条件的{name}。"
            else:
                label = labels[item.key]
                if multiple and not label:
                    goal.update(coverage="partial", gap=f"可见字段无法区分部分{name}，已隐藏对应的数量。")
                    continue
                title = f"{name} {label}".strip()
                values = quantities(plan, item)
                if "difference" in values:
                    differences.append(item.difference)
                text, unresolved = statement(plan, item, values, "" if multiple else label)
                if missing := [caption for caption, amount, _ in values.values() if amount is None]:
                    text += _gap(item, missing, item.key in self.unchecked, denied)
                    unresolved = True
                if multiple:
                    text = f"{label}，{text}"
                if unresolved:
                    goal["coverage"] = "partial"
            detail = self._detail(title, location, item, values, columns, display)
            # 来源或数字变化后，旧链接不能指向缩减的另一份判断。
            identifier = self.ids[index] + "_" + _digest([text, detail])[:16]
            for i, source in enumerate(detail["items"]):
                source["ref"] = f"{identifier}_{i}"
            if claim == identifier:
                return dict(detail, claimId=identifier)
            if details is not None and item is not None:
                details[item.key] = detail
            result["claims"].append(dict(
                claimId=identifier, kind="fact", text=text, goalId=self.goal, asOf=self.intent.as_of,
                role="unresolved" if unresolved else "primary", evidenceRefs=[i["ref"] for i in detail["items"]],
            ))
        if claim:
            return None
        if not result["claims"]:
            goal["coverage"] = "unknown"
            result["endReason"] = "insufficient_evidence"
        elif multiple and len(result["claims"]) == len(evidence):
            if differences:
                goal["summary"] = _summary(name, plan.binding.rule.baseline.definition["name"], differences)
            else:
                checked = sum(c["role"] == "primary" for c in result["claims"])
                goal["summary"] = (f"已核实 {checked} 笔{name}。" if checked == len(evidence)
                                   else f"{len(evidence)} 笔{name}中，已核实 {checked} 笔。")
        return result

    def _detail(self, title, location, item, values, columns, display: BusinessSources):
        """按原页和逐行判定展开依据。内部键、平台标题和无关列不进入用户视图。"""
        plan = self.plan
        binding = plan.binding
        rule = binding.rule
        sources = []

        def add(label, coverage, values):
            sources.append(dict(label=label, coverage=coverage, state="verified",
                                values=[dict(name=n, value=_display(v)) for n, v in values]))

        zone = ZoneInfo(self.zone)

        def shown(column, value):
            if column.definition["baseType"] == "timestamp" and event_instant(value):
                return moment(value, zone)
            return value

        located = sum(len(p.items) for p in location.groups[0].result.pages)
        partition = plan.where[0]
        counts = [(partition.property.definition["name"], partition.value),
                  ("范围内候选", located), ("符合全部条件", len(location.found))]
        if item:
            counts.extend((c.definition["name"], shown(c, location.found[item.key][_field(c)]))
                          for c in columns if c not in (*binding.subject_select, partition.property))
        add(title, plan.scope, counts)
        if item is None:
            return dict(items=sources, limitations=[], formula="已核实范围内的完整候选，没有可核量的主体。")
        for limit, facts, keys in zip(plan.upstream, location.related, location.target_keys, strict=True):
            owner = limit.link.target
            target = owner.detail.definition["name"]
            coverage = ("在同一分区和业务日核实短号唯一，关联指向该记录。" if limit.identifier
                        else "已按候选主体的键核实这条单值关联。")
            rows = [("关联", f"{title} → {target}")]
            if code := display.code(owner, keys[item.key]):
                rows.append(code)
            rows.extend((c.definition["name"], facts[item.key][_field(c)])
                        for c in display.columns(owner, limit.select))
            add(target, coverage, rows)
        if "baseline" in values and item.baseline is not None:
            # 定位和按键重读已核实原值完全相同。这里保留原始字形，只有算式压掉末尾零。
            raw = [(c.definition["name"], location.found[item.key][_field(c)]) for c in binding.subject_select]
            add("核算基准", "已按最终匹配的记录重读，原值与定位时一致。", raw)
        totals = {rule.amount.ref.ref: []} if "quantity" in values else {}
        totals.update({key: [] for key, _ in item.deductions if key in values})
        excluded = [rule.detail_subject_key, rule.detail_parent_key]
        if rule.balance:
            excluded.extend(c for c in rule.balance.deductions if c.ref.ref not in values)
        line = rule.detail_link.target
        columns = [c for c in binding.detail_select if c not in excluded and c.ref != line.primary_key.ref]
        for i, decision in enumerate(item.decisions, 1):
            fields = dict(decision.row.properties)
            left = _conditions(decision.checks, binding.detail_select)
            raw = [(c.definition["name"], shown(c, fields[_field(c)])) for c in columns]
            if decision.parent:
                target = rule.parent_link.target
                parent = target.detail.definition["name"]
                upper = dict(decision.parent.properties)
                # 上级按这笔明细已核的关系取实键，不能把外键列当成允许展示的单号。
                if code := display.code(target, decision.parent.key):
                    raw.append((f"{parent} · {code[0]}", code[1]))
                status = tuple(c for c in binding.parent_select if c not in (rule.parent_subject_key, target.primary_key))
                if not self.separate_display or display.columns(target, status) == status:
                    raw.extend((f"{parent} · {c.definition['name']}", upper[_field(c)]) for c in status)
                    left += f"。关联{parent}，" + _conditions(decision.parent_checks, status)
                else:
                    left += f"。已核对关联{parent}的计入条件"
            if decision.included:
                for column, included in totals.items():
                    included.append(str(fields[column.partition(".")[2]]))
            status = "计入" if decision.included else "未计入"
            code = display.code(line, decision.row.key)
            # 数字单号可能与组内顺序相同。撤回许可后，两种标题及其引用仍须能区分。
            identity = f"（{code[1]}）" if code else f" {i}"
            add(f"{line.detail.definition['name']}{identity} · {status}", left, raw)
        terms = []
        if item.total is not None and not item.decisions:
            confirmed = any(g.where for g in item.sources)
            how = "按主体外键和分区单独查证" if confirmed else "按已核实的关联"
            add("明细为空", f"{how}，未找到明细。口径规定空集计零。", [(plan.label, f"0 {item.unit}")])
        for column, included in totals.items():
            name, total, unit = values["quantity" if column == rule.amount.ref.ref else column]
            if total is not None:
                how = "（按口径计零）" if not included else ""
                terms.append(f"{name} {subtotal(included, total, unit)}{how}")
        if "difference" in values and item.difference is not None:
            terms.append(f"{values['difference'][0]} = {number(item.baseline)} − {number(item.total)}"
                         f" = {number(item.difference)} {item.unit}")
        if "balance" in values and item.balance is not None:
            deductions = " − ".join(number(v) for _, v in item.deductions)
            terms.append(f"{values['balance'][0]} = {number(item.difference)} − {deductions}"
                         f" = {number(item.balance)} {item.unit}")
        formula = "按明细编号去重。" + "。".join(terms) + "。" if terms else "只列已核实的原值。"
        return dict(items=sources, limitations=[], formula=formula)
