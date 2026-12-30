"""分笔核算的桌面投影。主体按差额判断，后续状态和联系人只沿着对应分笔的原始关系使用。"""

from collections import Counter
from dataclasses import dataclass, field, replace

from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .gap_evidence import GapEvidence
from .gap_reads import needs_check
from .interactive_values import (
    Record, SubjectTitles, business_columns, identity, lineage, link_origin, relation, role_of, shown, stamp, subject,
)
from .quantity_presentation import number
from .read_result import Finding, column_key


@dataclass
class Progress:
    """分笔内沿原件去重。汇合到同一关联方时，仍逐一保留每笔确实经过的边。"""

    contacts: dict = field(default_factory=dict)
    titles: dict = field(default_factory=dict)
    fields: dict = field(default_factory=dict)
    forecasts: dict = field(default_factory=dict)
    deadlines: dict = field(default_factory=dict)
    locations: dict[str, None] = field(default_factory=dict)

    def record(self, report, fact, node, row, names, own, covered):
        """保留获准业务文本及时间用途。分笔和主体共用同一组已核对的重复列。"""
        who = subject(node, row.key)
        self.contacts.update(dict.fromkeys(names))
        if not own and not names and node.display:
            named = any(c.definition.get("role") == "name" or DefinitionRef(*c.ref) in report.focus
                        for c in node.display)
            self.titles[who] = identity(report, node, row), named
        display = node.permits_used[-1].right.display
        scope = node.owner.detail.definition.get("scopedIdentifier") or {}
        for col in business_columns(report, fact, row, node=node, covered=covered, supplemental=True):
            raw = row.properties.get(column_key(col))
            if raw is None or isinstance(raw, str) and not raw.strip():
                # 看不到原值不等于某个环节未发生。只在展开原件时显示该空列。
                continue
            doc, role = col.definition, role_of(node, col)
            ref = DefinitionRef(*col.ref)
            focus = ref in report.focus
            at = event_instant(raw) if doc["baseType"] == "timestamp" else None
            if at and role in ("forecast", "deadline"):
                index = self.forecasts if role == "forecast" else self.deadlines
                index[who, col.ref] = doc["name"], raw
            if not focus and (doc["baseType"] == "date" or at and role not in ("forecast", "actualTime", "deadline")):
                continue
            value = shown(report, col, row.properties)
            self.fields[who, col.ref] = (doc["name"], value, role, at, focus)
            # business_columns 已排除主键、桥接键和编码角色。仅取展示许可中的普通文本，
            # 不把未标角色的限定编号、筛选键或临时补读的其他列带进建议。
            if (not role and doc["baseType"] == "string" and ref in display
                    and not doc.get("filterable") and ref.ref != scope.get("code")):
                self.locations[f"{doc['name']} {value}"] = None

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
        yield from self.contacts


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
        fields = ((what, "".join(notes)),) if notes else ()
        return replace(line, text=line.text + "".join(notes), evidence=tuple(dict.fromkeys((*line.evidence, *records))),
                       fields=(*line.fields, *fields), lead="" if notes else line.lead,
                       formula="。".join((line.formula.rstrip("。"), *formulas)) + "。",
                       gap=line.gap + "".join(gaps))

    def action(self, report, main, deadlines):
        """只指出应核实的下一步。缺少分笔时不把已结清记录中的关联方当成待办责任人。"""
        what = relation(self.proof.result)
        if not self.check.parents:
            if self.check.gap:
                return f"核实{what}是否完整"
            return f"确认这 {number(main.difference)} {main.unit}的{what}安排"
        actions = []
        if self.check.difference and self.check.difference > 0:
            actions.append(f"落实剩余 {number(self.check.difference)} {main.unit}的{what}安排")
        for part in self.check.parents:
            if not needs_check(part):
                continue
            progress = self.progress.get(part.key, Progress())
            names = "、".join(progress.contacts)
            who = f"向{names}" if names else ""
            name, _ = self._name(part)
            details = dict.fromkeys(value for _, value, role, _, _ in progress.fields.values() if role == "status")
            details.update(progress.locations)
            if details:
                name += f"（{'、'.join(details)}）"
            if part.eligible is False:
                action = f"{who}核实{name}的计入条件及后续安排"
            elif part.gap or part.difference is None:
                action = f"{who}核对{name}的计入依据和单位"
            else:
                action = f"{who}确认{name}还差的 {number(part.difference)} {part.unit}如何跟进"
            # 预测可能只代表中间环节。只在字段可唯一对应、预测未过期且确实晚于时限时写明比较。
            limits = (*deadlines, *progress.deadlines.values())
            if len(limits) == 1 and len(progress.forecasts) == 1:
                label, when = next(iter(progress.forecasts.values()))
                due_label, due = limits[0]
                if event_instant(when) > max(event_instant(due), event_instant(report.intent.as_of)):
                    action += f"，{label} {stamp(report, when)} 晚于{due_label} {stamp(report, due)}，核实能否提前或另作安排"
            actions.append(action)
        return "。建议".join(actions)
