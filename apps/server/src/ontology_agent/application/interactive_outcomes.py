"""按已核主体和实际关联整理判断、明细与建议。只读报告中的原件，不重新查数或让模型补写事实。"""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import pairwise

from ontology_agent.adapters.platform import DefinitionDetail
from ontology_agent.agent.grounding import link_ends
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .derive_facts import Compared, Evaluated, Measured
from .gap_reads import needs_check
from .interactive_breakdown import Action, Parts, location
from .interactive_comparisons import _amount, show_comparison
from .interactive_values import (
    AdviceSource, Statement, SubjectTitles, _granted, business_columns, cells, focused_labels, identity, lineage,
    link_origin, relation, role_of, sentence, show_measure, show_row, show_rule, show_selection, show_set, shown, sources,
    stamp, subject, visible,
)
from .local_names import OutputRef
from .measure_lookup import key as business_key, rows
from .object_sets import ObjectSet
from .path_names import single_valued
from .quantity_presentation import number
from .read_result import Finding, chain, column_key, relied_on
from .successor_goals import _party_name


def party_names(report, node, row):
    """只有实际关联且核准人员或组织用途的名称可以作为联系线索。普通关联不表示责任。"""
    right = node.permits_used[-1].right
    if not node.via or not getattr(right, "party_names", ()):
        return ()
    docs = {DefinitionRef(*d.ref): d.definition for d in report.definitions}
    if not _party_name(DefinitionRef(*node.owner.detail.ref), right, docs):
        return ()
    names = {ref for ref, _ in right.party_names}
    return tuple(f"{relation(node)} {raw}" for col in node.display if DefinitionRef(*col.ref) in names
                 and isinstance(raw := row.properties.get(column_key(col)), str) and raw.strip())


