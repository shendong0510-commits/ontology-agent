"""把逐笔判断中已核准的字段写成短句。正文按业务时区读，依据保留原始时间、数量精度和时长方向。"""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .business_sources import BusinessSources
from .object_plan import moment
from .path_names import single_valued
from .quantity_presentation import number
from .successor_reads import Successors, column


def short_time(raw, zone, day):
    """同一业务日只写时分，跨日保留日期。秒和时区沿用原有展示精度。"""
    text = moment(raw, zone)
    return text[11:] if text[:10] == day else text


def relative_time(raw, baseline, label, zone, day):
    """对照同一笔已核时刻。非整分钟只说先后，避免借用另一项规则的取整方式。"""
    span = event_instant(raw) - event_instant(baseline)
    target = f"{label} {short_time(baseline, zone, day)}"
    if not span:
        return f"与{target} 一致"
    order = "晚" if span > timedelta(0) else "早"
    minutes, rest = divmod(abs(span), timedelta(minutes=1))
    return f"{order}于{target}" if rest else f"比{target} {order} {minutes} 分钟"


@dataclass(frozen=True)
class Record:
    """名称与可读维度用于指认各笔。状态、数量等只能说明已核的事实，不能冒充业务编号。"""

    code: str
    name: str
    identifiers: tuple[str, ...]
    dimensions: tuple[tuple[str, str], ...]
    facts: str
    values: list[tuple[str, str]]

    def title(self, reference: str = "", *, fallback_id: bool = True) -> str:
        """获准的业务主键可直接查单。名称和其他文字只补充说明，不能挤掉这个单号。"""
        name = reference or self.name
        head = self.code or name
        if not head and fallback_id and self.identifiers:
            head = self.identifiers[0]
        parts = [name] if name and normalized(name) != normalized(head) else []
        headings = {normalized(head), normalized(name)}
        parts.extend(f"{label} {value}" for label, value in dict.fromkeys(self.dimensions)
                     if normalized(value) not in headings)
        info = "，".join(parts)
        return f"{head}（{info}）" if head and info else head or info


def record(run: Successors, display: BusinessSources, obj, key, props, zone: ZoneInfo, *, time=None) -> Record:
    """仅取原先已读且现在仍准展示的列。时间输入在比较句中单列，原件仍带完整值。"""
    selected = run.plan.columns[obj.name]
    columns = display.columns(obj, selected)
    visible = {c.ref.ref for c in columns}
    units = {c.definition.get("unitProperty") for c in selected}
    party_names = {ref for ref, _ in run.permissions[obj.name].party_names}
    title = ""
    identifiers, dimensions, facts, amounts, values = [], [], [], [], []
    code = display.code(obj, key) if obj.primary_key in selected else None
    if code:
        values.append(code)
    for field in columns:
        spec = field.definition
        companion = spec.get("unitProperty")
        if field.ref.ref in units or companion and companion not in visible:
            continue
        name, raw = spec["name"], props[column(field)]
        if raw is None or not str(raw).strip():
            values.append((name, "为空"))
            # 有权查看且原件确实为空才说明缺量，不能把未授权的列说成空值。
            if companion or spec.get("unit"):
                facts.append(f"{name}为空")
            continue
        unit = props.get(companion.partition(".")[2]) if companion else spec.get("unit")
        if companion and (not isinstance(unit, str) or not unit.strip()):
            facts.append(f"{name}缺少同行单位")
            values.append((name, "缺少同行单位"))
            continue
        values.append((name, f"{raw} {unit}" if unit else str(raw)))
        if field == time:
            continue
        if unit:
            amounts.append((name, f"{number(raw)} {unit}"))
        elif not title and (spec.get("role") == "name" or DefinitionRef(*field.ref) in party_names):
            title = str(raw)
        elif spec.get("role") in ("code", "identifier"):
            identifiers.append(str(raw))
        elif spec["baseType"] == "string" and spec.get("role") in (None, "name"):
            # 没有声明为编号的文字可能是地点等业务维度。连同本体列名展示，不能由字形猜用途。
            dimensions.append((name, str(raw)))
        else:
            value = moment(raw, zone) if spec["baseType"] == "timestamp" else str(raw)
            facts.append(f"{name} {value}")
    # 一笔只有一个量时直接报数。多个口径不可省去量名，避免把两个数误配。
    facts.extend(value if len(amounts) == 1 else f"{name} {value}" for name, value in amounts)
    return Record(code[1] if code else "", title, tuple(identifiers), tuple(dimensions), "，".join(facts), values)


