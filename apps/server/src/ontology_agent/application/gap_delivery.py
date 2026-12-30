"""先交付主体差额，再逐笔说明上级原值、计入量和可核查对象。建议只引用本次仍可见的事实。"""

from dataclasses import dataclass, field
from typing import Literal
from zoneinfo import ZoneInfo

from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .batch_review import _labels
from .business_sources import BusinessSources
from .filtered_property import _digest
from .followup_presentation import inline_label, next_step, progress_lines, snapshots, source as _source, subjects
from .gap_plan import comparison_columns
from .gap_reads import needs_check
from .measure_review import _display
from .object_plan import moment
from .path_plan import _end
from .path_presentation import distinct_labels
from .quantity_presentation import number
from .successor_presentation import relative_time, short_time
from .successor_reads import column


def _rows(display, obj, columns, facts, zone):
    """按已核业务名称区分记录。不显示平台标题、内部主键或未授权的资格值。"""
    identifiers, values = {}, {}
    for pk, props in facts.items():
        code = display.code(obj, pk)
        identifiers[pk] = [code] if code else []
        values[pk] = []
        for c in display.columns(obj, columns):
            raw = props[column(c)]
            if raw is None or isinstance(raw, str) and not raw.strip():
                continue
            if c.definition["baseType"] == "timestamp" and event_instant(raw):
                raw = moment(raw, zone)
            pair = c.definition["name"], _display(raw)
            if c.definition.get("role") in ("code", "name", "identifier"):
                identifiers[pk].append(pair)
            else:
                values[pk].append(pair)
    return distinct_labels(identifiers), values


def _why(stop):
    if stop == "budget":
        return "读取额度不足，未能查证"
    if stop in ("denied", "not_authorized"):
        return "当前无权复核"
    if stop == "changed":
        return "原记录已变化，无法复核"
    if stop == "measure_watermark":
        return "记录未更新到核对时刻，无法核实"
    if stop in ("conflict", "wrong_origin"):
        return "记录或归属冲突，无法核实"
    return "缺少完整记录，无法核实"


def _deadline_columns(plan, right):
    """筛选可用的时间列不一定获准展示。只按已选列及当次展示权核对时限。"""
    roles = dict(right.time_roles)
    return tuple(c for c in plan.lookup_select if c.definition["baseType"] == "timestamp"
                 and (ref := DefinitionRef(*c.ref)) in right.display
                 and c.definition.get("role", roles.get(ref)) == "deadline")


def _subject(plan, location, display, item, zone, right):
    """名称不能替代主体的区分列。只认本笔可见的截止列，不借用筛选上限或另一笔的时限。"""
    owner = plan.binding.rule.subject
    info, limits = [], []
    deadlines = _deadline_columns(plan, right)
    day = event_instant(item.as_of).astimezone(zone).date().isoformat()
    units = {c.definition.get("unitProperty") for c in plan.lookup_select}
    for c in display.columns(owner, plan.lookup_select):
        value = location.found[item.key][column(c)]
        if c.definition["baseType"] == "timestamp":
            if c in deadlines:
                limits.append((c, value))
                continue
            elif not any(w.property == c for w in plan.where):
                continue
            if event_instant(value):
                info.append((c.definition["name"], short_time(value, zone, day)))
            continue
        if not isinstance(value, str) or not value.strip() or c.ref.ref in units:
            continue
        if c.definition["baseType"] != "string" or c.definition.get("role") not in (None, "name"):
            continue
        if c not in (plan.binding.rule.baseline_unit, plan.where[0].property):
            info.append((c.definition["name"], value))
    deadline = limits[0] if len(limits) == 1 and event_instant(limits[0][1]) else None
    if len(limits) > 1:
        info.extend((c.definition["name"], short_time(v, zone, day)) for c, v in limits if event_instant(v))
    return info, deadline


def _deadline_text(deadline, zone, as_of):
    """没有唯一预测时仍列出这笔已核的截止时间，不据此构造时差。"""
    field, raw = deadline
    return f"{field.definition['name']} {short_time(raw, zone, as_of.astimezone(zone).date().isoformat())}"


@dataclass(frozen=True)
class _Progress:
    """实绩、计划和预测分别保留。只有当前分笔的预测晚于本主体时限才有时间风险。"""

    facts: str
    values: list
    timing: str = ""
    delay: str = ""
    compared: bool = False
    has_progress: bool = False
    actual_gap: Literal["empty", "unverified"] | None = None
    status: str = ""