@dataclass
class Outcome:
    """一笔判断或同一组的核算。按实键和边保存附带的列，不能按文字相同合并两笔。"""

    fact: Finding
    line: Statement
    details: dict = field(default_factory=dict)
    highlights: dict = field(default_factory=dict)
    focused: dict = field(default_factory=dict)
    primary: Statement | None = None
    contacts: dict = field(default_factory=dict)
    statuses: dict = field(default_factory=dict)
    locations: dict = field(default_factory=dict)
    deadlines: dict = field(default_factory=dict)
    missing: list = field(default_factory=list)
    parts: Parts | None = None
    selection_covered: bool = False

    @cached_property
    def measurement(self):
        """本笔核量和实际跟进量。发布了扣减口径时只跟进扣减后的余额。"""
        data = self.fact.result
        item = next(i for i in data.evidence.items if i.key == self.line.subjects[0][1])
        return item, item.balance if data.binding.rule.balance else item.difference

    @cached_property
    def settled(self):
        """本笔已计入的明细和已结清的分笔不解释剩余差额。相同实键在另一目标下须按其口径重判。"""
        data = self.fact.result
        if not isinstance(data, Measured) or not data.evidence.items:
            return set()
        key = self.line.subjects[0][1]
        item, _ = self.measurement
        owner = data.binding.rule.detail_link.target.detail.ref
        done = {(owner, d.row.key) for d in item.decisions if d.included and d.row.origin == key}
        if self.parts:
            done.update(subject(self.parts.proof.result, p.key) for p in self.parts.check.parents if not needs_check(p))
        return done

    @cached_property
    def timing(self):
        """保留触发提醒的两个原始时刻和时间用途，合并时不能只看显示出来的截止时间。"""
        data = self.fact.result
        key = self.line.subjects[0][1]
        return _rule_times(self, next(i for i in data.items if i["key"] == key))

    @cached_property
    def comparison(self):
        """用本条共同来源找到两侧参与核算的原件，不能把共同来源当成时点的属主。"""
        return next((i for i in self.fact.result.items
                     if tuple((i.owner.detail.ref, k) for k in i.keys) == self.line.subjects), None)

    def covered_columns(self, node, row, own):
        """只收起按实键核准、已在判断中给出的原值。不同用途的同值列仍分别列出。"""
        result = self.fact.result
        if own and isinstance(result, Measured):
            return (result.binding.rule.baseline.ref.ref,)
        if self.line.identity_columns:
            target = subject(node, row.key)
            return tuple(column for member, column in self.line.identity_columns if member == target)
        if isinstance(result, Compared) and (result.time_difference or result.op in ("equal", "coverage")):
            for item in result.items:
                if item.gap or self.line.subjects != tuple((item.owner.detail.ref, k) for k in item.keys):
                    continue
                operands = zip(self.fact.operands, (item.left, item.right), strict=True)
                # 只在右侧确为一份共用量时收起已给出的原值。左侧的单笔原值不等于合计。
                return tuple(
                    column.ref.ref for side, (column, values) in enumerate(operands)
                    if isinstance(column, DefinitionDetail)
                    and (result.op != "coverage" or side == 1 and len(values) == 1)
                    and any(
                        v.owner == node.owner and v.key == row.key and v.value == row.properties.get(column_key(column))
                        for v in values
                    )
                )
        if not isinstance(result, Evaluated):
            return ()
        key = self.line.subjects[0][1]
        item = next((i for i in result.items if i["key"] == key), None)
        if item is None:
            return ()
        values = row.properties
        covered = []
        for name, spec in result.rule.rule["inputs"].items():
            source = spec.get("source", {})
            ref = source.get("property") if own else source.get("aggregate", {}).get("value")
            if not ref or ref.partition(".")[0] != node.owner.name:
                continue
            actual = item["inputs"][name].get("value")
            if actual and event_instant(actual) == event_instant(values.get(ref.partition(".")[2])):
                covered.append(ref)
        return covered

    def _follow_up(self, node, row, index, title, columns):
        """行可用于后续核实时，才采纳发布的状态和时限。任何文字都不能自行解释为已完成。"""
        for col in columns:
            raw = row.properties[column_key(col)]
            role = role_of(node, col)
            if role == "status" and type(raw) is str and raw.strip():
                self.statuses[index, col.ref] = (title, col.definition["name"], raw)
            if (role == "deadline" and col.definition["baseType"] == "timestamp" and event_instant(raw)
                    and DefinitionRef(*col.ref) in _granted(node)):
                self.deadlines[subject(node, row.key), col.ref] = col.definition["name"], raw

    def include(self, report, fact, node, row, anchor, parents, adjacent, active, *, titles, follow=True):
        """只追加这笔的所选列和真实关系。补查复用原对象时，同一列只出现一次。"""
        if self.line.matched:
            return
        target = subject(node, row.key)
        via = node.via
        index = (target, via.link.ref if via else None, parents)
        own = target == anchor
        separate = node is fact.result and fact.handle in report.requested and not own
        columns = visible(report, fact, node)
        covered = list(self.covered_columns(node, row, own))
        # 直接交付明细或点明某列时保留原值。仅能证明已计入的记录仍不能成为催办对象或时限来源。
        if not active:
            if not separate:
                return
            if fact.handle != report.requested[0]:
                if not any(DefinitionRef(*c.ref) in report.focus for c in (*node.display, *columns)):
                    return
                covered.extend(c.ref.ref for c in columns if DefinitionRef(*c.ref) not in report.focus)
        name = title = titles.name(node, row)
        if via and not own:
            title = f"{relation(node)} {title}"
        if adjacent:
            covered.extend(c.ref.ref for c in columns if c.definition["baseType"] in ("string", "integer")
                           and not role_of(node, c) and row.properties[column_key(c)] in adjacent)
        if isinstance(self.fact.result, Compared):
            # 多个对账项共用两侧来源时，另一项的对账键也只属于原件。
            covered.extend(c.ref.ref for f in report.facts if isinstance(f.result, Compared) and f.result.op == "equal"
                           for c in f.operands if isinstance(c, DefinitionDetail))
        names = ()
        if active:
            names = party_names(report, node, row)
            if self.parts and self.parts.include(report, fact, node, row, names, covered):
                return
            if not follow and not own:
                # 另一分支的状态或联系人也不能写进整笔的兼容正文。原件由调用方另行挂接。
                return
            if follow and names and not own:
                self.contacts[index] = names
            if follow and (own or names or not isinstance(self.fact.result, Evaluated)):
                self._follow_up(node, row, index, title, columns)
        # 点名只改变展示顺序。已结清分支、归属不明的关联和隐式读取的内部列均不提升。
        focus = set(report.focus).intersection(fact.columns) if active and (own or follow) else set()
        labeled = target in self.line.named_sources
        labels = tuple(focused_labels(report, fact, node, row, adjacent)) if focus and not own and not labeled else ()
        for ref, value in labels:
            if value != self.line.title:
                self.focused[relation(node), value] = report.focus.index(ref)
        selected = business_columns(report, fact, row, node=node, covered=covered, supplemental=True)
        fields = []
        for col in selected:
            role = role_of(node, col)
            ref = DefinitionRef(*col.ref)
            doc = col.definition
            pointed = ref in focus
            if (not pointed and not role and doc["baseType"] == "string" and doc.get("filterable")
                    and not doc.get("searchable")):
                continue
            if not pointed and isinstance(self.fact.result, (Evaluated, Measured)):
                # 辅助查询的过程列和关联键留在原件。表格优先保留与本笔直接相关的状态、量和位置。
                if not role and not doc.get("searchable") and ref not in node.permits_used[-1].right.display:
                    continue
                if role in ("actualTime", "plannedTime", "forecast") and ref not in report.focus:
                    continue
            pair = (doc["name"], shown(report, col, row.properties))
            fields.append(pair)
            if active and follow and not role:
                if place := location(node, col, row.properties.get(column_key(col))):
                    self.locations[place] = None
            if pointed:
                self.focused[pair] = report.focus.index(ref)
            elif active and (own and role in ("quantity", "status") or not role and not doc.get("filterable")
                             or role == "status" and isinstance(self.fact.result, Compared) and self.fact.result.op == "equal"
                             or self.fact.selection and ref in report.focus and role in ("plannedTime", "deadline")):
                self.highlights[index, col.ref] = pair
        if active and follow and not own and not labels and not labeled and name != self.line.title and (
            names or node.owner.detail.definition.get("scopedIdentifier") and titles.named(node, row)
        ):
            self.highlights[index, "label"] = (relation(node), name)
            self.attach(titles.evidence(node, row))
        if own and isinstance(self.fact.result, ObjectSet):
            listed = tuple(cells(report, self.fact, row, node=node))
            fields = tuple(pair for pair in fields if pair not in listed)
        if not fields and not separate and not names and not labels:
            return
        # 量差已在两侧列过原值。身份比较只列了对象，还要给出各自已查到的状态。
        if isinstance(self.fact.result, Compared) and (
            fact.handle in self.fact.requires or fact.breakdown and fact.requires[1] in self.fact.requires
        ):
            if self.fact.result.op != "equal" or not fields:
                return
            if via and node is fact.result and not any(self.fact.operands) and not self.line.gap:
                roles = {relation(f.result) for f in report.facts if f.handle in self.fact.requires}
                if len(roles) == 2:
                    title = relation(node)
        # 单笔可能沿已核单值关系借用同一个短名。省去重复称呼，关联字段和来源仍逐笔保留。
        label = "" if len(self.line.subjects) == 1 and (own or title == self.line.title) else title
        if label and label != relation(node):
            self.attach(titles.evidence(node, row))
        if index not in self.details:
            self.details[index] = (label, [])
        self.details[index][1].extend(fields)

    def attach(self, proof):
        if proof:
            self.line = replace(self.line, evidence=tuple(dict.fromkeys((*self.line.evidence, *proof))))

    def statement(self):
        """把补充事实置于对应判断之后，跨主体的相同值不参与去重。"""
        line = self.line
        main = self.primary or line
        focus = tuple(sorted(self.focused, key=self.focused.get))
        raw_first = self.primary is not None or isinstance(self.fact.result, ObjectSet)
        ordered = (*focus, *main.fields, *line.fields) if raw_first else (*line.fields, *focus)
        fields = tuple(dict.fromkeys((*ordered, *self.highlights.values())))
        # 单笔的主句与多笔的表格共享重点列。主目标是原值时，不让后附判断取代它。
        if focus or self.primary:
            extra = tuple(pair for pair in focus if pair not in main.fields)
            lead = (main.lead or main.text) + (sentence("", extra) if extra else "")
            highlight = fields[0] if raw_first and fields else line.highlight
            # 只有主句实际采用了这份正文，才可认定其中的表格字段已展示。
            line = replace(line, lead=lead, highlight=highlight,
                           embedded_fields=() if main.lead else main.embedded_fields)
        if isinstance(self.fact.result, Evaluated):
            # 条件、上游原值和过程时点已随证据归档，避免在每次判断后重新展开整条路径。
            more = tuple(pair for pair in fields if pair not in line.fields)
            return replace(line, fields=fields, text=line.text + (sentence("", more) if more else ""))
        if self.fact.selection and self.line.title and fields:
            return replace(line, text=sentence(line.title, fields), fields=fields)
        parts = [self.line.text]
        for label, values in self.details.values():
            pairs = [f"{k} {v}" for k, v in dict.fromkeys(values)]
            text = "，".join(filter(None, (label, *pairs)))
            if text:
                parts.append(text + "。")
        return replace(line, text="".join(parts), fields=fields)


