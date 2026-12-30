"""把平台发布的行动与当前目录、声明依赖和列权限绑定。只解释三种封闭的关联核查。"""

from dataclasses import dataclass, field
from decimal import Decimal
from itertools import batched

from ontology_agent.adapters.platform import MeasureItem, get_measure
from ontology_agent.adapters.platform.actions import ActionFailure, describe_action
from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .action_reads import ActionSets, DraftFailure, checked, need
from .fact_paths import directed_steps
from .filtered_property import _digest
from .local_goals import PathStep
from .measure_binding import bind_batch_measure
from .measure_goals import MeasureCatalog


def _shape(doc, required, optional=()):
    """额外字段、显式空值不能改变已支持的口径。"""
    need(type(doc) is dict and required <= doc.keys() <= required.union(optional) and None not in doc.values())


def _text(value):
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def _clauses(item, name):
    """限定是非空合取，顺序不参与重复判断。"""
    if name not in item:
        return ()
    clauses = item[name]
    need(type(clauses) is list and clauses)
    signatures = [_digest({**c, "values": sorted(c["values"])} if "values" in c else c) for c in clauses]
    need(len(signatures) == len(set(signatures)))
    return sorted(signatures)


@dataclass(frozen=True, repr=False)
class Check:
    """方向已经核实。度量的关系来自发布度量，不从行动参数另取一个路径。"""

    rule: dict
    hop: PathStep
    columns: tuple[str, ...]
    measure: MeasureItem | None = None


@dataclass(repr=False)
class ActionSpec:
    """仅在当前签发目录内使用。对象、字段和查证声明分别索引，不能让输入指定 API 名。"""

    ref: DefinitionRef
    definition: dict
    origin: str
    objects: dict[str, str]
    required: set[DefinitionRef]
    candidate: str | None = None
    start: str | None = None
    checks: list[Check] = field(default_factory=list)
    fields: dict[str, set[str]] = field(default_factory=dict)
    choices: dict[str, tuple[dict, ...]] = field(default_factory=dict)

    @property
    def params(self):
        return self.definition["parameters"]

    @property
    def subject(self):
        return self.objects[self.origin]

    @property
    def target(self):
        return self.definition["objectType"]

    def unit(self, name, objects, parameters):
        """动态单位只取已核对象或同一写回字段的明示值。省略默认值仍要独立核对其来源。"""
        unit = self.params[name]["unit"]
        if "fixed" in unit:
            return unit["fixed"]
        field = unit["fromProperty"]
        for param, declaration in self.params.items():
            if declaration.get("property") != field:
                continue
            if param in parameters:
                return parameters[param]
            source = declaration.get("default", {})
            if "value" in source:
                return source["value"]
            if "fromObject" in source:
                path = source["fromObject"]
                obj = objects.get(path["parameter"])
                return obj and obj["properties"].get(path["property"].partition(".")[2])
        for param, declaration in self.params.items():
            if declaration.get("target") and param in objects:
                return objects[param]["properties"].get(field.partition(".")[2])

    def scalar(self, name, value):
        """公开输入按平台基础类型核实。只在已核后转换整型，十进制保留原文。"""
        param = self.params[name]
        kind = param["baseType"]
        need(type(value) is bool if kind == "boolean" else _text(value), "invalid_value")
        result = _value(kind, value)
        need(result is not None, "invalid_value")
        limits = param.get("constraints", {}).get("range", {})
        if kind in ("decimal", "integer"):
            if "min" in limits:
                need(result >= Decimal(limits["min"]), "invalid_value")
            if "max" in limits:
                need(result <= Decimal(limits["max"]), "invalid_value")
        return result if kind == "integer" else value