def _record(read, props, display, zone, as_of, deadline):
    """列名按发布定义展示。计划和预测可以在将来，实际时刻须逐一核对，不能带出之后的状态。"""
    clocks = dict(read.role.clocks)
    values, times, fields, missing = [], [], [], []
    instants = {}
    has_status = False
    status = ""
    empty_only = True
    for c in display.columns(read.link.target, read.columns):
        name = c.definition["name"]
        raw = props[column(c)]
        role = c.definition.get("role")
        use = clocks.get(DefinitionRef(*c.ref))
        if use:
            at = event_instant(raw)
            if use == "actualTime" and (not at or at > as_of):
                # 只有原件中的明确空值是未记录，时间损坏或尚在将来都不能按空值交付。
                if raw is None:
                    missing.append(f"未记录{name}")
                    times.append((name, "为空"))
                else:
                    empty_only = False
                    missing.append(f"{name}晚于观察时刻" if at else f"{name}格式无效")
                    times.append((name, moment(raw, zone) if at else "格式无效"))
                continue
            times.append((name, moment(raw, zone) if at else "为空"))
            instants.setdefault(use, []).append((name, raw))
        elif role not in ("code", "identifier"):
            if raw is None or not str(raw).strip():
                if role == "status":
                    fields.append(f"{name}为空")
                continue
            pair = name, _display(raw)
            values.append(pair)
            has_status |= role == "status"
            # gap_context 在选列时已核准唯一状态列。布尔值保留字段名，不能把两个“是”当作相同状态。
            if role == "status" and isinstance(raw, str):
                status = raw
            else:
                fields.append(" ".join(pair))
    if missing:
        # 若同一条事件列出多个实绩，只报告时刻依据。不能将未来的状态、地点拼成已发生的事实。
        return _Progress("、".join(missing), times, actual_gap="empty" if empty_only else "unverified")
    day = as_of.astimezone(zone).date().isoformat()
    plan, expected = instants.get("plannedTime", []), instants.get("forecast", [])
    forecast_name, forecast = expected[0] if len(expected) == 1 else ("", None)
    timing, delay = [], ""
    # 时间列有竞争时只列原值。逐笔跨记录比较只使用从同一主体沿实际键找到的唯一预测。
    for role, label in (("actualTime", "实际"), ("forecast", "预计"), ("plannedTime", "计划")):
        chosen = instants.get(role, [])
        for name, raw in chosen:
            if not raw:
                timing.append(f"未记录{name}")
            elif role == "plannedTime" and forecast and len(plan) == 1:
                timing.append(relative_time(forecast, raw, label, zone, day))
            else:
                timing.append(f"{name if len(chosen) > 1 else label} {short_time(raw, zone, day)}")
    if forecast and deadline:
        field, limit = deadline
        timing.append(relative_time(forecast, limit, field.definition["name"], zone, day))
        if event_instant(forecast) > event_instant(limit):
            # 建议里点明预测的具体环节，不能让用户误以为预测的是计入量的时间。
            delay = forecast_name + timing[-1]
    return _Progress("，".join(fields), values + times, "，".join(timing), delay,
                     compared=bool(forecast and deadline), has_progress=has_status and bool(forecast), status=status)