def _upstream(outcomes):
    """逐笔登记实有上游。一条关联可服务多笔，只有实际从同一上游读出的关联方才可共用。"""
    result = defaultdict(list)
    for outcome in outcomes:
        if outcome.line.matched or len(outcome.line.subjects) != 1:
            continue
        target, = outcome.line.subjects
        node = outcome.fact.original
        if node is None or node.owner.detail.ref != target[0] or node.parent is None:
            continue
        for layer, rows in lineage(node, (target[1],)):
            if layer is not node:
                for row in rows:
                    result[subject(layer, row.key)].append((target, outcome))
    return result


def _owners(candidates, raw, origin):
    """从某个结果继续查，只把新事实交给对应目标。共用主体时，比较仅保留它的操作数和直接补查。"""
    direct = [o for o in candidates if o.fact.handle == origin]
    inputs = [o for o in candidates if raw.handle in o.fact.requires]
    independent = [o for o in candidates if not isinstance(o.fact.result, Compared)]
    return direct or inputs or independent or candidates


def _targets(levels, index, raw, origin):
    """补查落到最近的独立判断，也沿真实归属边回到上游分笔。只共享上游的旁支不能据此串接。"""
    matches = []
    for node, records in levels:
        nearest = not matches
        for row in records:
            target = subject(node, row.key)
            candidates = index.get(target, ())
            owners = _owners(candidates, raw, origin) if nearest else ()
            for outcome in candidates:
                if any(o is outcome for o in owners) or outcome.parts and outcome.parts.keys(levels):
                    matches.append((target, target, outcome))
    return matches


def _back(edge):
    return "reverse" if edge.direction == "forward" else "forward"


def _single_origins(path):
    """从判断主体逆着查询来路回看。只命中一行不代表反向单值，尤其不能据此把分笔当作整笔。"""
    for (node, records), (parent, origins) in pairwise(path):
        if (len(records) != 1 or len(records[0].origins) != 1 or len(origins) != 1
                or not single_valued(node.via.link.definition, _back(node.via))):
            break
        yield subject(parent, origins[0].key)


def _covered_children(node, records, parents, settled):
    """这条路径须覆盖每个来路的全部待跟进分支。子集与补列会沿用原页，不能只数当前命中的行。"""
    children = {r.key for r in records if parents.intersection(r.origins) and subject(node, r.key) not in settled}
    if not children or not parents.issubset(k for r in records if r.key in children for k in r.origins):
        return set()
    if not single_valued(node.via.link.definition, node.via.direction):
        group = node.groups[len(node.parent.groups)]
        for row in rows(group):
            if business_key(group.start, row["from"]) in parents:
                key = business_key(node.owner, row["key"])
                if key not in children and subject(node, key) not in settled:
                    return set()
    return children


def _advice_scope(current, target, via, path):
    """整笔只借用能代表本笔的关联。经分支汇合的同一方须覆盖所有待办，分笔本身仍单独跟进。"""
    if not isinstance(current.fact.result, Measured):
        return None
    if via != target and via not in _single_origins(lineage(current.fact.original, (target[1],))):
        return set()
    anchors = [i for i, (node, records) in enumerate(path) if any(subject(node, r.key) == via for r in records)]
    if len(anchors) != 1:
        return {target}
    start, = anchors
    allowed = {via, *_single_origins(path[start:])}
    parents = {via[1]}
    for layer, records in reversed(path[:start]):
        parents = _covered_children(layer, records, parents, current.settled)
        if not parents:
            break
        if len(parents) == 1:
            allowed.add(subject(layer, next(iter(parents))))
    return allowed


