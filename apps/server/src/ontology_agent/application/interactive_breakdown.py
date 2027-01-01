"""分笔核算的桌面投影。主体按差额判断，后续状态和联系人只沿着对应分笔的原始关系使用。"""

from collections import Counter
from dataclasses import dataclass, field, replace

from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .gap_evidence import GapEvidence
from .gap_reads import needs_check
from .interactive_values import (
    Record, SubjectTitles, _granted, business_columns, identity, lineage, link_origin, relation, role_of, shown, stamp,
    subject,
)
from .quantity_presentation import number
from .read_result import Finding, column_key


def location(node, col, value):
    """仅从已选业务列提取获准的定位文字。保留原列名，不把普通文本解释为特定岗位或地点。"""
    doc, ref = col.definition, DefinitionRef(*col.ref)
    scope = node.owner.detail.definition.get("scopedIdentifier") or {}
    if (not role_of(node, col) and doc["baseType"] == "string" and ref in node.permits_used[-1].right.display
            and not doc.get("filterable") and ref.ref != scope.get("code") and value and value.strip()):
        return f"{doc['name']} {value}"


@dataclass
class Progress:
    """分笔内沿原件去重。汇合到同一关联方时，仍逐一保留每笔确实经过的边。"""

    contacts: dict = field(default_factory=dict)
    titles: dict = field(default_factory=dict)
    fields: dict = field(default_factory=dict)
    forecasts: dict = field(default_factory=dict)
    deadlines: dict = field(default_factory=dict)
    locations: dict[str, None] = field(default_factory=dict)

    @property
    def names(self):
        """展示时合并称呼，判断两次跟进是否找同一方仍用原件和关系。"""
        return dict.fromkeys(name for names in self.contacts.values() for name in names)

    def record(self, report, fact, node, row, names, own, covered):
        """保留获准业务文本及时间用途。分笔和主体共用同一组已核对的重复列。"""
        who = subject(node, row.key)
        if names:
            self.contacts[who, node.via.link.ref] = names
        if not own and not names and node.display:
            named = any(c.definition.get("role") == "name" or DefinitionRef(*c.ref) in report.focus
                        for c in node.display)
            self.titles[who] = identity(report, node, row), named
        for col in business_columns(report, fact, row, node=node, covered=covered, supplemental=True):
            raw = row.properties.get(column_key(col))
            if raw is None or isinstance(raw, str) and not raw.strip():
                # 看不到原值不等于某个环节未发生。只在展开原件时显示该空列。
                continue
            doc, role = col.definition, role_of(node, col)
            ref = DefinitionRef(*col.ref)
            focus = ref in report.focus
            at = event_instant(raw) if doc["baseType"] == "timestamp" else None
            if at and role in ("forecast", "deadline") and ref in _granted(node):
                index = self.forecasts if role == "forecast" else self.deadlines
                index[who, col.ref] = doc["name"], raw
            if not focus and (doc["baseType"] == "date" or at and role not in ("forecast", "actualTime", "deadline")):
                continue
            value = shown(report, col, row.properties)
            self.fields[who, col.ref] = (doc["name"], value, role, at, focus)
            if place := location(node, col, raw):
                self.locations[place] = None

    def summary(self, report, part_name):
        """按时序保留最近实绩。已过去的预测和其他过程时刻仍在依据中，不用它们推断是否完成。"""
        latest = max((at for _, _, role, at, _ in self.fields.values() if at and role == "actualTime"), default=None)
        statuses, details = set(), {}
        for (who, _), (name, value, role, at, focus) in self.fields.items():
            if not focus:
                if role == "status" and value in statuses:
                    continue
                if role == "actualTime" and at != latest:
                    continue
                if role == "forecast" and at and at <= event_instant(report.intent.as_of):
                    continue
            if role == "status":
                statuses.add(value)
            details.setdefault(who, []).append(f"{name} {value}")
        # 同类对象有多笔时都要标明身份。单纯的中间编号只保留能辨识跟进对象的那一个。
        labels = {}
        counts = Counter(owner for owner, _ in self.titles)
        for who, (title, named) in self.titles.items():
            if named or not labels or counts[who[0]] > 1:
                labels[who] = title
        # 先选好称呼再去重，避免已借用的短名让位给下一层的中间编号。该层状态照常显示。
        labels = {who: title for who, title in labels.items() if title != part_name}
        for who in dict.fromkeys((*details, *labels)):
            yield "，".join(filter(None, (labels.get(who), *details.get(who, ()))))
        yield from self.names