class _Binder:
    """先核所有依赖再读取实例。涉及对象值的列还须通过 ObjectSets 的逐列许可。"""

    def __init__(self, sets, ref, doc, measures):
        self.sets = sets
        need(doc["template"] in ("createObject", "modifyObject") and _text(doc["effect"]))
        params = doc["parameters"]
        origins = [n for n, p in params.items() if "preflight" in p]
        targets = [n for n, p in params.items() if "target" in p]
        candidates = [n for n, p in params.items() if "candidates" in p]
        need(len(origins) == 1 and type(params[origins[0]]["preflight"]) is list)
        objects = {n: p["object"]["objectType"] for n, p in params.items() if "object" in p}
        need(origins[0] in objects and params[origins[0]]["required"] is True)
        creating = doc["template"] == "createObject"
        need(len(targets) == int(not creating) and len(candidates) <= 1)
        if targets:
            target = params[targets[0]]
            need(target["target"] is True and target["required"] is True and "property" not in target
                 and objects[targets[0]] == doc["objectType"])
        if candidates:
            need(candidates[0] in objects and (not creating or params[candidates[0]]["required"] is True))
        required = {DefinitionRef(*r) for r in sets.session.details[sets._refs[ref]].requires}
        self.spec = ActionSpec(ref, doc, origins[0], objects, required, candidates[0] if candidates else None,
                               fields={n: set() for n in objects})
        self.measures = measures
        self.edges = directed_steps(sets._rows)

    def doc(self, kind, name):
        ref = self.sets.ref(kind, name)
        need(ref in self.spec.required)
        return self.sets._rows[ref]

    def prop(self, owner, field, *, quantity=False):
        """不可把同名列、对象键或者无单位的小数当成合法数量。"""
        row = self.doc("property", field)
        need(field.partition(".")[0] == owner and row["objectType"] == owner)
        if quantity:
            need(row["baseType"] == "decimal" and row.get("role") == "quantity")
            if "unitProperty" in row:
                need(self.prop(owner, row["unitProperty"])["baseType"] == "string")
            else:
                need(_text(row.get("unit")))
        return row

    def foreign(self, owner, field, source):
        """平台按稳定编号验证外键。Agent 再查本次行动依赖的源、目标、键类型，禁止按字段拼写猜归属。"""
        key = self.doc("objectType", source)["primaryKey"]["property"]
        kind = self.sets.doc("property", key)["baseType"]
        need(kind in ("integer", "string") and kind == self.prop(owner, field)["baseType"])
        if field != key:
            need(any(step.direction == "forward" and step.start.ref == source and step.end.ref == owner
                     and step.relation in self.spec.required for step in self.edges))

    def _column(self, path):
        name, field = path["parameter"], path["property"]
        self.prop(self.spec.objects[name], field)
        self.spec.fields[name].add(field)

    def _params(self):
        spec, written = self.spec, set()
        primary = self.doc("objectType", spec.target)["primaryKey"]["property"]
        for name, param in spec.params.items():
            need(_text(name) and _text(param["name"]) and type(param["required"]) is bool)
            if "target" in param:
                need("default" not in param)
                continue
            prop = param["property"]
            need(prop not in written and prop != primary)
            written.add(prop)
            if name in spec.objects:
                need("default" not in param)
                self.foreign(spec.target, prop, spec.objects[name])
                continue
            column = self.prop(spec.target, prop)
            need(param["baseType"] == column["baseType"] and param["baseType"] in
                 ("string", "boolean", "integer", "decimal", "timestamp", "date"))
            if "default" in param:
                default = param["default"]
                if "fromObject" in default:
                    _shape(default, {"fromObject"})
                    self._column(default["fromObject"])
                else:
                    _shape(default, {"value"})
                    need(_value(param["baseType"], default["value"]) is not None)
            declared = param.get("constraints", {}).get("oneOf", column.get("oneOf"))
            if declared is not None:
                need(type(declared) is list and declared and all(
                    _value(param["baseType"], d["value"]) is not None for d in declared
                ))
                spec.choices[name] = tuple(declared)
        for field in spec.definition["submitTime"]:
            need(field not in written and self.prop(spec.target, field)["baseType"] == "timestamp")
            written.add(field)
        for key in spec.objects:
            if spec.params[key].get("target"):
                spec.fields[key].update(written)
        for term in spec.definition["conditions"]:
            # 平台的空值条件只有左操作数。是否满足提交条件仍由平台单项预检裁定。
            unary = term["op"] in ("isNull", "notNull")
            need(("right" not in term) == unary)
            for path in (term["left"],) if unary else (term["left"], term["right"]):
                if "parameter" in path:
                    need(path["parameter"] in spec.params)
                    if "property" in path:
                        self._column(path)

    def _hop(self, label, *, start=None, end=None):
        hits = []
        for hop in self.edges:
            direction = "from" if hop.direction == "forward" else "to"
            doc = self.sets._rows[hop.relation]
            if ((not start or start == hop.start.ref) and (not end or end == hop.end.ref)
                    and doc["ends"][direction]["apiName"] == label and hop.relation in self.spec.required):
                hits.append(hop)
        need(len(hits) == 1, "invalid_link")
        return hits[0]

    def _candidate(self):
        spec = self.spec
        if not spec.candidate:
            return
        need("list_action_candidates" in dict(self.sets.session.access.catalog), "unavailable")
        scope = spec.params[spec.candidate]["candidates"]
        _shape(scope, set(), {"from", "where"})
        if "from" in scope:
            _shape(scope["from"], {"link"})
            start = self._hop(scope["from"]["link"], end=spec.objects[spec.candidate]).start.ref
            matches = [name for name, owner in spec.objects.items() if owner == start and name != spec.candidate]
            need(len(matches) == 1, "invalid_origin")
            spec.start = matches[0]
        if "where" in scope:
            self._candidate_columns(scope["where"], spec.objects[spec.candidate])

    def _candidate_columns(self, tree, owner):
        """仅绑定候选筛选的常量和列。条件真值按平台专用候选工具核定，不在图中另写筛选解释器。"""
        pending = [(tree, 1)]
        visited = 0
        while pending:
            node, depth = pending.pop()
            visited += 1
            need(visited <= 100 and depth <= 8)
            op = node["op"]
            if op in ("and", "or", "not"):
                key = "condition" if op == "not" else "conditions"
                _shape(node, {"op", key})
                children = [node[key]] if op == "not" else node[key]
                need(type(children) is list and 0 < len(children) <= 100)
                pending.extend((c, depth + 1) for c in children)
                continue
            need(op in ("eq", "in", "gt", "gte", "lt", "lte", "isNull", "startsWith", "contains"))
            rhs = set() if op == "isNull" else {"values" if op == "in" else "value"}
            _shape(node, {"op", "property"} | rhs)
            prop = self.prop(owner, node["property"])
            need(prop.get("filterable") is True)
            if op in ("startsWith", "contains"):
                need(prop["baseType"] == "string" and prop.get("searchable") is True)
            if rhs:
                values = node["values"] if op == "in" else [node["value"]]
                need(type(values) is list and len(values) <= 500
                     and all(_value(prop["baseType"], value) is not None for value in values))

    def _check(self, item):
        spec, mode = self.spec, item["mode"]
        need(_text(item["name"]) and mode in ("empty", "nonempty", "limit"))
        required = {"mode", "name"}
        optional = {"whenProvided"}
        if "whenProvided" in item:
            need(item["whenProvided"] in spec.params)
        if mode == "limit":
            required.add("parameter")
            optional.add("same")
            param = spec.params[item["parameter"]]
            amount = self.prop(spec.target, param["property"], quantity=True)
            unit = ({"fixed": amount["unit"]} if "unit" in amount else
                    {"fromProperty": amount["unitProperty"]})
            need(param.get("unit") == unit and "default" not in param)
        measure, columns = None, set()
        if mode == "limit" and "measure" in item:
            _shape(item, required | {"measure"}, optional)
            self.doc("query", item["measure"])
            measure = self.measures[item["measure"]]
            binding = bind_batch_measure(self.sets.session, measure)
            rule = binding.rule
            need(rule.subject.name == spec.subject and all(DefinitionRef(*r) in spec.required for r in measure.requires))
            edge = rule.detail_link
            hop = self._hop(edge.api_name, start=spec.subject, end=edge.target.name)
            need(hop.relation == DefinitionRef(*edge.link.ref))
            owner = hop.end.ref
            for typ, source in ((spec.subject, measure.definition["measure"]["baseline"]),
                                (owner, measure.definition["measure"])):
                prop = self.prop(typ, source["quantity"], quantity=True)
                need(prop.get("unitProperty") == source["unit"])
        else:
            _shape(item, required | {"link"} | ({"amount"} if mode == "limit" else set()), optional | {"where"})
            hop = self._hop(item["link"], start=spec.subject)
            owner = hop.end.ref
            if mode == "limit":
                amount = self.prop(owner, item["amount"], quantity=True)
                columns.add(item["amount"])
                if "fixed" in unit and "unit" in amount:
                    need(unit["fixed"] == amount["unit"])
        for clause in item.get("where", []):
            field = clause["property"]
            columns.add(field)
            prop = self.prop(owner, field)
            if "values" in clause:
                _shape(clause, {"property", "values"})
                values = clause["values"]
                need(type(values) is list and values and len(values) == len(set(values)) and all(map(_text, values))
                     and prop["baseType"] == "string")
                if "oneOf" in prop:
                    need(set(values) <= {entry["value"] for entry in prop["oneOf"]})
            else:
                _shape(clause, {"property", "parameter"}, {"ignoreMissing"})
                n = clause["parameter"]
                param = spec.params[n]
                if "ignoreMissing" in clause:
                    need(clause["ignoreMissing"] is True and not param["required"])
                if n in spec.objects:
                    self.foreign(owner, field, spec.objects[n])
                else:
                    need(prop["baseType"] == param["baseType"])
        for same in item.get("same", []):
            _shape(same, {"property", "subjectProperty"})
            field, other = same["property"], same["subjectProperty"]
            columns.add(field)
            need(self.prop(owner, field)["baseType"] == self.prop(spec.subject, other)["baseType"])
            spec.fields[spec.origin].add(other)
        spec.checks.append(Check(item, hop, tuple(sorted(columns)), measure))

    def bind(self):
        """拒绝缺声明、错属主、重复限定、没有同版依赖或无法还原起点的行动。"""
        self._params()
        self._candidate()
        names, signatures = set(), set()
        for item in self.spec.params[self.spec.origin]["preflight"]:
            self._check(item)
            signature = _digest({**item, "name": "", "same": _clauses(item, "same"), "where": _clauses(item, "where")})
            name = item["name"].strip()
            need(name not in names and signature not in signatures)
            signatures.add(signature)
            names.add(name)
        return self.spec