def _links(report, raw, index, outcomes, facts, adjacent, *, titles=None):
    """按实际来源逐笔附加原件。没有实际交点的补查独立列出，不能给另一笔指定联系人。"""
    titles = titles or SubjectTitles(report)
    explicit = raw.handle in report.requested
    node = raw.result
    upstream = _upstream(outcomes) if explicit else {}
    origin = raw
    while isinstance(origin.result, ObjectSet) and origin.requires:
        origin = facts[origin.requires[0]]
    for row in node.rows:
        levels = tuple(lineage(node, (row.key,)))
        matched = _targets(levels, index, raw, origin.handle)
        # 查到同一上游本身，或从它直接读到有用途许可的关联方。不能把其他共同上游的旁支并入。
        if not matched and upstream:
            origins = (subject(node, row.key),)
            if party_names(report, node, row):
                origins = tuple(subject(node.parent, k) for k in row.origins)
            matched = [(target, via, current) for via in origins for target, current in upstream.get(via, ())]
        if not matched and explicit:
            if raw.selection and node.owner == origin.original.owner and not visible(report, raw, node):
                # 名单已列出每个命中对象。没有补充字段时不再逐条重复相同标题。
                continue
            target = subject(node, row.key)
            current = Outcome(raw, show_row(report, raw, row, titles=titles))
            outcomes.append(current)
            index[target].append(current)
            matched = [(target, target, current)]
        for target, via, current in matched:
            if (raw.handle == report.requested[0] and target == subject(node, row.key)
                    and isinstance(current.fact.result, Evaluated) and visible(report, raw, node)):
                primary = show_row(report, raw, row, titles=titles)
                if primary.fields:
                    current.primary = primary
                    current.attach(primary.evidence)
            path = tuple(lineage(node, (row.key,), via)) if len(matched) > 1 or target != via else levels
            allowed = _advice_scope(current, target, via, path)
            # 规则与核算可能从两端读到同一条明细。仅沿本笔的真实上游检查计入结果，
            # 不根据状态文字或另一目标下碰巧相同的编号隐藏未处理项。
            counted = set()
            if isinstance(current.fact.result, Evaluated):
                for layer, records in path:
                    for record in records:
                        for owner in index.get(subject(layer, record.key), ()):
                            if isinstance(owner.fact.result, Measured):
                                counted.update(owner.settled)
                if (subject(node, row.key) in counted and current.fact.handle != report.requested[0]
                        and current.line.gap and not current.fact.subset):
                    # 这只说明原件已计入，不能据此宣称整笔已经结清。辅助规则没有任何已知输出时，
                    # 该项随原件展开。缺项仍按原判断口径汇总，主问题和有确定结果的判断保持独立。
                    item = next(i for i in current.fact.result.items if i["key"] == target[1])
                    if all(v.get("unknown") or v.get("value") is None for v in item["outputs"].values()):
                        current.line = replace(current.line, supporting=True)
            # 历史明细的后继不能成为待跟进线索。共享终点另有待办来路时仍可用于那一笔。
            previous = None
            for layer, records in reversed(path):
                pending = set()
                for record in records:
                    member = subject(layer, record.key)
                    parents = tuple(k for k in record.origins if previous is None or k in previous)
                    active = member not in current.settled and member not in counted and (
                        member == target or previous is None or bool(parents)
                    )
                    if active:
                        pending.add(record.key)
                    current.include(report, raw, layer, record, target, parents, adjacent.get(member, ()), active,
                                    titles=titles, follow=allowed is None or member in allowed)
                previous = pending
            if raw.handle != current.fact.handle:
                current.attach(sources(report, node, (row.key,), fact=raw, anchor=via))
    return origin.handle


def _missing_links(report, paths, index, outcomes, titles):
    """等各路径主体就位后再合并缺项。无独立主项时仍按主体、关联、方向和缺项原因保留一条。"""
    standalone = {}
    for raw, origin in paths:
        if raw.handle not in report.requested and not any(n.gaps for n in chain(raw.result)):
            continue
        for line in show_set(report, raw, gaps_only=True, titles=titles):
            target = line.subjects[0] if line.subjects else None
            proof = line.evidence[-1]
            if target in index:
                candidates = index[target]
                # 原关联报告仍在档案中。只收起同一主体、同一归属边上已由独立空页解决的未决。
                if any(o.parts and not o.parts.check.gap and not o.parts.check.parents
                       and proof.origin == link_origin(o.parts.proof.result, target[1])
                       for o in candidates):
                    continue
                for current in _owners(candidates, raw, origin):
                    # 同一条缺失的边可能出现在多条路径中，按真实主体和关联去重，保留不同边。
                    if proof in current.line.evidence:
                        current.attach(line.evidence)
                        continue
                    current.line = _merge(current.line, line)
                    current.missing.append(proof.title)
            elif target and (target, proof) in standalone:
                standalone[target, proof].attach(line.evidence)
            else:
                current = Outcome(raw, line)
                outcomes.append(current)
                if target:
                    standalone[target, proof] = current


def _merge(first, second):
    """同一笔的关联缺项随判断交付。不同目标各自保留完整的来源和建议。"""
    # 只有每条缺项都有可汇总的原因时，才能用计数代替两条原文。
    counted = all(not line.gap or line.limits for line in (first, second))
    return replace(first, text="".join(dict.fromkeys((first.text, second.text))),
                   evidence=tuple(dict.fromkeys((*first.evidence, *second.evidence))),
                   formula="。".join(dict.fromkeys(x.rstrip("。") for x in (first.formula, second.formula))) + "。",
                   limits=(*first.limits, *second.limits) if counted else (),
                   gap=first.gap + second.gap, local_limit=None if second.gap else first.local_limit)


def _rule_times(outcome, item):
    """规则原件的最大值只在已核时间用途下比较。预测不冒充实绩，也不假定任一输出为肯定。"""
    data = outcome.fact.result
    related = data.related
    if not related or item["outputs"][related.output].get("value") is not True:
        return None
    inputs = data.rule.rule["inputs"]
    docs = {DefinitionRef(*d.ref): d.definition for d in data.definitions}
    roles = {}
    for key in (related.left, related.right):
        agg = inputs[key]["source"]["aggregate"]
        ref = next(r for r in docs if r.ref == agg["value"] and r.kind == "property")
        # 执行时已按完整目录核过用途，回看只有实际引用的定义，不能要求其他获准列也在本次原件中。
        supplied = dict(data.grants[agg["objectType"]].time_roles)
        roles[key] = docs[ref].get("role", supplied.get(ref))
    if roles[related.left] not in ("deadline", "plannedTime") or roles[related.right] not in ("forecast", "actualTime"):
        return None
    pair = tuple((inputs[key]["source"]["aggregate"]["value"], event_instant(item["inputs"][key]["value"]))
                 for key in (related.left, related.right))
    return item["inputs"][related.left]["value"], roles[related.left], roles[related.right], pair


