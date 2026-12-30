"""把当次可核的逐笔判断和实际关联写入工作台。主项和附加记录分别签发引用，避免撤权连带改写主项。"""

from collections import defaultdict
from zoneinfo import ZoneInfo

from .business_sources import BusinessSources
from .filtered_property import _digest
from .followup_presentation import visible_names
from .path_plan import _end
from .path_names import single_valued
from .successor_presentation import Comparison, record, titles
from .successor_reads import Successors


def _name(obj) -> str:
    return obj.detail.definition["name"]


def present(
    goal_id: str, ref: dict, claim: str | None, run: Successors | None, zone_name: str, failure: str | None,
    display: BusinessSources,
) -> dict | None:
    """生成本次可见的结果或单项证据。证据更新后旧引用不能指向另一组记录。"""
    goal = dict(goalId=goal_id, kind="fact", coverage="complete")
    report = dict(ref, readOnly=True, endReason="delivered", goals=[goal], claims=[])
    detail = None

    def stop(message):
        report["endReason"] = "insufficient_evidence"
        goal.update(gap=message, coverage="unknown")
        return None if claim else report

    def source(index, title, coverage, values):
        """按任务、实际来源和可见值发引用。共同关联可借用逐笔原件，不暴露查询键或回执。"""
        tag = goal_id + "_" + _digest([index, title, coverage, values])[:20]
        return dict(ref=tag, label=title, coverage=coverage, state="verified",
                    values=[dict(name=k, value=str(v)) for k, v in values])

    if run is None:
        return stop(failure or "本次无法复核原始依据，已收回相关判断。")
    plan, zone = run.plan, ZoneInfo(zone_name)
    subject, rule = plan.collection.target, plan.related
    origin = f"{_name(plan.owner)} {plan.reference}"
    if not run.origin:
        return stop(f"在指定日期和分区内没有找到{origin}，无法核实关联记录。")
    if "members" in run.skipped:
        return stop(f"无法核实{origin}关联的{_name(subject)}是否齐全。")
    policy = plan.rule.rule
    timing = Comparison(run, zone, display)
    label = policy["outputs"][rule.output]["label"]
    span = policy["outputs"][rule.duration]["label"]
    context = [(c.property.definition["name"], c.value) for c in plan.where]
    root, origin_props = next(iter(run.origin.items()))
    context.extend(record(run, display, plan.owner, root, origin_props, zone).values)
    start = source("origin", origin, "在指定范围内唯一命中。", context)
    gaps = [f"没有找到可核实“{g}”的获准字段或关系。" for g in plan.gaps]
    by_member = defaultdict(list)

    def publish(position, text, role, sources, formula, *, member=None, kind="fact"):
        """单笔关联紧随本笔判断展示，保留各自的来源和撤回边界。共用关系只签发一次。"""
        nonlocal detail
        ident = goal_id + "_" + _digest([position, text, sources, formula])[:20]
        items = list({s["ref"]: s for s in sources}.values())
        group = by_member[member] if member is not None else report["claims"]
        group.append(dict(
            claimId=ident, goalId=goal_id, text=text, role=role, kind=kind, asOf=run.intent.as_of,
            evidenceRefs=[v["ref"] for v in items],
        ))
        if ident == claim:
            detail = dict(claimId=ident, formula=formula, limitations=[], items=items)

    rows = {pk: record(run, display, subject, pk, props, zone) for pk, props in run.members.items()}
    # 名称按判断键回接，但只有从判断主体查到的名称才属于主体。共用起点不能指认各笔。
    name_origin = plan.context.start if plan.context else None
    keys = run.sources(name_origin) if name_origin and name_origin != plan.owner else ()
    references = visible_names(run, keys)
    names = titles(rows, _name(subject), references if name_origin == subject else {})
    evidence = {}
    counted = 0
    for pk, row in rows.items():
        title = names[pk]
        via = _end(plan.collection.link.definition, plan.collection.direction)
        member = source(("member", pk), _name(subject), f"通过“{via}”核实归属。", row.values or [("关联起点", origin)])
        sources = [start, member]
        if linked := references.get(pk):
            sources.append(source(("name", pk), linked.label, f"经“{linked.relation}”核实名称。", linked.values))
        item = run.items.get(pk)
        if not item:
            gaps.append(f"未取得{title}的“{label}”判断结果。")
            continue
        if "value" not in item["outputs"][rule.output]:
            absent = [timing.labels[n] for n, cell in item["inputs"].items() if cell.get("unknown")]
            missing = "缺少" + "、".join(absent) if absent else "缺少判断依据"
            gaps.append(f"{title}{missing}，无法判断“{label}”。")
            continue

        counted += 1
        hit = pk in run.positive
        proof = [("规则", plan.rule.function.definition["name"])]
        records = [part for part in (title, row.facts) if part]
        for name in (rule.left, rule.right):
            binding = plan.inputs[name]
            time_label = timing.labels[name]
            if name in timing.visible:
                proof.append((policy["inputs"][name]["label"], item["inputs"][name]["value"]))
            actual = run.inputs.get(name, {}).get(pk)
            if hit and actual and binding.link.target != plan.owner:
                obj = binding.link.target
                other = record(run, display, obj, *actual, zone, time=binding.column)
                role = _end(binding.link.link.definition, binding.link.direction)
                sources.append(source((name, pk, actual[0]), _name(obj), f"经“{role}”核实唯一对应的原记录。",
                                      other.values or [("对应记录", title)]))
                # 输入端的参照名和该端原件放在一起。联系人和优先级仍按判断主体逐笔指认。
                reference = linked.label if linked and name_origin == obj and obj != subject else ""
                detail_name = other.title(reference, fallback_id=bool(other.dimensions) or not other.facts)
                content = "，".join(v for v in (detail_name, other.facts) if v)
                if content:
                    records.append(f"对应{_name(obj)} {content}")
            if not single_valued(binding.link.link.definition, binding.link.direction):
                if hit:
                    gaps.append(f"{title}的{time_label}不能归给某一笔{_name(binding.link.target)}。")
            elif hit and not actual:
                cause = run.skipped.get("input/" + name)
                why = {"budget": "额度不足，未查", "changed": "无法复核", "denied": "当前无权查看",
                       "measure_watermark": "记录尚未覆盖所问时点，未核实",
                       "scope_mismatch": "范围不符，未核实"}.get(cause, "未核实")
                gaps.append(f"{title}的{time_label}来自关联汇总，{why}对应的原记录。")
        # 正文按时间先后说明差距。原件一定保留有向时长，包括反向负值和不足整单位时的零。
        proof.extend([(label, "是" if hit else "否"), (span, f"{item['outputs'][rule.duration]['value']} {timing.unit}")])
        sources.append(source(("rule", pk), label, "按发布规则核实两组关联时间。", proof))
        evidence[pk] = sources
        text = "，".join(records) + ("。" if len(records) > 1 else "，") + timing.statement(item)
        labels = timing.labels
        formula = (f"比较两组关联记录的最大时刻。{labels[rule.left]}早于{labels[rule.right]}时，"
                   f"用{labels[rule.end]}减去{labels[rule.start]}，只计完整的{timing.unit}数，否则计 0。")
        publish(pk, text, "primary" if hit else "supporting", sources, formula, member=pk if hit else None)

    if not run.members:
        publish("empty", f"未查到{origin}关联的{_name(subject)}。", "primary", [start], "已核实关联集合为空。")
    elif not counted:
        return stop("".join(dict.fromkeys(gaps)))
    else:
        goal["summary"] = timing.summary(origin, _name(subject), counted, len(run.positive), len(run.members))
        goal["summary"] += timing.schedule(run, display, root)

    # 另有未决判断时不能把可见部分排在所有关联记录之前。
    priority = timing.priority(run) if counted == len(run.members) else None
    contacts, links = [], []
    for i, extra in enumerate(plan.extra):
        reason = run.skipped.get(f"extra/{i}")
        if not run.positive:
            break
        if reason:
            if reason == "denied":
                gaps.append("当前无权查看一项附加关联，已收起相关结果。")
                continue
            why = {"budget": "额度不足，未查", "unverified": "未核实唯一来源，无法查",
                   "scope_mismatch": "范围不符，无法核实", "measure_watermark": "记录尚未覆盖所问时点，无法核实",
                   "changed": "原记录已变化，无法复核"}.get(reason, "未查全")
            gaps.append(f"{why}{extra.label}。")
            continue
        linked = run.associations.get(i, {})
        # 多笔分别指向同一键时合并显示。相同名称而键不同的对象仍分别保留。
        by_key = defaultdict(list)
        for pk, parent in run.sources(extra.start).items():
            if missing := run.unlinked.get(f"extra/{i}", {}).get(parent):
                why = {"unresolved": "在可见范围内无法核实", "missing_key": "缺少关联键"}.get(missing, "未查到匹配记录")
                gaps.append(f"{names[pk]}的{extra.label}{why}。")
            for target in linked.get(parent, {}):
                by_key[target].append((pk, parent))
        obj = extra.link.target
        parties = {key: record(run, display, obj, key, linked[origins[0][1]][key], zone)
                   for key, origins in by_key.items()}
        party_names = titles(parties, _name(obj))
        for target, origins in by_key.items():
            party = parties[target]
            who = "、".join(names[k] for k, _ in origins)
            identified = party.title()
            if not identified and not party.facts:
                gaps.append(f"{who}的{extra.label}没有可核实的显示值。")
                continue
            title = party_names[target]
            common = len(origins) > 1
            scope = f"这 {len(origins)} 笔{_name(subject)}" if common and len(origins) == len(rows) else who
            note = f"，{party.facts}" if party.facts else ""
            join = " " if scope[-1].isascii() else ""
            text = f"{scope}{join}的{extra.label}{'都' if common else ''}是{title}{note}。"
            path = f"从{_name(extra.start)}沿“{extra.label}”核对{_name(obj)}。"
            # 同名不同键不能合并，跨角色同键也要分别签发。关联失效不改变主判断的引用。
            position = (extra.link.link.ref, extra.link.direction, target)
            linked_source = source(position, title, path, [("对应记录", who), *party.values])
            borrowed = [entry for pk, _ in origins for entry in evidence[pk]]
            publish(position, text, "primary", [linked_source, *borrowed], path,
                    member=None if common else origins[0][0])
            if priority and identified and any(pk == priority[0] for pk, _ in origins):
                # 关联方只能作为核对线索。不同角色同名时仍保留各自的原关系和对象。
                contacts.append(f"{extra.label} {title}")
                links.append(linked_source)

    if priority:
        key, reason = priority
        who = f"（{'、'.join(contacts)}）" if contacts else ""
        join = " " if names[key][-1].isascii() else ""
        # 实际时刻已发生，不能再让人确认预计时间。关联对象只提供核实线索。
        focus = ("的最新预计时间" if plan.time_roles[rule.right] == "forecast"
                 else f"超出{timing.brief[rule.left]}的原因")
        text = f"建议先核实{names[key]}{join}{focus}{who}，{reason}。"
        # 优先次序依赖所有参与比较的命中项。其余行的联系人不属于建议依据。
        compared = [entry for pk in run.positive for entry in evidence[pk]]
        publish(("priority", key), text, "primary", [*compared, *links],
                f"在已核实的 {len(run.positive)} 笔中，{names[key]}{reason}。", kind="advice")
    report["claims"].sort(key=lambda x: x["role"] != "primary")
    report["claims"][:0] = [entry for group in by_member.values() for entry in group]
    if gaps:
        goal.update(coverage="partial", gap="".join(dict.fromkeys(gaps)))
    return detail if claim else report
