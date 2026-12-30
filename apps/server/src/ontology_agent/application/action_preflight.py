"""同一快照核实单项操作。查重、归属和明细量按声明取数，度量交由已有的精确核算器执行。"""

import json
from dataclasses import asdict
from decimal import Decimal

from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.quantities import amount_parts, exact_sum

from .action_definitions import ActionSpec, Check
from .action_parent import amount_fact
from .action_reads import ActionSets, checked, need
from .derive_facts import Derivations, Source
from .filtered_property import _digest
from .object_sets import ObjectSet
from .read_result import column_key


def _local(field: str) -> str:
    return field.partition(".")[2]


def label(node, row):
    """仅投影已获准的区分列。没有业务标题的选项不使用内部键替代。"""
    values = [str(row.properties[column_key(d)]) for d in node.display
              if d.ref != node.owner.primary_key.ref and row.properties[column_key(d)] not in (None, "")]
    return " · ".join(dict.fromkeys(values)) or node.label


def _group(group):
    """保留真实查询实参、缺项、逐页数据版本及水位，不保存连接或委托凭据。"""
    return dict(start=group.start.name, keys=group.keys, select=[c.ref.ref for c in group.select],
                via=group.around.link.ref.ref if group.around else None,
                where=[dict(property=c.property.ref.ref, op=c.op, value=c.value) for c in group.where or ()],
                result=asdict(group.result))


def _applies(rule, params):
    return ("whenProvided" not in rule or rule["whenProvided"] in params) and (
        rule["mode"] != "limit" or rule["parameter"] in params
    )