def _rule_instants(outcome):
    """关联最大值不带实键。只有规则主体沿原查询的直接边反查唯一，才能认领这笔上游的时刻。"""
    data = outcome.fact.result
    node = outcome.fact.original
    parent = next(_single_origins(lineage(node, (outcome.line.subjects[0][1],))), None)
    if not parent or node.via.link.ref not in data.rule.function.requires:
        return
    ends = link_ends(node.via.link.definition, node.owner.name, node.parent.owner.name, None)
    for key, (field, at) in zip((data.related.left, data.related.right), outcome.timing[3], strict=True):
        via = data.rule.rule["inputs"][key]["source"]["aggregate"]
        if via["objectType"] == node.parent.owner.name and (_back(node.via), via["link"]) in (ends or ()):
            column = next(r for r in data.rule.function.requires if r.kind == "property" and r.ref == field)
            yield parent, column, at


def _step(report, outcome):
    """只根据该笔已核事实提出下一步，不能把未核数量写成确定差额或已分配量。"""
    fact, line = outcome.fact, outcome.line
    data = fact.result
    if line.matched or not line.subjects:
        return None
    key = line.subjects[0][1]
    contacts = dict.fromkeys(name for names in outcome.contacts.values() for name in names)
    who = "向" + "、".join(contacts) if contacts else ""
    if isinstance(data, Compared):
        item = outcome.comparison
        if not item or item.gap:
            return None
        if data.op == "coverage" and item.right:
            available = _amount(item.right)
            if available != "0":
                return f"确认这 {available} {item.unit} 中有多少可供{line.title or '本组'}使用", None
        if data.op == "equal" and item.value is False:
            node = getattr(fact, "comparison_source", None)
            title = line.title
            if not title and node:
                title = next((identity(report, node, r) for r in node.rows if r.key == key), "")
            labels = line.highlight[1] if line.highlight else "两项记录"
            return f"{who}核对{title}的{labels}，查明差异原因", None
        return None

    node = data if isinstance(data, ObjectSet) else data.source.original
    row = next((r for r in node.rows if r.key == key), None)
    if not row:
        return None
    title = line.title or identity(report, node, row)
    limit = next(iter(outcome.deadlines.values())) if len(outcome.deadlines) == 1 else None
    deadline = limit[1] if limit else None
    details = dict.fromkeys(value for _, _, value in outcome.statuses.values())
    details.update(outcome.locations)
    if details:
        title += f"（{'、'.join(details)}）"
    if isinstance(data, Measured):
        item, amount = outcome.measurement
        if amount is None or amount <= 0:
            return None
        action = f"确认{title}还差的 {number(amount)} {item.unit}何时能补齐"
    elif isinstance(data, Evaluated):
        if not outcome.timing:
            return None
        limit, role, actual, pair = outcome.timing
        if actual == "forecast" and pair[1][1] <= event_instant(data.as_of):
            return None
        deadline = limit if role == "deadline" else None
        when = stamp(report, limit)
        action = (f"确认{title}能否提前至 {when}，若赶不上，落实备选安排"
                  if actual == "forecast" else f"核对{title}超过 {when} 的原因及影响范围")
    elif outcome.missing:
        action = f"核对{title}的{'、'.join(dict.fromkeys(outcome.missing))}是否已登记关联"
    elif outcome.statuses or outcome.contacts:
        action = f"确认{title}还有哪些待办、预计何时处理"
    else:
        return None
    return who + action, deadline


def _action_links(steps):
    """按实际归属和方向登记可执行的判断。可从整笔查分笔，也可从分笔反查整笔。"""
    concrete = [o for o, step in steps if step and isinstance(o.fact.result, (Evaluated, Measured))]
    subjects = {o.line.subjects[0] for o in concrete}
    links = defaultdict(set)
    for outcome in concrete:
        node = outcome.fact.original
        if not (edge := node.via):
            continue
        target = outcome.line.subjects[0]
        row = next(r for r in node.rows if r.key == target[1])
        for key in row.origins:
            parent = subject(node.parent, key)
            if parent == target:
                continue
            links[parent, edge.link.ref, edge.direction].add(target)
            if parent in subjects:
                links[target, edge.link.ref, _back(edge)].add(parent)
    return links


def _specific_follow_up(outcome, links):
    """仅在同笔的已核归属边上已有分笔判断和行动时，收起笼统的整笔催办。独立联系人和分解仍保留。"""
    data = outcome.fact.result
    if not isinstance(data, Measured) or outcome.contacts or outcome.parts:
        return False
    rule = data.binding.rule
    target = outcome.line.subjects[0]
    for edge in (rule.parent_owner_link, rule.detail_link):
        if edge and links.get((target, edge.link.ref, edge.direction), set()) - outcome.settled:
            return True
    return False


def _follow_up_plan(report, steps):
    """按所选结果和实键解析范围。原记录、差额只能指向直接依赖的唯一判断，不能顺延到同名行。"""
    plan = dict(getattr(report, "follow_ups", ()))
    if not plan:
        return {}, set()
    direct, active, by_input = set(), set(), defaultdict(set)
    for outcome, step in steps:
        fact = outcome.fact
        if not isinstance(fact.result, (Measured, Evaluated)) or not outcome.line.subjects:
            continue
        member = outcome.line.subjects[0]
        direct.add((fact.handle, member))
        if step:
            active.add((fact.handle, member))
        for source in fact.requires:
            by_input[source, member].add(fact.handle)
        if outcome.parts:
            proof = outcome.parts.proof
            # 已结清的分笔也有真实的跟进结果。仅登记待办会让它被误判为缺少依据。
            for part in outcome.parts.check.parents:
                target = subject(proof.result, part.key)
                by_input[proof.requires[-1], target].add(proof.handle)
                if step and needs_check(part):
                    active.add((proof.handle, target))

    inferred, resolved = defaultdict(set), set()
    for fact in report.facts:
        if fact.handle not in plan or not fact.original:
            continue
        if fact.breakdown and not plan[fact.handle]:
            # 分解只对正差额查分笔。整组还包括由主量直接证实无需补足的主体。
            inferred[fact.requires[0]] = set()
            resolved.add((fact.handle, None))
            continue
        difference = isinstance(fact.result, Compared) and fact.result.op == "difference"
        if not difference and fact.kind != "read_set":
            continue
        members = plan[fact.handle] or (subject(fact.original, k) for k in fact.original.keys)
        for member in members:
            candidates = ({h for h in fact.requires if (h, member) in direct} if difference
                          else by_input.get((fact.handle, member), ()))
            candidates = {h for h in candidates if (h, member) in active} or candidates
            if len(candidates) == 1:
                handle, = candidates
                # 直接点选了判断时，原记录不能扩大其成员范围。
                if handle in plan and plan[handle] and member not in plan[handle]:
                    continue
                if handle not in plan:
                    inferred[handle].add(member)
                resolved.add((fact.handle, member))
    return inferred | plan, resolved