async def actions(sets: ActionSets, extra=()) -> tuple[dict[str, ActionSpec], MeasureCatalog]:
    """只查本轮批准的行动。额外口径仅供重核父结果的分笔基准，不能替代 limit.measure。"""
    sets.guard()
    refs = tuple(r for r in sets._refs if r in sets.approved)
    need(refs, "not_authorized")
    checked(await sets.verify(tuple(sets._refs[r] for r in refs)))
    proposed, queries = {}, set(extra)
    for ref in refs:
        try:
            doc = await describe_action(sets.session.access, sets._refs[ref])
        except ActionFailure as exc:
            if exc.code != "unsupported":
                raise
            continue
        sets.guard()
        source = sets.session.details[sets._refs[ref]].definition
        need(same_record({k: v for k, v in source.items() if k != "description" or k in doc}, doc), "stale_definition")
        proposed[ref] = doc
        for param in doc["parameters"].values():
            for item in param.get("preflight") or ():
                if isinstance(item, dict) and _text(item.get("measure")):
                    queries.add(item["measure"])
    measures, specs = {}, {}
    sdk = sets.session.access
    allowed = sets.may_measure() and sdk.measure_tool == "get_measure_v3"
    if allowed:
        for batch in batched((sets._refs[r] for r in sets._refs if r.kind == "query" and r.ref in queries), 32):
            result = await get_measure(sdk, batch)
            checked(result.stop)
            sets.guard()
            need(sets.may_measure(), "not_authorized")
            for m in result.items:
                measures[m.ref.ref] = m
    for ref, doc in proposed.items():
        try:
            specs[ref.ref] = _Binder(sets, ref, doc, measures).bind()
        except (DraftFailure, KeyError, ValueError, TypeError, AttributeError, QuantityGap):
            # 缺少声明的旧行动可能与可用行动共存，绝不拿空核查列表替换掉缺失项。
            continue
    need(specs, "invalid_definition" if allowed or not queries else "not_authorized")
    return specs, MeasureCatalog("complete" if measures else "empty", tuple(measures.values()))