def titles(rows: dict, fallback: str, references: dict | None = None) -> dict:
    """按键组合本笔的业务号、名称和区分列。仍重名才补标识或序号，序号不参与关联。"""
    supplied = references or {}
    labels = {k: r.title(supplied[k].label if k in supplied else "") for k, r in rows.items()}
    counts = Counter(normalized(v) for v in labels.values())
    for key, row in rows.items():
        title = labels[key]
        if title and counts[normalized(title)] > 1:
            extra = next((v for v in row.identifiers if normalized(v) != normalized(title)), "")
            if extra:
                labels[key] = f"{title}（{extra}）"
        if references is not None and (row.code or key not in supplied and not row.name) and title:
            labels[key] = f"{fallback} {labels[key]}"
    counts = Counter(normalized(v) for v in labels.values())
    seen = Counter()
    result = {}
    for key, title in labels.items():
        name = normalized(title)
        seen[name] += 1
        text = title or fallback
        if counts[name] > 1:
            text += f"（{'同名' if title else ''}第 {seen[name]} 笔）"
        result[key] = text
    return result


class Comparison:
    """解释核准的严格时间比较。布尔输出决定命中，整时长不能决定先后，也不能反推已隐藏的时刻。"""

    def __init__(self, run: Successors, zone: ZoneInfo, display: BusinessSources):
        plan = run.plan
        rule = plan.related
        self.rule, self.zone = rule, zone
        self.day = run.intent.business_date(zone.key)
        self.visible, self.labels = set(), {}
        roles = {"forecast": "预计时间", "plannedTime": "计划时间", "actualTime": "实际时间", "deadline": "截止时间"}
        distinct = plan.time_roles[rule.left] != plan.time_roles[rule.right]
        for name, binding in plan.inputs.items():
            role = plan.time_roles[name]
            label = roles[role]
            obj = binding.link.target
            if binding.column in display.columns(obj, plan.columns[obj.name]):
                self.visible.add(name)
                label = plan.rule.rule["inputs"][name]["label"]
                # 只有时间用途能说明这是预测，不能由时刻相对观察点的先后猜测。
                if role == "forecast" and not any(word in label for word in ("预计", "预测", "预估")):
                    label = "预计" + label
            if not single_valued(binding.link.link.definition, binding.link.direction):
                label += "（关联最大值）"
                distinct = False
            self.labels[name] = label
        if self.labels[rule.left] == self.labels[rule.right]:
            for name, binding in plan.inputs.items():
                self.labels[name] = binding.link.target.detail.definition["name"] + self.labels[name]
        # 优先说明实际或预测时间相对约定时刻的先后，规则的方向仍以 left < right 为准。
        self.first, self.second, self.direction = rule.right, rule.left, "晚"
        if (
            plan.time_roles[rule.left] in ("actualTime", "forecast")
            and plan.time_roles[rule.right] in ("deadline", "plannedTime")
        ):
            self.first, self.second, self.direction = rule.left, rule.right, "早"
        # 两边用途不同且各指向单条记录时，正文用用途区分。原标签仍供公式、缺项和依据核对。
        self.brief = {k: roles[r] for k, r in plan.time_roles.items()} if distinct else self.labels
        self.lead = self.brief[self.first]
        if distinct and plan.time_roles[self.second] in ("deadline", "plannedTime"):
            self.lead = {"forecast": "预计", "actualTime": "实际"}.get(plan.time_roles[self.first], self.lead)
        units = {("minute", 60_000): "分钟", ("second", 1_000): "秒",
                 ("hour", 3_600_000): "小时", ("day", 86_400_000): "天"}
        self.unit = units.get((rule.unit, rule.milliseconds), rule.unit)

    def schedule(self, run, display, root):
        """起点自身的计划和预计只说明一次。每笔关联对象的截止时间仍以该笔规则回执为准。"""
        plan = run.plan
        owner = plan.owner
        inputs = run.inputs.get(self.first, {})
        if (self.first not in self.visible or plan.inputs[self.first].link.target != owner
                or plan.time_roles[self.first] not in ("forecast", "actualTime")
                or plan.time_roles[self.second] != "deadline" or not run.positive
                or any(pk not in inputs or inputs[pk][0] != root for pk in run.positive)):
            return ""
        # 同一对象类型也可能沿另一条边取得别的键。聚合无法指到这一笔时不补计划。
        props = run.origin[root]
        raw = props[column(plan.inputs[self.first].column)]
        roles = dict(run.permissions[owner.name].time_roles)
        planned = [
            props[column(c)] for c in display.columns(owner, plan.columns[owner.name])
            if c.definition["baseType"] == "timestamp"
            and c.definition.get("role", roles.get(DefinitionRef(*c.ref))) == "plannedTime"
        ]
        if len(planned) != 1 or not event_instant(planned[0]) or not event_instant(raw):
            return ""
        if plan.time_roles[self.first] == "actualTime" and event_instant(raw) > event_instant(run.intent.as_of):
            return ""
        relation = relative_time(raw, planned[0], "计划", self.zone, self.day)
        return f"{self.lead} {short_time(raw, self.zone, self.day)}，{relation}。"

    def priority(self, run):
        """只比较命中且两端各有单笔原件的记录。时限并列时比较实际时差，仍并列就不指定先后。"""
        plan = run.plan
        if (len(run.positive) < 2 or len(self.visible) != 2
                or plan.time_roles[self.rule.left] not in ("deadline", "plannedTime")
                or plan.time_roles[self.rule.right] not in ("forecast", "actualTime")
                or any(not set(run.positive) <= run.inputs.get(name, {}).keys() for name in self.visible)):
            return None
        times = {pk: run.items[pk]["inputs"] for pk in run.positive}
        deadlines = {pk: event_instant(v[self.rule.left]["value"]) for pk, v in times.items()}
        earliest = min(deadlines.values())
        first = [pk for pk, value in deadlines.items() if value == earliest]
        if plan.time_roles[self.rule.left] == "deadline" and len(first) == 1:
            key, = first
            time = short_time(times[key][self.rule.left]["value"], self.zone, self.day)
            return key, f"截止时间最早（{time}）"
        spans = {pk: event_instant(v[self.rule.right]["value"]) - deadlines[pk] for pk, v in times.items()}
        longest = max(spans.values())
        winners = [pk for pk, value in spans.items() if value == longest]
        if len(winners) != 1:
            return None
        return winners[0], f"{self.lead}比{self.brief[self.second]}晚得最多"

    def summary(self, origin, subject, count, hits, total):
        """未核部分留在缺口里，不能当作没有命中。"""
        relation = f"{self.direction}于{self.brief[self.second]}"
        prefix = f"{self.day}，{origin}"
        if hits == total and self.lead != self.brief[self.first]:
            return f"{prefix} 有 {hits} 笔{subject}{self.lead}{relation}。"
        scope = f"{prefix} 的 {total} 笔{subject}"
        if count < total:
            scope += f"中已核实 {count} 笔"
        if 0 < hits < count:
            return f"{scope}，其中 {hits} 笔{self.lead}{relation}。"
        return f"{scope}，{self.lead}{'均' if count > 1 else ''}{'未' if not hits else ''}{relation}。"

    def statement(self, item: dict) -> str:
        """相等与反向均可能返回零。只在两端都能展示时说明未命中的具体原因。"""
        raw = {k: item["inputs"][k]["value"] for k in self.visible}
        times = {k: moment(v, self.zone) for k, v in raw.items()}
        if all(v[:10] == self.day for v in times.values()):
            times = {k: v[11:] for k, v in times.items()}
        left, right = self.first, self.second
        a, b = self.brief[left], self.brief[right]
        first = f"{self.lead} {times[left]}" if left in times else a
        second = f"{b} {times[right]}" if right in times else b
        direction = self.direction
        after_first = "，" if left in times else ""
        after_second = " " if right in times else ""
        if item["outputs"][self.rule.output]["value"]:
            amount = abs(item["outputs"][self.rule.duration]["value"])
            delta = f" {amount} {self.unit}" if amount else f"了不足 1 {self.unit}"
            return f"{first}{after_first}比{second}{after_second}{direction}{delta}。"
        if len(raw) < 2:
            return f"{first}{after_first}未{direction}于{second}。"
        if event_instant(raw[left]) == event_instant(raw[right]):
            return f"{a}与{b}同为 {times[left]}。"
        return f"{first}，{'早' if direction == '晚' else '晚'}于{second}。"