def _selection_covered(selection, source, index):
    """只认本次筛选直接依赖的逐笔判断。沿关系补查后终点可能合并，名单仍按原主体实键核对。"""
    if not selection.matched or selection.unknown or not isinstance(source.result, Evaluated):
        return False
    for key in selection.matched:
        target = subject(source.original, key)
        if not any(o.fact is source and o.line.subjects == (target,) for o in index.get(target, ())):
            return False
    return True


def _scope(outcome, plan):
    """None 表示未选，空元组表示整笔，其余只包含该笔被点选的分笔实键。"""
    if not plan:
        # 全组跟进时，逐笔判断各自给出建议或缺项。对应的名单统计不再另算一笔待办。
        return None if outcome.selection_covered else ()
    if outcome.parts and outcome.parts.proof.handle in plan:
        proof = outcome.parts.proof
        parts = plan[proof.handle]
        if not parts:
            return ()
        selected = tuple(subject(proof.result, p.key) for p in outcome.parts.check.parents
                         if subject(proof.result, p.key) in parts)
        if selected:
            return selected
    members = plan.get(outcome.fact.handle)
    if members is not None and (not members or outcome.line.subjects and set(outcome.line.subjects).issubset(members)):
        return ()


def _actions(report, outcome, step, members):
    """先核实整笔是否有待办，再分项展示。选中已结清分笔时不能退回整笔催办。"""
    if not step or members is None:
        return ()
    data = outcome.fact.result
    if not outcome.parts:
        source = ()
        if len(outcome.deadlines) == 1 and isinstance(data, (Measured, Evaluated)):
            key, (_, due) = next(iter(outcome.deadlines.items()))
            if isinstance(data, Measured) or outcome.timing[3][0] == (key[1].ref, event_instant(due)):
                source = key
        return (Action(step[0], note_source=source),)
    item, _ = outcome.measurement
    actions = tuple(outcome.parts.actions(report, item, outcome.deadlines, data, members))
    if members:
        return actions
    # 整笔的直接联系人只接收该笔的总缺口。不能把某个分笔的联系人当作整笔负责人。
    if not actions or outcome.contacts:
        return (*actions, Action(step[0]))
    return actions


def _explain_inactive(outcome, members):
    """区分已核实无需跟进和无法确定行动。沿用原件、表格和单笔直答，让限制紧邻相应事项。"""
    line, data = outcome.line, outcome.fact.result
    if line.gap:
        return
    closed = ""
    if members:
        names = [outcome.parts._name(p)[0] for p in outcome.parts.check.parents
                 if subject(outcome.parts.proof.result, p.key) in members and not needs_check(p)]
        if len(names) == len(members):
            closed = f"{'、'.join(names)}已达到基准，无需跟进"
    elif isinstance(data, Measured) and line.subjects and data.evidence.items:
        _, amount = outcome.measurement
        if amount is not None and amount <= 0:
            closed = "已无待补差额，无需跟进"
    elif isinstance(data, Compared) and data.op == "equal":
        if line.matched or any(i.value is True and tuple((i.owner.detail.ref, k) for k in i.keys) == line.subjects
                               for i in data.items):
            closed = "两项一致，无需排查差异"
    elif isinstance(data, Compared):
        # 同一对象可能另有可执行的建议。独立计算只能说明自身的局限，不能否定其他判断。
        basis = "时间差" if data.time_difference else "这项核算结果"
        outcome.line = replace(line, advice_gap=f"仅凭{basis}不能确定后续处理。")
        return
    elif isinstance(data, Evaluated) and data.items and line.subjects:
        if data.related and any(i["key"] == line.subjects[0][1]
                                and i["outputs"][data.related.output].get("value") is False for i in data.items):
            closed = "未触发时限提醒，无需催办"
        else:
            # 规则能核实某个状态，不代表它也规定了处理方法。同笔的其他依据仍可支持具体行动。
            rule = data.rule.function
            name = rule.definition.get("name")
            label = f"「{name.strip()}」" if isinstance(name, str) and name.strip() else "这项判断"
            gap = f"仅凭{label}不能确定后续处理。"
            outcome.line = replace(line, advice_gap=gap, local_limit=gap,
                                   advice_source=DefinitionRef(*rule.ref))
            return
    if not closed:
        reason = "缺少待办状态或处理依据，无法确定下一步。" if line.subjects else "未核实可跟进的对象。"
        gap = (f"{line.title}，" if line.title else "") + reason
        own = isinstance(data, ObjectSet) and not outcome.fact.selection and not members
        outcome.line = replace(line, advice_gap=gap, local_limit=reason if own else None)
        return
    outcome.line = replace(line, text=line.text + closed + "。",
                           fields=(*line.fields, ("跟进", closed)) if line.fields else (),
                           lead=line.lead + closed + "。" if line.lead and not line.fields else line.lead)


def _earliest(report, group):
    """时限按整组核实。只检查决定这组候选的实际来源，不让独立目标的缺项改变本组次序。"""
    if report.partial or len(group) < 2 or not all(step and step[1] for _, step in group):
        return None
    fact = group[0][0].fact
    if {s for o, _ in group for s in o.line.subjects} != {subject(fact.original, k) for k in fact.original.keys}:
        return None
    facts = {f.handle: f for f in report.facts}
    if fact.handle not in facts:
        return None
    for source in relied_on(facts, (fact.handle,)):
        node = source.result
        if source.subset or source.selection and source.selection.unknown:
            return None
        if isinstance(node, ObjectSet) and (node.has_unknown or any(
            reason == "unresolved" for layer in chain(node) for _, reason in layer.gaps
        )):
            return None
    # 同一函数的输入已随签名核验。普通列即使名称相同，也必须是同一个已发布的时间用途。
    if not isinstance(fact.result, Evaluated) and len({ref for o, _ in group for _, ref in o.deadlines}) != 1:
        return None
    times = [event_instant(step[1]) for _, step in group]
    first = min(times)
    if times.count(first) == 1:
        return group[times.index(first)][0]