@dataclass(frozen=True)
class Action:
    """可以单独引用的一项建议。催办时限按实际列和时刻核对，不能依赖显示名或分钟文本。"""

    text: str
    member: tuple = ()
    instants: tuple = ()
    warning: str = ""
    note_source: tuple = ()
    time_fields: tuple = ()

    @property
    def alert(self):
        """合并同一预警仍按两项原始时刻和列判断。另行核对时间差时还需各自的对象键。"""
        return tuple((column.ref, at) for _, column, at in self.instants) if self.warning else ()


def _stages(report, measured, main):
    """只认这笔核算按明细边实际选取的时序列。按发布顺序给出候选，签发后才可用获准的列名。"""
    rule = measured.binding.rule
    owner = rule.detail_link.target
    columns = {c.ref.ref: c for group in main.sources if group.around == rule.detail_link for c in group.select
               if c in measured.binding.detail_select and c not in (
                   owner.primary_key, rule.detail_subject_key, rule.detail_parent_key,
               )}
    refs, names = [], []
    for key in measured.definition.definition["measure"].get("timestamps", ()):
        col = columns.get(key)
        if not col or col.definition["baseType"] != "timestamp" or owner.detail.ref not in col.requires:
            continue
        refs.append((owner.detail.ref, col.ref))
        if refs[-1] in getattr(report, "time_fields", ()):
            names.append(col.definition["name"])
    return tuple(refs), "、".join(names)