def _context(plan, follow, key, title, display, zone, as_of, sources, deadline, parent):
    """一笔分量只说明一次。先核对它的单值端，再分别列相关事件和组织，不能由关系推出责任。"""
    state = contact = progress = None
    notes, events, observed = [], [], ""
    partial = event_failed = empty_actual = False
    for read in plan.context:
        kind, role = read.role.kind, read.role.label
        if kind != "state" and not state:
            break
        origin, label = (key, title) if kind == "state" else state
        rows = follow.context.get(kind, {}).get(origin, {})
        if not rows:
            reason = follow.absent.get(kind, {}).get(origin)
            if reason in ("empty", "missing_key", "unmatched"):
                text = {"empty": "没有关联记录", "missing_key": "未填写关联键",
                        "unmatched": "没有匹配记录"}[reason]
                notes.append(role + text)
                sources.append(_source(f"{label}的{role}", text, []))
                continue
            partial = True
            if reason == "unresolved":
                notes.append(f"未核实是否有{role}")
            else:
                stop = follow.skipped.get(kind, follow.stop)
                event_failed |= kind == "event"
                what = {"state": "关联状态", "event": "关联事件", "organization": "关联组织"}[kind]
                notes.append(_why(stop) + (what if stop == "denied" else role))
            continue
        # 组织仅取经用途声明的名称，不能借载体或事件的授权显示组织编号。
        if kind == "organization":
            props, = rows.values()
            name, = display.columns(read.link.target, read.columns)
            party = props[column(name)]
            if party and party.strip():
                contact = f"{role}“{party}”"
                sources.append(_source(f"{label}的{role}", "按单值关联核实", [(name.definition["name"], party)]))
            else:
                notes.append(f"{role}名称为空")
                partial = True
            continue
        codes = tuple(c for c in read.columns if c.definition.get("role") in ("code", "identifier"))
        labels, _ = _rows(display, read.link.target, codes, rows, zone)
        for pk, props in rows.items():
            name = f"{role} {labels[pk]}".strip()
            if kind == "state":
                state = pk, labels[pk] or role
            result = _record(read, props, display, zone, as_of, deadline)
            if kind == "event":
                if result.actual_gap:
                    partial |= result.actual_gap == "unverified"
                    empty_actual |= result.actual_gap == "empty"
                    notes.append(f"{name}，{result.facts}")
                else:
                    events.append((name, result.status, "，".join(filter(None, (result.facts, result.timing)))))
                    # 多次实绩可能有不同状态或地点，不能按返回顺序挑一条当成当前进度。
                    facts = "，".join(filter(None, (result.status, result.facts)))
                    observed = f"{role}（{facts}）" if len(events) == 1 and facts else role
            else:
                progress = result
            sources.append(_source(name, f"{label}通过“{role}”关联", result.values))
    if deadline and (not state or events or not progress.compared):
        notes.append(_deadline_text(deadline, zone, as_of))
    if not state:
        return ["，".join(filter(None, parent)), *notes], None, contact, partial, "", ""
    # 这里的事件仅为进度补查。等本笔状态、独立预测和关联方核完再判断空值，不覆盖其他缺项。
    if empty_actual and not (progress.has_progress and contact):
        partial = True
    elif empty_actual and not deadline and not events:
        # 原先未展示时限仍可核实独立预测。已展示的时限失权后，不能再把时差当作核实完整。
        owner = plan.batch.binding.rule.subject
        issued = dict(plan.batch.permissions)[DefinitionRef(*owner.detail.ref)]
        limits = _deadline_columns(plan.batch, issued)
        if len(limits) == 1 and not display.columns(owner, limits):
            partial = True
            notes.append("当前无权查看时限，无法复核预计时差")
    # 有已发生的事件时直接交代状态、地点和实际时刻。计划和预测留在原件，不拿旧预测替代实绩。
    current = state[1], progress.status, "，".join(filter(None, (progress.facts, "" if events else progress.timing)))
    # 明确未核实的关联需要先问实际进度。实绩原件失效时只保留独立预计值，不新增预警。
    risk = ""
    if progress.delay and not events and not event_failed:
        unresolved = follow.absent.get("event", {}).get(state[0]) == "unresolved"
        condition = "若仍预计晚于时限，" if unresolved else ""
        risk = f"{progress.delay}。{condition}建议尽快同步这一风险"
    return [*progress_lines(parent, events, current), *notes], state[1], contact, partial, risk, observed


@dataclass(frozen=True)
class _Step:
    """保留本笔父记录的来源对象和独立补查，避免由展示名猜测归属。"""

    text: str
    action: str
    parent: dict
    sources: list[dict]
    formulas: tuple[str, ...]


@dataclass
class _Breakdown:
    """核量需要整组分笔，每条进度只引用自己的补查记录。关联方和时限失效时同步撤回对应建议。"""

    titles: dict
    texts: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    formulas: list = field(default_factory=list)
    steps: list[_Step] = field(default_factory=list)
    partial: bool = False