def _covered_reminders(outcomes, chosen):
    """只在确有该笔行动、执行条件一致且没有独立责任范围时合并。保留另一种口径或不同的时限。"""
    parts = defaultdict(list)
    for parent in outcomes:
        if parent.parts:
            for action in chosen[id(parent)]:
                if action.member:
                    parts[action.member].append((parent, action))
    for child in outcomes:
        fact = child.fact
        if child.parts or not chosen[id(child)] or not isinstance(fact.result, (Measured, Evaluated)):
            continue
        member, = child.line.subjects
        if len(parts[member]) != 1:
            continue
        parent, action = parts[member][0]
        proof = parent.parts.proof
        part, progress = next(parent.parts.pending((member,)))
        if (not all(progress.contacts.get((who, link)) == names for (who, link, _), names in child.contacts.items())
                or not child.locations.keys() <= progress.locations.keys()
                or not child.deadlines.keys() <= parent.deadlines.keys() | progress.deadlines.keys()):
            continue
        if isinstance(fact.result, Measured):
            item, amount = child.measurement
            expected = part.baseline if part.eligible is False else part.difference
            if (not fact.requires or fact.requires[0] not in (proof.handle, proof.requires[-1])
                    or fact.result.definition.ref != proof.breakdown.definition.ref
                    or amount != expected or item.unit != part.unit):
                continue
        else:
            # 事后影响、计划时点、不同预测以及不同列的同一时刻均是独立判断。
            _, role, actual, pair = child.timing
            if (role, actual) != ("deadline", "forecast") or pair != action.alert:
                continue
        yield child, parent, action


def _recommendations(report, outcomes, *, gaps=None):
    """按所求范围逐笔判断能否交付，按完整候选组排序。合并催办时被合并项的原件随建议一起展开。"""
    steps = [(o, _step(report, o)) for o in outcomes]
    plan, resolved = _follow_up_plan(report, steps)
    chosen, by_fact = {}, defaultdict(list)
    links = _action_links(steps)
    for outcome, step in steps:
        members = _scope(outcome, plan)
        actions = chosen[id(outcome)] = _actions(report, outcome, step, members)
        if members is not None:
            own = {(outcome.fact.handle, s) for s in outcome.line.subjects or (None,)}
            if not actions and not outcome.line.supporting and not own <= resolved:
                _explain_inactive(outcome, members)
            resolved.update(own)
            if outcome.parts:
                proof = outcome.parts.proof
                resolved.add((proof.handle, None))
                resolved.update((proof.handle, member) for member in members)
        by_fact[outcome.fact.handle].append((outcome, None if step and _specific_follow_up(outcome, links) else step))

    # 未能唯一归属的点选只在目标上报缺，不能把缺项或它的原件挂到另一笔判断。
    if gaps is not None and plan:
        handled = {h for h, _ in resolved}
        if any(h not in handled or any((h, m) not in resolved for m in members) for h, members in report.follow_ups):
            gaps.append("部分所选记录无法对应到独立的跟进事项。")
    active = _action_links((o, chosen[id(o)]) for o, _ in steps)
    priority = {id(first): group for group in by_fact.values() if (first := _earliest(report, group))}
    merged, covered, prioritized = defaultdict(list), set(), set()
    for child, parent, action in _covered_reminders(outcomes, chosen):
        if id(child) in priority:
            # 独立规则的优先级只在它的比较组内成立。保留该提醒，分笔只说核量安排。
            if isinstance(child.fact.result, Evaluated):
                prioritized.add((id(parent), action.member))
        else:
            merged[id(parent), action.member].append(child.line)
            covered.add(id(child))
    background = [] if plan else [o for o, _ in steps if o.line.advice_gap and isinstance(o.fact.result, Compared)
                                  and o.fact.result.time_difference]
    used = set()
    for outcome, step in steps:
        if id(outcome) in covered or _specific_follow_up(outcome, active):
            continue
        for i, action in enumerate(chosen[id(outcome)]):
            line = outcome.statement()
            for child in merged[id(outcome), action.member]:
                line = _merge(line, child)
            lead = "建议"
            first = i == 0 and id(outcome) in priority
            if first:
                when = "" if isinstance(outcome.fact.result, Evaluated) else f"（{stamp(report, step[1])}）"
                lead = f"截止时间最早{when}，建议先"
                records = (p for o, _ in priority[id(outcome)] for p in o.line.evidence)
                proof = tuple(dict.fromkeys((*line.evidence, *records)))
                line = replace(line, evidence=proof, formula=line.formula.rstrip("。") + "。比较本组各笔的截止时间。")
            if outcome.parts and line.title:
                lead = f"{line.title}，{lead}"
            warning = "" if (id(outcome), action.member) in prioritized else action.warning
            targets = (action.member,) if action.member else line.subjects
            source = None
            if action.note_source:
                source = AdviceSource(outcome.fact.handle, line.subjects[0], action.member, *action.note_source, bool(warning))
            if background and line.evidence:
                # 只认最后实际给出的提醒。已合并、未触发或撤下的预警不能消除独立缺项。
                if isinstance(outcome.fact.result, Evaluated):
                    used.update(_rule_instants(outcome))
                elif not action.warning or warning:
                    used.update(action.instants)
            yield outcome, replace(line, kind="advice", text=lead + action.text + warning + "。",
                                   subjects=targets, priority=first, note_source=source, time_fields=action.time_fields)
    for outcome in background:
        item = outcome.comparison
        if not item or item.gap or item.value is None:
            continue
        if any(((v.owner.detail.ref, v.key), col.ref, event_instant(v.value)) in used
               for col, (v,) in zip(outcome.fact.operands, (item.left, item.right), strict=True)):
            line = outcome.line
            outcome.line = replace(line, detail_limit=line.advice_gap, advice_gap="")