@dataclass
class Parts:
    """已核分笔及各自的补查信息。同一对象可以服务多笔，已完成分笔不参与催办。"""

    proof: Finding
    check: GapEvidence
    key: str | int
    titles: SubjectTitles
    progress: dict = field(default_factory=dict)

    def keys(self, path):
        """沿真实归属边找到已核分笔。重复经过同一条边时，不能任选一层认领后续状态。"""
        origin = self.proof.result
        matches = [(n, rows) for n, rows in path if n.via == origin.via]
        if len(matches) != 1:
            return ()
        keys = {r.key for r in matches[0][1] if self.key in r.origins}
        return tuple(p.key for p in self.check.parents if p.key in keys)

    def include(self, report, fact, node, row, names, covered):
        """选中的状态、位置与时点归到该笔。已结清分笔不参与跟进，完整记录仍在依据中。"""
        keys = self.keys(lineage(node, (row.key,)))
        if not keys:
            return False
        spec = self.proof.breakdown.definition.definition["measure"]["baseline"]
        own = node.via == self.proof.result.via
        if own:
            covered = (*covered, spec["quantity"], spec["unit"])
        for part in self.check.parents:
            if part.key in keys and needs_check(part):
                progress = self.progress.setdefault(part.key, Progress())
                progress.record(report, fact, node, row, names, own, covered)
        return True

    def _name(self, part):
        """分笔明细、算式与建议共用同一称呼，借名原件随本笔判断展开。"""
        node = self.proof.result
        row = next(row for row in node.rows if row.key == part.key)
        return self.titles.name(node, row), self.titles.evidence(node, row)

    def statement(self, report, line, main):
        """分笔只列待核、未齐与超额。计算和已结清分笔留在同一结论的依据中。"""
        node = self.proof.result
        what = relation(node)
        records, notes, formulas, gaps = [], [], [], []
        spec = self.proof.breakdown.definition.definition["measure"]["baseline"]
        label = next(c.definition["name"] for c in node.columns if c.ref.ref == spec["quantity"])
        if not self.check.parents:
            if self.check.gap:
                gaps.append(f"{what}还没核全，无法确定差额落在哪一笔。")
            else:
                notes.append(f"未查到对应的{what}。")
                records.append(Record(what, (("核对结果", "0 条"),), "已按本笔编号和所属范围独立查空。",
                                      link_origin(node, self.key)))
                formulas.append(f"逐键核对{what}，完整返回 0 条")
        for part in self.check.parents:
            name, proof = self._name(part)
            records.extend(proof)
            values, facts = [], []
            if part.baseline is not None and part.unit:
                values.append((label, f"{number(part.baseline)} {part.unit}"))
            if part.eligible is False:
                values.append(("计入条件", "不符合"))
                if part.baseline is not None and part.unit:
                    facts.append(f"{label} {values[0][1]}")
                facts.append("不符合计入条件，未计入")
            elif part.gap or part.difference is None:
                reason = "单位不一致" if part.gap == "unit_mismatch" else "计入依据不全"
                facts.append(f"{reason}，未算分笔差额")
                gaps.append(f"{name} {facts[-1]}。")
            else:
                values.extend((("已计入", f"{number(part.included)} {part.unit}"),
                               ("差额", f"{number(part.difference)} {part.unit}")))
                formulas.append(f"{name}，{number(part.baseline)} − {number(part.included)} = "
                                f"{number(part.difference)} {part.unit}")
                if part.difference:
                    facts.append(("还差 " if part.difference > 0 else "超出 ") +
                                 f"{number(part.difference.copy_abs())} {part.unit}")
            records.append(Record(f"{what} · {name}", tuple(values), "按归属和发布条件核对计入量。",
                                  (node.via.link.ref, self.key, part.key), subject(node, part.key)))
            if facts:
                if progress := self.progress.get(part.key):
                    facts.extend(progress.summary(report, name))
                notes.append("，".join((name, *facts)) + "。")
        if delta := self.check.difference:
            if delta > 0:
                notes.append(f"还有 {number(delta)} {main.unit}未对应到{what}。")
            else:
                notes.append(f"各笔{label}合计比基准多 {number(delta.copy_abs())} {main.unit}。")
            terms = " + ".join(number(p.baseline) for p in self.check.parents)
            formulas.append(f"{number(main.baseline)} − ({terms}) = {number(delta)} {main.unit}")
        detail = "".join(notes)
        fields = ((what, detail),) if detail else ()
        return replace(line, text=line.text + detail, evidence=tuple(dict.fromkeys((*line.evidence, *records))),
                       fields=(*line.fields, *fields), embedded_fields=fields, lead="" if detail else line.lead,
                       formula="。".join((line.formula.rstrip("。"), *formulas)) + "。",
                       gap=line.gap + "".join(gaps))

    def pending(self, members=()):
        """生成建议和收起重复提醒共用实际选中的待办分笔。"""
        for part in self.check.parents:
            if needs_check(part) and (not members or subject(self.proof.result, part.key) in members):
                yield part, self.progress.get(part.key, Progress())

    def actions(self, report, main, deadlines, measured, members=()):
        """每个分笔和未归属差额各给一项建议。点选只覆盖该笔，不能顺带催办整组。"""
        what = relation(self.proof.result)
        owner = measured.source.original.owner.detail.ref
        unassigned = ((owner, self.key), owner)
        if not self.check.parents:
            if members:
                return
            if self.check.gap:
                yield Action(f"核对{what}的关联记录，找出差额对应的分笔")
            else:
                yield Action(f"确认这 {number(main.difference)} {main.unit}对应的{what}和预计补齐时间",
                             note_source=unassigned)
            return
        if not members and self.check.difference and self.check.difference > 0:
            yield Action(f"落实剩余 {number(self.check.difference)} {main.unit}的{what}安排和预计补齐时间",
                         note_source=unassigned)
        measure = measured.definition.definition["measure"]["name"]
        fields, stages = _stages(report, measured, main)
        now = event_instant(report.intent.as_of)
        for part, progress in self.pending(members):
            names = "、".join(progress.names)
            who = f"向{names}" if names else ""
            name, _ = self._name(part)
            details = dict.fromkeys(value for _, value, role, _, _ in progress.fields.values() if role == "status")
            has_status = bool(details)
            details.update(progress.locations)
            limits = deadlines | progress.deadlines
            source = next(iter(limits)) if len(limits) == 1 else ()
            # 预测可能只代表中间环节。保留列名，不把过期预测写成当前风险。
            late = ""
            instants = ()
            due_label, due = limits[source] if source else ("", None)
            if len(progress.forecasts) == 1:
                forecast, (label, when) = next(iter(progress.forecasts.items()))
                if event_instant(when) > now:
                    if due and event_instant(when) > event_instant(due):
                        instants = ((*source, event_instant(due)), (*forecast, event_instant(when)))
                        late = (f"。{label} {stamp(report, when)} 晚于{due_label} {stamp(report, due)}，"
                                f"{who}核实能否提前，尽早向协调方预警，赶不上时安排补足")
                    else:
                        details[f"{label} {stamp(report, when)}"] = None
            if details:
                name += f"（{'、'.join(details)}）"
            target = subject(self.proof.result, part.key)
            if part.eligible is not False and (part.gap or part.difference is None):
                action = f"{who}核对{name}的计入依据和单位"
                yield Action(action, target, instants, late, source if late else ())
                continue
            if part.eligible is False:
                amount = f"的 {number(part.baseline)} {part.unit}" if part.baseline is not None and part.unit else ""
                question = f"预计何时能符合“{measure}”的计入条件"
            else:
                amount = f"剩余的 {number(part.difference)} {part.unit}"
                question = f"预计何时能计入“{measure}”"
                if due and not late and event_instant(due) > now:
                    instants = ((*source, event_instant(due)),)
                    question = f"预计何时办妥，到 {stamp(report, due)} 有多少能计入“{measure}”"
            action = f"跟进{name}{amount}，"
            if has_status:
                action += "催办当前环节，"
            action += f"{'' if late else who}确认{question}"
            if stages:
                action += f"（按{stages}核对）"
            risk = late or part.difference is not None and part.difference > 0
            yield Action(action, target, instants, late, source if risk else (), fields)
