"""按规则宿主逐笔展示筛选结果。关联名称来自同一行的路径，缺失的输入不能写成否定事实。"""

from zoneinfo import ZoneInfo

from ontology_agent.domain.event_window import event_instant

from .object_plan import moment
from .path_plan import _end
from .row_filter import FilteredRow


def _truth(value):
    return "待核实" if value is None else "是" if value else "否"


def _mode(plan):
    return "全部满足" if plan.match == "all" else "任一满足"


def _missing(plan, check):
    """只有原件明确为空才说明尚未填写。其余原因不下业务结论。"""
    for name, reason in check.missing:
        label = plan.inputs[name][0]
        yield f"未填写{label}" if reason == "null" else f"{label}未核实"


def _link_gap(plan, row):
    step = plan.steps[len(row.path) - 1]
    target = step.target.detail.definition["name"]
    if row.gap == "missing_key":
        return f"未填写关联的{target}编号"
    return f"未能核实关联的{target}" if row.gap == "unresolved" else f"未查到关联的{target}"


def _role(row):
    """排除证据可折叠。即使规则为真，关联对象仍待查时也要在正文说明。"""
    if not row:
        return "primary"
    if row.verdict.matches is False:
        return "supporting"
    return "unresolved" if row.gap or row.verdict.matches is None else "primary"


def _line(plan, row: FilteredRow) -> str:
    """同一关联对象可以有多笔不同判断，结论说清是哪一笔。"""
    verdict = row.verdict
    status = "待核实" if verdict.matches is None else "符合" if verdict.matches else "排除"
    owner = plan.owner.detail.definition["name"]
    title = row.path[0].label
    if not title.startswith(owner):
        title = f"{owner} {title}"
    if plan.steps and not row.gap:
        title = f"{plan.label} {row.path[-1].label}（{title}）"
    labels = plan.rule.rule["outputs"]
    facts = [f"“{labels[c.output]['label']}”为{_truth(c.value)}" for c in verdict.checks if c.value is not None]
    if verdict.matches is None:
        facts.extend(dict.fromkeys(m for c in verdict.checks for m in _missing(plan, c)))
    if row.gap:
        facts.append(_link_gap(plan, row))
    return "，".join([f"{title}{status}", *facts]) + "。"


def _summary(report, goal):
    """按规则宿主统计判断，按终点实键统计已核实的关联对象。"""
    plan, rows = report.plan, report.items
    host = plan.owner.detail.definition["name"]
    hits = [row for row in rows if row.verdict.matches]
    unknown = sum(row.verdict.matches is None for row in rows)
    excluded = len(rows) - len(hits) - unknown
    counts = []
    if hits:
        counts.append(f"{len(hits)} 条{host}符合")
    if plan.steps and hits:
        linked = {row.path[-1].key for row in hits if not row.gap}
        if linked:
            counts.append(f"已核实关联的{plan.label}共 {len(linked)} 个")
    if unknown:
        counts.append(f"{unknown} 条待核实")
    if excluded:
        counts.append(f"排除 {excluded} 条")
    if not hits and not unknown:
        counts.insert(0, f"没有符合条件的{host}")
    goal["summary"] = "，".join(counts) + "。"
    gaps = []
    if unknown:
        missing = dict.fromkeys(plan.inputs[n][0] for row in rows if row.verdict.matches is None
                                for c in row.verdict.checks for n, _ in c.missing)
        gaps.append("待核实的记录缺少" + "、".join(missing))
    gaps.extend(dict.fromkeys(_link_gap(plan, row) for row in rows if row.gap and row.verdict.matches is not False))
    if gaps:
        goal.update(coverage="partial", gap="，".join(gaps) + "。")


def _refs(report, claim, row):
    # 未关联的分支只引用本次证明缺口的那一跳，不能借用其余对象的下一跳。
    groups = len(row.path) + 1 if row and row.gap else len(report.groups)
    return [f"{claim}_{i}" for i in range(groups + int(row is not None))]


def _evidence(report, claim, row):
    """每项判断的实际输入、比较与缺失原因都能展开，排除和命中用同一套原件。"""
    plan, zone = report.plan, ZoneInfo(report.zone)
    refs, items = _refs(report, claim, row), []

    def add(label, values, coverage):
        items.append(dict(ref=refs[len(items)], state="verified", label=label, coverage=coverage,
                          values=[dict(name=k, value=v) for k, v in dict.fromkeys(values)]))

    for index, group in enumerate(report.groups):
        target = group.around.target if group.around else group.start
        values = []
        if group.around:
            values.append(("关联", _end(group.around.link.definition, group.around.direction)))
        else:
            plant, lower, upper = group.where
            values.extend(((plant.property.definition["name"], plant.value),
                           (plan.clock.definition["name"] + "范围", f"{lower.value}（含）至 {upper.value}（不含）")))
            if row:
                values.append((plan.clock.definition["name"], row.clock))
            else:
                values.append(("范围内记录", "0 条"))
        if row:
            if index < len(row.path):
                values.extend(row.path[index].fields)
            else:
                values.append(("核实结果", _link_gap(plan, row)))
        pages = group.result.pages
        through = min((w["coveredThrough"] for p in pages for w in p.freshness if w["objectType"] == target.name),
                      key=event_instant)
        add(target.detail.definition["name"], values, f"数据截至 {moment(through, zone)}。")
        if row and index == len(row.path):
            break
    if row:
        values = [("判断时刻", report.intent.as_of)]
        for check in row.verdict.checks:
            name = plan.rule.rule["outputs"][check.output]["label"]
            values.extend(check.facts)
            values.extend(("输入缺项", v) for v in _missing(plan, check))
            values.extend(("判断依据", step) for step in check.comparisons)
            values.append((name, f"要求{_truth(check.expected)}，实际{_truth(check.value)}"))
        through = report.original.body["freshness"][0]["coveredThrough"]
        add(plan.rule.function.definition["name"], values, f"规则输入覆盖至 {moment(through, zone)}。")
    formula = f"按每条{plan.owner.detail.definition['name']}分别核实，{_mode(plan)}即符合。" if row else "范围内没有记录，未调用规则。"
    return dict(claimId=claim, items=items, formula=formula, limitations=[])


def project_filter(report, ref: dict, claim: str | None) -> dict:
    """匹配记录在前，未决与排除逐项列出。空集仅引用确实查过的范围。"""
    if claim:
        row = report.items[report.ids.index(claim)] if report.items else None
        return _evidence(report, claim, row)
    goal = dict(goalId=report.goal, kind="fact", coverage="complete")
    _summary(report, goal)
    indexed = zip(report.ids, report.items or (None,), strict=True)
    ordered = sorted(indexed, key=lambda pair: ("primary", "unresolved", "supporting").index(_role(pair[1])))
    claims = [dict(goalId=report.goal, claimId=cid, kind="fact", role=_role(row), asOf=report.intent.as_of,
                   text=_line(report.plan, row) if row else f"所选范围内没有{report.plan.owner.detail.definition['name']}记录。",
                   evidenceRefs=_refs(report, cid, row)) for cid, row in ordered]
    return {**ref, "readOnly": True, "endReason": "delivered", "goals": [goal], "claims": claims}