class Assessment:
    """同一项的主体和关联组可被多条限定复用。不同起点、快照和输入不共用计算。"""

    def __init__(self, sets: ActionSets, spec: ActionSpec, catalog):
        self.sets, self.spec = sets, spec
        self.run = Derivations(sets.session, sets.access, sets.intent, sets.scope, sets.check, sets.history,
                               catalog, sets=sets)
        self.points: dict[str, ObjectSet] = {}
        self.objects, self.linked, self.measures, self.groups = {}, {}, {}, {}
        self.candidate_pages = ()
        self.option = None
        self.facts = []

    def remember(self, groups):
        """同一真实读取可同时证明多条事实。不同请求冒用同一回执时禁止合并。"""
        for group in groups:
            receipt = group.result.receipt
            old = self.groups.setdefault(receipt, group)
            need(old is group or same_record(old, group), "conflict")

    async def point(self, name, key, *, extra=()):
        """最终实参始终在本次快照点查，缺省补值和写回前值也在同一行上核对。"""
        spec = self.spec
        if name not in self.points:
            owner = spec.objects[name]
            fields = sorted(spec.fields[name].union(extra))
            node = await self.sets.direct(owner, fields, keys=(key,))
            row, = node.rows
            self.points[name] = node
            self.objects[name] = dict(objectType=owner, key=row.key, properties=row.properties, label=label(node, row))
            self.remember(node.groups)
        need(self.points[name].keys == (key,), "wrong_origin")
        return self.points[name]

    async def objects_for(self, parameters, *, offer=False):
        """依赖起点的候选必须先核起点。重取选项后还要独立点查实际选中对象。"""
        spec = self.spec
        for name in spec.objects:
            if name in parameters and name != spec.candidate:
                await self.point(name, parameters[name])
        choices = {}
        if spec.candidate and (offer or spec.candidate in parameters):
            origin = parameters.get(spec.start)
            if spec.start and origin is None:
                need(spec.candidate not in parameters, "missing_origin")
                return choices
            self.candidate_pages, choices = await self.sets.candidates(spec, origin)
            if spec.candidate in parameters:
                key = parameters[spec.candidate]
                need(key in choices, "stale_candidate")
                self.option = choices[key]["optionKey"]
                await self.point(spec.candidate, key)
                props = self.objects[spec.candidate]["properties"]
                need(all(same_record(props[k], v) for k, v in choices[key]["properties"].items() if k in props),
                     "stale_candidate")
        return choices

    async def relation(self, check: Check, *, extra=()):
        """逐向按声明读取，限定在完整的本地集合上比较。未决关联只能用独立同分区证据查空。"""
        ref = check.hop.relation
        if ref in self.linked:
            return self.linked[ref]
        spec, sets = self.spec, self.sets
        root = self.points[spec.origin]
        fields = {name for c in spec.checks if c.hop.relation == ref for name in c.columns}
        fields.update(extra)
        origin_prop = spec.params[spec.origin].get("property")
        if origin_prop and check.hop.end.ref == spec.target:
            fields.add(origin_prop)
        else:
            origin_prop = None
        columns = tuple(sets.ref("property", name) for name in sorted(fields))
        node = checked(await sets.read(root, (ref,), columns))
        self.remember(node.groups)
        need(not node.has_unknown and node.via.direction == check.hop.direction, "incomplete")
        # 原始目标命中后被本地分区条件剔除，不能把越界候选当作没有同项。
        need({sets.key(node.owner.name, row["key"]) for page in node.groups[-1].result.pages for row in page.items}
             == set(node.keys), "scope_mismatch")
        if origin_prop:
            need(all(sets.key(spec.subject, r.properties[_local(origin_prop)]) == root.keys[0] for r in node.rows),
                 "wrong_origin")
        if node.gaps and any(reason != "empty" for _, reason in node.gaps):
            # 单厂授权下平台的未关联报告本身不证明空集。只认声明实际写入此主体的唯一正向关系。
            need(not node.rows and origin_prop and check.hop.direction == "forward"
                 and node.gaps == ((root.keys[0], "unresolved"),), "incomplete")
            links = [sets._rows[r] for r in spec.required if r.kind == "linkType"]
            need(sum(d["from"] == spec.subject and d["to"] == spec.target for d in links) == 1, "incomplete")
            proof = await sets.direct(spec.target, equals=(origin_prop, root.keys[0]))
            need(not proof.rows, "conflict")
            self.remember(proof.groups)
        self.linked[ref] = node
        return node

    async def measure(self, check):
        """复用原发布执行器，保留时间顺序、正量、上级资格、单位和空组补证的全部条件。"""
        spec, sets = self.spec, self.sets
        need(sets.may_measure(), "not_authorized")
        ref = check.measure.ref
        if ref not in self.measures:
            result = checked(await self.run.measure(Source.from_set(self.points[spec.origin]), check.measure))
            need(sets.may_measure(), "not_authorized")
            need(not result.gaps and len(result.evidence.items) == 1, "incomplete")
            item, = result.evidence.items
            need(item.difference is not None and item.total is not None and item.unit
                 and item.unit == item.baseline_unit and not item.gaps, "incomplete")
            self.remember(result.groups)
            self.measures[ref] = result
        return self.measures[ref]

    def _matches(self, check, row, parameters):
        """三值合取。只有明确不匹配才能排除，空值、漏列和未核参数不能证明不重复。"""
        unknown = False
        for clause in check.rule.get("where", ()):
            field = clause["property"]
            kind = self.sets.doc("property", field)["baseType"]
            value = _value(kind, row.properties[_local(field)])
            if "values" in clause:
                options = clause["values"]
            else:
                name = clause["parameter"]
                if name not in parameters:
                    need(clause.get("ignoreMissing") is True, "missing_input")
                    continue
                options = (_value(kind, parameters[name]),)
            if value is None or value == "":
                unknown = True
            elif value not in options:
                return False
        need(not unknown, "incomplete")
        return True

    def _same(self, check, matches):
        """只在有匹配行时逐列比对，空集仍需单独核准单位。"""
        root = self.objects[self.spec.origin]["properties"]
        for pair in check.rule.get("same", ()):
            kind = self.sets.doc("property", pair["property"])["baseType"]
            for row in matches:
                a = _value(kind, row.properties[_local(pair["property"])])
                b = _value(kind, root[_local(pair["subjectProperty"])])
                need(a not in (None, "") and a == b, "different_property")

    def _amount(self, rule, matches, unit):
        """逐行读取固定或同行单位，不通过浮点或上下文舍入，也不接受负数明细。"""
        column = self.sets.doc("property", rule["amount"])
        parts = []
        for row in matches:
            data = row.properties
            scale = column.get("unit") or data[_local(column["unitProperty"])]
            need(unit == scale, "unit_mismatch")
            amount = amount_parts(data[_local(rule["amount"])])
            need(amount is not None, "invalid_amount")
            parts.append(amount)
        if not parts and "unit" in column:
            need(unit == column["unit"], "unit_mismatch")
        return exact_sum(parts)

    async def evaluate(self, check: Check, params):
        """核查记录只呈现业务可读的状态和算式，异常和读取票据另存于原件。"""
        rule = check.rule
        if not _applies(rule, params):
            return
        measured = await self.measure(check) if check.measure else None
        node = await self.relation(check) if not measured or rule.get("same") else None
        self.evaluate_rows(check, params, measured.evidence.items[0] if measured else None, node)

    def evaluate_rows(self, check, params, item, node):
        """新查和原件回看共用逐行判据。回看只交入当时的行和重算的度量。"""
        rule = check.rule
        fact = dict(name=rule["name"], mode=rule["mode"])
        self.facts.append(fact)
        if check.measure:
            matches = tuple(d for d in item.decisions if d.included)
            if rule.get("same"):
                # 只对口径确实计入的明细核对同行属性，不能把额外条件下推而少扣明细。
                need(set(node.keys) == {d.row.key for d in item.decisions}, "conflict")
                self._same(check, [row for row in node.rows if row.key in {d.row.key for d in matches}])
            limit = item.balance if item.rule.balance else item.difference
            need(limit is not None, "incomplete")
            fact.update(amount=amount_fact(item), deductions=[dict(property=p, amount=format(v, "f"))
                        for p, v in item.deductions])
            unit = self.spec.unit(rule["parameter"], self.objects, params)
            need(unit == item.unit, "unit_mismatch")
        else:
            matches = tuple(row for row in node.rows if self._matches(check, row, params))
            fact.update(count=len(matches))
            if rule["mode"] == "empty":
                if matches:
                    fact["existing"] = list(dict.fromkeys(label(node, r) for r in matches))
                    need(False, "duplicate")
                return
            if rule["mode"] == "nonempty":
                need(matches, "not_related")
                return
            self._same(check, matches)
            unit = self.spec.unit(rule["parameter"], self.objects, params)
            need(type(unit) is str and unit.strip(), "unit_mismatch")
            limit = self._amount(rule, matches, unit)
        value = params[rule["parameter"]]
        fact.update(count=len(matches), limit=format(limit, "f"), unit=unit, requested=value)
        need(amount_parts(value) is not None and Decimal(value) > 0, "invalid_amount")
        need(Decimal(value) <= limit, "above_limit")

    def resolved(self, parameters):
        """只供核查使用。平台负责补的值不能放进预检的显式输入。"""
        spec = self.spec
        values = parameters.copy()
        for name, p in spec.params.items():
            if name in values:
                need("default" not in p, "invalid_selection")
                continue
            if "default" in p:
                source = p["default"]
                if "fromObject" in source:
                    path = source["fromObject"]
                    obj = self.objects.get(path["parameter"])
                    need(obj, "missing_input")
                    value = obj["properties"][_local(path["property"])]
                else:
                    value = source["value"]
                need(_value(p["baseType"], value) is not None, "missing_input")
                values[name] = value
            else:
                need(not p["required"], "missing_input")
        return values

    async def complete(self, parameters, *, item_ref=None):
        """只有所有必填值与本轮原件齐全后才出具图外单项预检输入。"""
        values = self.resolved(parameters)
        for check in self.spec.checks:
            await self.evaluate(check, values)
        return self.freeze(parameters, item_ref)

    def freeze(self, parameters, item_ref):
        """整理独立回执、点查行权和原件。专用候选票据只留在受保护记录中。"""
        sets, spec = self.sets, self.spec
        sets.guard()
        for measured in self.measures.values():
            need(sets.may_measure(), "not_authorized")
            measured.current(self.run)
        scope = {}
        for node in self.points.values():
            for row in node.groups[0].result.pages[0].row_scope:
                need(scope.setdefault(row["objectType"], row) == row, "scope_mismatch")
        receipts = list(self.groups)
        # 原件使用了哪些额外列与分区授权应随提议留存，不能只凭同一主体同一代次继续展示。
        columns = sorted({r.ref for node in sets._issued.values() if node.groups[-1].result.receipt in self.groups
                          for permit in node.permits_used for r in permit.additional})
        types = {r["objectType"] for g in self.groups.values() for r in g.result.pages[0].row_scope}
        grants = {name: asdict(self.run.rights(sets._refs[sets.ref("objectType", name)])) for name in sorted(types)}
        result = dict(identity=sets.identity(), definition=spec.definition, parameters=parameters, objects=self.objects,
                      origin=spec.origin, release=sets.session.access.release, dataSnapshot=sets.session.access.data_snapshot,
                      asOf=sets.intent.as_of, rowScope=list(scope.values()), receipts=receipts,
                      evidence=self.facts, originals=[_group(g) for g in self.groups.values()],
                      columns=columns, grants=grants,
                      points={p: n.groups[0].result.receipt for p, n in self.points.items()},
                      linked={ref.ref: n.groups[-1].result.receipt for ref, n in self.linked.items()},
                      measures={ref.ref: dict(definition=m.definition.definition,
                                              sources=[g.result.receipt for g in m.evidence.items[0].sources])
                                for ref, m in self.measures.items()})
        if self.option is not None:
            result.update(optionKey=self.option, candidates=list(self.candidate_pages))
            candidate_receipt = self.candidate_pages[0]["receipt"]
            need(candidate_receipt not in receipts, "conflict")
            receipts.append(candidate_receipt)
        if item_ref:
            result["itemRef"] = item_ref
        need(receipts and len(receipts) <= 20, "receipt_limit")
        # 一份稳定的输入结构可由 PostgreSQL JSONB 直接往返。无浮点、连接、回调或运行时句柄。
        result = json.loads(json.dumps(result, allow_nan=False))
        result["integrity"] = _digest(result)
        return result