def _local_limit(outcome, line, consumed):
    """只给能从实际原件定位的独立判断标注缺项。名单、合计及其他继续依赖本项的结果仍整体说明。"""
    if (not line.limitation or line.gap and line.advice_gap or outcome.fact.handle in consumed
            or len(line.subjects) != 1 or not any(r.source == line.subjects[0] for r in line.evidence)):
        return None
    data = outcome.fact.result
    if not isinstance(data, Compared):
        return line.local_limit if line.title else None
    # 一笔自身的两列可单独解释。共用端点、多值、缺边和对账名单的未决会影响别的判断。
    item = outcome.comparison
    if (data.op != "difference" or not item or len(item.left) != 1 or len(item.right) != 1
            or any((v.owner.detail.ref, v.key) != line.subjects[0] for v in (*item.left, *item.right))):
        return None
    if line.advice_gap and line.title:
        return line.advice_gap
    if (item.gap == "missing_input" and not outcome.missing and not line.title
            and all(isinstance(col, DefinitionDetail) for col in outcome.fact.operands)):
        # 缺原值的比较只有原句，没有表格行。该句已经给出两侧实读列及缺项。
        return ""
    return None


def linked_outcomes(report, *, gaps=None):
    """主项先给判断，补充事实按每笔归属并入。真实截取的子集单独标明范围。"""
    facts = {f.handle: f for f in report.facts}
    # 同时选中合计与输入时，原始行已在该组的证据里。另行点名了其他事实列则保留原请求。
    grouped = [facts[h] for h in report.requested if isinstance(facts[h].result, Compared)
               and facts[h].result.op == "group_total"]
    group_inputs = {f.handle: {item.handle for item in relied_on(facts, f.requires) if item.kind == "read_set"}
                    for f in grouped}
    if grouped and set(report.focus) <= {"count", "total", *(DefinitionRef(*c.ref) for f in grouped for c in f.operands)}:
        covered = set().union(*group_inputs.values())
        report = replace(report, requested=tuple(h for h in report.requested if h not in covered))
    titles = SubjectTitles(report)
    outcomes, index = [], defaultdict(list)
    presenters = {Compared: show_comparison, Measured: show_measure, Evaluated: show_rule}
    # 即使只选择了分解或补查，也要带上差额本身和同一批计入明细。
    expanded = {f.requires[0]: f for f in facts.values() if f.breakdown}
    for handle in dict.fromkeys((*report.requested, *expanded)):
        fact = facts[handle]
        if isinstance(fact.result, ObjectSet):
            continue
        for line in presenters[type(fact.result)](report, fact, titles=titles):
            target = line.subjects[0] if len(line.subjects) == 1 and not line.matched else None
            current = Outcome(fact, line)
            if target and (proof := expanded.get(handle)):
                checked = dict(proof.breakdown.items).get(target[1])
                if checked:
                    current.parts = Parts(proof, checked, target[1], titles)
            outcomes.append(current)
            for key in line.subjects:
                index[key].append(current)
    # 函数筛选名单按原主体计数。即使只交付后续结果，仍要解释哪些主体没有进入补查。
    for fact in facts.values():
        if fact.selection:
            selection = show_selection(report, fact, titles=titles)
            covered = not selection.subjects and _selection_covered(fact.selection, facts[fact.requires[0]], index)
            outcomes.append(Outcome(fact, replace(selection, group="selection-" + fact.handle),
                                    selection_covered=covered))
    # 补充原件只能从本组已签发的依赖里取。显式选择的名单也能独立作为主项。
    paths = []
    for handle in dict.fromkeys((*report.requested, *facts)):
        fact = facts[handle]
        if isinstance(fact.result, ObjectSet):
            paths.append((fact, _links(report, fact, index, outcomes, facts, titles.adjacent, titles=titles)))
    _missing_links(report, paths, index, outcomes, titles)
    for outcome in outcomes:
        if outcome.parts:
            item, _ = outcome.measurement
            outcome.line = outcome.parts.statement(report, outcome.line, item)
    directed = getattr(report, "follow_ups", ())
    advice = defaultdict(list)
    if directed or "follow_up" in report.focus:
        for outcome, action in _recommendations(report, outcomes, gaps=gaps):
            advice[id(outcome)].append(action)
    order = {handle: i for i, handle in enumerate(report.requested)}
    if "total" in report.focus:
        # 合计排在所选输入之前，额外点名的列仍按原请求展示。独立结果保留原次序。
        for handle, inputs in group_inputs.items():
            order[handle] = min(order[h] for h in (handle, *inputs) if h in order)
    for handle, proof in expanded.items():
        order[handle] = min(order.get(handle, len(order)), order.get(proof.handle, len(order)))
    consumed = {source for fact in report.facts for source in fact.requires}

    def position(o):
        step = advice.get(id(o))
        rank = 0 if o.primary else order.get(o.fact.handle, len(order))
        return o.line.matched, rank, o.fact.handle not in group_inputs, not (step and step[0].priority)

    for outcome in sorted(outcomes, key=position):
        key = outcome.line.group or outcome.fact.handle
        if isinstance(outcome.fact.result, Compared) and outcome.fact.result.op == "equal" and outcome.line.fields:
            key = "checks"
        line = outcome.statement()
        line = replace(line, group=key, local_limit=_local_limit(outcome, line, consumed))
        if line.matched and any(o.fact is outcome.fact and not o.line.matched for o in outcomes):
            line = replace(line, supporting=True)
        if getattr(outcome.fact, "subset", False):
            data = outcome.fact.result
            if (isinstance(data, Evaluated) and key != report.requested[0] and id(outcome) not in advice and not directed
                    and not any(isinstance(ref, OutputRef) and ref.function == DefinitionRef(*data.rule.function.ref)
                                for ref in report.focus)):
                line = replace(line, supporting=True)
            line = replace(line, text="所选记录中，" + line.text, lead="所选记录中，" + line.lead if line.lead else "",
                           title="所选记录中，" + line.title if line.title else "",
                           formula="仅核对本次选中的部分记录。" + line.formula)
        yield line
        yield from advice.get(id(outcome), ())
