"""按已复核的对象和来路生成结论与逐项依据。只展示获准字段，不暴露内部键。"""

from zoneinfo import ZoneInfo

from ontology_agent.domain.event_window import event_instant

from .object_plan import moment
from .path_plan import _end
from .property_delivery import _value
from .quantity_presentation import number
from .row_reads import RowFact


def _cells(report, item: RowFact, *, original: bool = False):
    """值和单位按同行配对。时间原值在业务时区展示，证据保留日期。"""
    for field, proof in zip(report.plan.fields, item.values, strict=True):
        doc = field.attribute.definition
        text = _value(proof.value)
        # 只收起计量小数的尾零，依据里保留原精度。文本编号即使形似数字也逐字保留。
        if not original and proof.unit and proof.value is not None and doc["baseType"] == "decimal":
            text = number(proof.value)
        if proof.value is not None and doc["baseType"] == "timestamp":
            text = moment(proof.value, ZoneInfo(report.zone))
        if proof.unit and proof.value is not None:
            text += " " + proof.unit
        yield doc["name"], text


def _route(report, item: RowFact):
    """合并展示同一终点时逐条列明中间记录。缺项只沿已经核实的部分展示。"""
    if report.proof or not item.routes:
        return ""
    types = (report.plan.owner, *(s.target for s in report.plan.steps))
    paths = []
    for path in item.routes:
        names = []
        for i, node in enumerate(path if item.gap else path[:-1]):
            label = types[i].detail.definition["name"]
            names.append(f"{label} {node.label}" if node.label else label)
        paths.append(" → ".join(names))
    return "、".join(paths)


def _line(report, item: RowFact) -> str:
    plan = report.plan
    if not item.routes:
        if report.proof:
            return f"没有符合条件的{plan.label}记录。"
        return f"该业务日和分区内没有短号为 {plan.reference} 的{plan.owner.detail.definition['name']}。"
    source = _route(report, item)
    if item.gap:
        step = plan.steps[len(item.routes[0]) - 1]
        name = step.target.detail.definition["name"]
        if item.gap == "unresolved":
            return f"{source}，在当前可见范围内无法核实关联的{name}。"
        if item.gap == "missing_key":
            return f"{source}，未填写关联的{name}编号。"
        return f"{source}，未查到关联的{name}。"
    values = "，".join(f"{n} {v}" for n, v in _cells(report, item))
    if report.proof:
        return values + "。"
    label = item.routes[0][-1].label
    title = f"{plan.label} {label}".strip()
    if values:
        title += f"，{values}"
    return title + (f"（来自{source}）" if source else "") + "。"


def _conditions(plan):
    for limit in (plan.snapshot.local, plan.snapshot.upstream):
        if limit:
            yield f"{limit.column.definition['name']}{'包含' if limit.contains else '等于'}“{limit.value}”"


def _summary(report, count):
    plan = report.plan
    if any(i.gap == "unresolved" for i in report.items):
        return f"已核实 {count} 条{plan.label}记录。" if count else ""
    title = f"{plan.label}共 {count} 条。" if count else ""
    if report.proof:
        grant = report.proof.grant
        stamp = grant.context[grant.snapshot_for(plan.owner.name).field]
        scope = [*_conditions(plan), f"快照 {moment(stamp, ZoneInfo(report.zone))}"]
        if plan.snapshot.link and event_instant(stamp) != event_instant(report.intent.as_of):
            scope.append("关联名称取自观察时点的记录")
        return title + "，".join(scope) + "。"
    return title


def _refs(report, claim, item):
    # 未关联的分支也有一组证明未命中的关联页，不能借用其他来源后来读取的结果。
    count = len(report.groups)
    if item.gap and item.routes:
        count = len(item.routes[0]) + 1
    return [f"{claim}_{index}" for index in range(count)]


def _evidence(report, claim, item):
    """按出发键核实各组的回执。只列本条结论的业务身份和字段，不带其他行的值。"""
    plan = report.plan
    items = []
    refs = _refs(report, claim, item)
    for pos, ref in enumerate(refs):
        group = report.groups[pos]
        target = group.around.target if group.around else group.start
        values = []
        if group.around:
            values.append(("关联", _end(group.around.link.definition, group.around.direction)))
        else:
            values.extend((c.property.definition["name"], str(c.value)) for c in group.where)
            if plan.snapshot:
                values.extend(("筛选条件", text) for text in _conditions(plan))
            else:
                values.append(("短号", plan.reference))
        for path in item.routes:
            if pos < len(path):
                values.extend(path[pos].fields)
                if pos == len(path) - 1 and len(item.routes) > 1:
                    values.append(("对应记录", " → ".join(node.label for node in path if node.label)))
        if item.gap:
            if pos + 1 == len(refs):
                values.append(("核实结果", _line(report, item)))
        elif pos == (0 if report.proof else len(plan.steps)):
            values.extend(_cells(report, item, original=True))
        pages = group.result.pages
        through = min((w["coveredThrough"] for p in pages for w in p.freshness if w["objectType"] == target.name),
                      key=event_instant)
        coverage = f"数据截至 {moment(through, ZoneInfo(report.zone))}。"
        items.append(dict(ref=ref, state="verified", label=target.detail.definition["name"], coverage=coverage,
                          values=[dict(name=n, value=v) for n, v in dict.fromkeys(values)]))
    if report.proof:
        formula = "按快照范围逐行核对原值和单位。" + ("关联名称按观察时点核实。" if plan.snapshot.link else "")
    else:
        formula = f"按“{plan.separator}”分隔编号，核对最后一段。"
        if plan.steps:
            formula += "按每笔记录的实际关联逐级核对，相同对象只列一次。"
    return dict(claimId=claim, items=items, formula=formula, limitations=[])


def project(report, ref: dict, claim: str | None) -> dict:
    """同一对象保留一个引用。部分关联未核实时，不把可见记录数当作总数。"""
    if claim:
        return _evidence(report, claim, report.items[report.ids.index(claim)])
    goal = dict(goalId=report.goal, kind="fact", coverage="complete")
    count = sum(not i.gap for i in report.items)
    if summary := _summary(report, count):
        goal["summary"] = summary
    if any(i.gap == "unresolved" for i in report.items):
        goal.update(coverage="partial", gap="部分来源未能核实关联对象，详见对应记录。")
    claims = [dict(goalId=report.goal, kind="fact", claimId=cid, asOf=report.intent.as_of,
                   text=_line(report, item), evidenceRefs=_refs(report, cid, item))
              for cid, item in zip(report.ids, report.items, strict=True)]
    return {**ref, "readOnly": True, "endReason": "delivered", "goals": [goal], "claims": claims}