def _breakdown(report, item, label, brief, checked, facts, display, follow, zone, deadline):
    """只在每笔都可比时说明整体差别。单笔超出量保持负号，不把差额写成业务原因。"""
    plan = report.follow
    comparison = follow.comparison
    rule = report.plan.binding.rule
    obj = rule.parent_owner_link.target
    name = obj.detail.definition["name"]
    excluded = {rule.parent_subject_key.ref}
    if plan.comparison:
        excluded.update(c.ref for c in comparison_columns(plan.comparison, plan.parent))
    columns = tuple(c for c in plan.parent if c.ref not in excluded)
    labels, fields = _rows(display, obj, columns, facts, zone)
    if len(labels) > 1 and not all(labels.values()):
        return None
    titles = {pk: f"{name}（{tag}）" if tag else f"{label}的{name}" for pk, tag in labels.items()}
    group = _Breakdown(titles)
    subject = inline_label(label, leading=False)
    brief = inline_label(brief)
    if not checked.parents:
        group.sources.append(_source(name, "按主体外键和同一分区单独查证，未找到关联记录。", []))
        group.texts.append(f"{subject}没有关联的{name}")
        group.actions.append(f"建议检查{brief}所缺 {number(item.difference)} {item.unit}对应的{name}是否漏登或未关联")
        return group
    overall = None
    if checked.difference is not None:
        delta = number(checked.difference)
        values = " + ".join(number(p.baseline) for p in checked.parents)
        basis = comparison_columns(plan.comparison, plan.parent)[0].definition["name"]
        if checked.difference or not plan.context:
            baseline = rule.baseline.definition["name"]
            if checked.difference > 0:
                group.texts.append(f"{subject}的{name}{basis}合计比{baseline}少 {delta} {item.unit}")
                group.actions.append(f"建议核对{brief}短缺的 {delta} {item.unit}对应哪些{name}")
            elif checked.difference < 0:
                extra = number(checked.difference.copy_abs())
                group.texts.append(f"{subject}的{name}{basis}合计比{baseline}多 {extra} {item.unit}")
                group.actions.append(f"建议核对{brief}多出的 {extra} {item.unit}对应的{name}和{basis}")
            else:
                group.texts.append(f"{subject}的{name}{basis}合计与{baseline}相同")
        overall = f"{number(item.baseline)} − ({values}) = {delta} {item.unit}"
        group.formulas.append(overall)
    if plan.comparison and not comparison:
        group.texts.append(f"{subject}的{name}基准已无法复核")
    line = rule.detail_link.target.detail.definition["name"]
    states = [c for c in display.columns(obj, columns) if c.definition.get("role") == "status"]
    for row in checked.parents:
        title = titles[row.key]
        details = fields[row.key]
        status = ""
        if plan.context and len(states) == 1 and states[0].definition["baseType"] == "string":
            # 状态单独交给进度行。背景列照旧留在 details 原件里，数量和计入资格仍在下方逐项说明。
            raw = facts[row.key][column(states[0])]
            status = raw if isinstance(raw, str) and raw.strip() else ""
            parts = []
        else:
            parts = [f"{n} {v}" for n, v in details]
        if row.baseline is not None and row.unit:
            amount = comparison_columns(plan.comparison, plan.parent)[0]
            quantity = f"{number(row.baseline)} {row.unit}"
            details.append((amount.definition["name"], f"{facts[row.key][column(amount)]} {row.unit}"))
            if plan.context:
                parts.insert(0, f"{amount.definition['name']} {quantity}")
            else:
                parts.append(f"{amount.definition['name']} {quantity}")
        if not row.lines:
            parts.append(f"未查到{line}")
        elif row.eligible and not any(d.included for d in row.lines):
            parts.append(f"{len(row.lines)} 笔{line}均未计入")
        if row.included is not None:
            shown = f"{number(row.included)} {item.unit}"
            parts.append(f"已计入 {shown}")
            details.append((f"计入{report.plan.label}", shown))
        formula = None
        if row.difference is not None:
            value = f"{number(row.difference)} {item.unit}"
            if row.difference > 0 and row.included:
                parts.append(f"还差 {value}")
            elif not plan.context:
                parts.append(f"差额 {value}")
            formula = f"{title} {number(row.baseline)} − {number(row.included)} = {value}"
            group.formulas.append(formula)
        if row.gap == "ineligible":
            parts.append("未计入" if plan.context else "不符合计入条件")
        elif row.gap == "unit_mismatch":
            parts.append("单位不一致，无法比较")
        elif row.gap == "missing_zero_rule":
            parts.append("没有计入明细，口径未规定计零")
        elif row.gap and (row.gap != "missing_baseline" or comparison):
            parts.append("缺少可比较的基准或计入依据")
        count = sum(d.included for d in row.lines)
        coverage = f"{label}按“{_end(rule.parent_owner_link.link.definition, 'forward')}”关联，"
        if row.included is not None:
            coverage += f"按“{report.plan.label}”计入 {count} 笔，排除 {len(row.lines) - count} 笔"
            if not count:
                coverage += "，口径规定无计入明细时计零"
        else:
            coverage += "未据此推算计入量"
        if row.baseline is not None:
            coverage += f"。基准取自“{plan.comparison.definition['measure']['name']}”"
        parent = _source(title, coverage, details)
        group.sources.append(parent)
        if not needs_check(row):
            # 已达到基准的分笔有完整算式和来源，不再占用跟进正文和查询额度。
            if not plan.context:
                group.texts.append(f"{title}，" + "，".join(parts))
            continue
        if not plan.context:
            group.texts.append("，".join([title, *parts]))
            group.actions.append(next_step(row, title, None, None, line, report.plan.label, item.unit))
            continue
        sources = []
        short = labels[row.key] or name
        notes, state, party, incomplete, risk, observed = _context(
            plan, follow, row.key, title, display, zone, event_instant(item.as_of), sources, deadline,
            (short, status, "，".join(parts)),
        )
        group.partial |= incomplete
        action = next_step(row, labels[row.key] or f"{brief}的{name}", state, party, line, report.plan.label,
                           item.unit, observed, risk)
        if risk:
            limit, raw = deadline
            caption = limit.definition["name"]
            values = [(caption, moment(raw, zone))]
            # 说明只作原文引用。较长的定义留在来源，不能据此指定责任人或代为通知。
            note = limit.definition.get("description")
            if isinstance(note, str) and note.strip():
                values.append((f"{caption}说明", note))
                if note.isprintable() and len(note) <= 40:
                    action += f"。{caption}说明“{note}”"
            sources.append(_source(label, f"按{title}的预计时间与本笔截止时间比较。", values))
        # 分笔没有核准的计入量时，不能用其他分笔的算式解释它。
        text = "。".join(notes)
        group.steps.append(_Step(text, action, parent, sources, tuple(f for f in (formula, overall) if f)))
    return group


def present(report, location, evidence, primary, claim, rights, follow, originals):
    """主项能独立查看。任何引用均按当前可见的数字、归属和来源签发，不能从旧建议找回隐藏记录。"""
    plan, rule = report.follow, report.plan.binding.rule
    goal = primary["goals"][0]
    issues = [goal["gap"]] if goal.get("gap") else []
    issues.extend(f"“{text}”缺少可核实的依据。" for text in plan.gaps)
    issues.extend(getattr(follow, "context_gaps", ()))
    display = BusinessSources(report.definitions, rights)
    labels = _labels(report.plan, location, display.columns(rule.subject, report.plan.lookup_select), display)
    zone = ZoneInfo(report.zone)
    advice, groups = [], {}
    if plan.context and claim is None and len(primary["claims"]) > 1:
        # 主数量的完整引用与本次按实键保存的原件一一对应。先按数量原序留位，未决和无需跟进的项也保留。
        groups = {tuple(c["evidenceRefs"]): [c] for c in primary["claims"]}
    pending = {item.key: item for item in evidence if item.key in originals and item.difference is not None
               and item.difference > 0}
    prefixes = {item.key: report.ids[i] + "_check_" for i, item in enumerate(evidence)}
    dimensions, deadlines = {}, {}
    if plan.reads:
        for key, item in pending.items():
            dimensions[key], deadlines[key] = _subject(
                report.plan, location, display, item, zone, rights[rule.subject.name],
            )
    names, brief, name_sources = subjects(follow, {
        key: labels[key] or rule.subject.detail.definition["name"] for key in pending
    }, dimensions)

    def publish(keys, fact, sources, formulas=(), actions=(), *, step: _Step | None = None):
        """沿用主项前缀和原件。共用快照绑定所有参与主体，分笔建议不依赖其他笔的进度。"""
        details = [originals[key] for key in keys]
        extra = [name_sources[key] for key in keys if key in name_sources] + sources
        priority = set()
        if step:
            extra.extend(step.sources)
            priority = {id(step.parent), *map(id, step.sources)}
            formulas, actions = step.formulas, (step.action,)
        origin = prefixes[keys[0]] + _digest([fact, details, extra, formulas])[:16]
        items = [source for detail in details for source in detail["items"]]
        block = primary["claims"]
        if groups and len(keys) == 1:
            block = groups[tuple(source["ref"] for source in items)]
        # 先用完整原引用匹配主数量，补充来源也按原序签发。只把本笔原件提前，不改动主项。
        first = []
        for n, source in enumerate(extra):
            target = first if id(source) in priority else items
            target.append(dict(source, ref=f"{origin}_{n}"))
        items[:0] = first
        for kind, text in (("fact", fact), ("advice", "。".join(dict.fromkeys(actions)))):
            if not text:
                continue
            if not text.endswith(("。", "。”", "！”", "？”")):
                text += "。"
            ident = origin if kind == "fact" else origin + "_" + _digest(text)[:12]
            if claim == ident:
                terms = [d["formula"].rstrip("。") for d in details]
                formula = "。".join([*formulas, *terms] if step else [*terms, *formulas]) + "。"
                return dict(claimId=ident, items=items, formula=formula, limitations=[])
            if claim is None:
                entry = dict(claimId=ident, kind=kind, text=text, goalId=report.goal, asOf=report.intent.as_of,
                             role="primary", evidenceRefs=[s["ref"] for s in items])
                (advice if kind == "advice" and not plan.context else block).append(entry)

    for key, item in pending.items():
        label = names[key]
        deadline = deadlines.get(key)
        group = _Breakdown({item.key: label})
        if plan.parent:
            checked = follow.checked.get(item.key)
            if not checked or checked.gap and not checked.parents:
                reason = follow.stop or (checked.gap if checked else None)
                issues.append(f"{_why(reason)}{label}关联的{rule.parent_owner_link.target.detail.definition['name']}。")
                continue
            facts = follow.parents.get(item.key, {})
            if ((plan.comparison and not follow.comparison)
                    or any(p.gap and p.gap != "ineligible" and (p.gap != "missing_baseline" or follow.comparison)
                           for p in checked.parents)):
                goal["coverage"] = "partial"
            group = _breakdown(report, item, label, brief[key], checked, facts, display, follow, zone, deadline)
            if not group:
                issues.append(f"可见字段无法区分{label}的各笔关联记录。")
                continue
            if group.partial:
                goal["coverage"] = "partial"
        if link := plan.extra:
            role = _end(link.link.definition, link.direction) if link.target.name in rights else "关联对象"
            destinations = {}
            for pk, title in group.titles.items():
                data = follow.related.get(pk)
                targets, fields = _rows(display, link.target, plan.columns, data or {}, zone)
                if not targets or not all(targets.values()):
                    issues.append(f"{_why(follow.stop)}{title}的{role}。")
                    continue
                for dest, name in targets.items():
                    # 多笔指向同一对象时只说一次，关联依据仍列全各自起点。
                    destinations.setdefault(dest, (name, fields[dest], []))[2].append(title)
            for name, fields, origins in destinations.values():
                title = "、".join(origins)
                group.sources.append(_source(f"{title}的{role}", "按已核实的关联键查询", [("名称", name), *fields]))
                group.texts.append(f"{title}的{role}为{name}" + "".join(f"，{n} {v}" for n, v in fields))
                if not plan.parent:
                    group.actions.append(f"建议核对{title}与{name}的{role}关联")
        # 整组数量差别与各笔进度独立。只失去地点、时间或组织时，仍能展开原有量差。
        if group.texts:
            # 未分解的部分独立成句，不能靠另一笔的预测对照才能看出本组截止时间。
            if deadline:
                group.texts.append(_deadline_text(deadline, zone, event_instant(item.as_of)))
            fact = "。".join(group.texts)
            if not fact.startswith(label):
                fact = label + "，" + fact
            if proof := publish((key,), fact, group.sources, group.formulas, group.actions):
                return proof
        for step in group.steps:
            if proof := publish((key,), f"{label}，{step.text}", group.sources, step=step):
                return proof
    if groups:
        # 共用快照依赖多笔数量，排在全部逐笔事实和建议之后，只签发一次。
        primary["claims"] = [entry for block in groups.values() for entry in block]
    for keys, text, source, action in snapshots(follow, pending, names, zone, issues):
        if proof := publish(keys, text, [source], ["同一份快照仅供对照，未从各笔差额中扣减"], [action]):
            return proof
    if claim:
        return None
    if issues:
        goal.update(coverage="partial" if primary["claims"] else "unknown", gap="".join(dict.fromkeys(issues)))
    if not plan.context:
        primary["claims"].extend(advice)
    return primary
