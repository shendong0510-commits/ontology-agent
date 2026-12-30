"""把本次访问获准的目录和度量投影成只读编号。原件、内部键和授权信息始终留在本机。"""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType

from ontology_agent.adapters.models.read_tools import ReadView
from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import usable
from ontology_agent.domain.selection import DefinitionRef

from .enum_values import matches_enum
from .local_names import OutputRef
from .measure_goals import MeasureCatalog
from .path_names import directions


_PREFIX = {"objectType": "t", "property": "p", "linkType": "l", "function": "f", "query": "m"}
_TYPES = {"string", "integer", "decimal", "date", "timestamp", "boolean", "duration"}
_ROLES = {
    "code", "name", "label", "status", "date", "quantity", "amount", "unit",
    "actualTime", "plannedTime", "deadline", "forecast", "identifier",
}
# 只影响首包展开哪些属性。大目录的所有类型和关系仍可查，后续补看不重排临时号。
_OVERVIEW = 160


@dataclass(frozen=True, slots=True, repr=False)
class ReadCatalog:
    """单次任务修订持有同一份编号。refs 对应目录原件，outputs 通过所属函数回到发布定义。"""

    refs: Mapping[str, CatalogRef]
    ids: Mapping[CatalogRef, str]
    outputs: Mapping[str, OutputRef]
    _entries: Mapping[str, dict]
    _notes: Mapping[str, str]
    _units: frozenset[str]
    _identifiers: frozenset[str]
    deadline_inclusive: bool | None = None

    def view(self, inspected: Iterable[str] = ()) -> ReadView:
        """传入历次已获准补看的编号。仅沿可见归属和邻接展开，不以显示范围断定候选唯一。"""
        seen = set(inspected)
        if not seen <= self._entries.keys():
            raise ValueError("unknown_ref")
        shown = set(self._entries)
        if len(shown) > _OVERVIEW:
            # 大目录仍给出可选的函数、度量及其输入输出。其余属性由类型或邻接端点补看。
            shown = {k for k in shown if not k.startswith("p")} | seen
            owners = set(seen)
            for key in seen:
                item = self._entries[key]
                owners.update(item[k] for k in ("owner", "from", "to") if k in item)
            for key, item in self._entries.items():
                if item.get("owner") in owners:
                    shown.add(key)
                if key.startswith("m"):
                    shown.update(item[k] for k in ("baseline", "quantity", "unitField", "parentLink") if k in item)
                    shown.update(item.get("resultFields", ()))
                if key.startswith("t"):
                    shown.update(item[k] for k in ("suffixField", "businessDateField") if k in item)
                if key.startswith("f"):
                    shown.update(field["field"] for field in item["inputs"] if "field" in field)
            shown.update(self._entries[k]["unitField"] for k in tuple(shown) if "unitField" in self._entries[k])
        entries, units = [], set(self._units)
        for key, entry in self._entries.items():
            if key not in shown:
                continue
            item = deepcopy(entry)
            if key in seen and key in self._notes:
                item["note"] = self._notes[key]
            units.update(item[k] for k in ("unit", "unitField") if k in item)
            entries.append(item)
        # 让属性、口径、函数签名紧随所属类型，减少在大量同名属性之间来回查找。编号与展现次序无关。
        def position(item):
            key = item["id"]
            parent = item.get("owner", key)
            root = self._entries[parent].get("owner", parent)
            return (root[0] != "t", int(root[1:]), "tfopml".index(key[0]), int(key[1:]))

        entries.sort(key=position)
        return ReadView(entries, len(entries) < len(self._entries), frozenset(units), self._identifiers)


def _label(text: object, *internal: str) -> str:
    """无展示名时只给出可见结构。内部编号、API 名和原始描述都不能回填展示名。"""
    return text if type(text) is str and text.strip() and text.isprintable() and text not in internal else ""


def _names(row: dict, ref: CatalogRef) -> dict:
    private = ref.ref, row.get("apiName"), row.get("description")
    result = {"name": _label(row.get("name"), *private)}
    if aliases := [s for s in row.get("aliases", ()) if _label(s, *private)]:
        result["aliases"] = aliases
    return result


def _function(row: dict, ref: CatalogRef, owner: str, ids: dict, outputs: dict, entries: dict) -> None:
    """只投影输入来源和输出签名。聚合条件、内部参数名、表达式与规则分支不进入报文。"""
    fields = []
    for key, spec in sorted(row.get("inputs", {}).items()):
        source = spec.get("source", {})
        field = {}
        if spec.get("type") in _TYPES:
            field["type"] = spec["type"]
        if label := _label(spec.get("label"), key, spec.get("description")):
            field["name"] = label
        column = source.get("property") or source.get("aggregate", {}).get("value")
        if target := ids.get(("property", column)):
            field["field"] = target
        if source.get("parameter") is True:
            field["parameter"] = "observation" if key == row.get("appliesAt") else "input"
        if field:
            fields.append(field)
    entries[owner]["inputs"] = fields
    for key, spec in sorted(row.get("outputs", {}).items()):
        label = _label(spec.get("label"), key, spec.get("description"))
        if not label or spec.get("type") not in _TYPES:
            continue
        token = f"o{len(outputs) + 1}"
        outputs[token] = OutputRef(DefinitionRef(*ref), key, label)
        entry = dict(id=token, owner=owner, name=label, type=spec["type"])
        if unit := _label(spec.get("unit")):
            entry["unit"] = unit
        entries[token] = entry


def _measure(measure: dict, ids: dict) -> dict:
    """度量按主体选择。只展示量、基准和发布的结果名，具体公式和计入条件留给证据核验。"""
    result = dict(owner=ids["objectType", measure["subject"]])
    for name, source in (("quantity", measure.get("quantity")), ("unitField", measure.get("unit")),
                         ("baseline", measure.get("baseline", {}).get("quantity"))):
        if token := ids.get(("property", source)):
            result[name] = token
    # 只有发布声明的直接归属边能说明按哪一级对账，普通可达边不具备这层语义。
    if link := ids.get(("linkType", measure.get("parent", {}).get("subjectLink"))):
        result["parentLink"] = link
    if difference := _label(measure.get("baseline", {}).get("differenceName")):
        result["difference"] = difference
    if balance := _label(measure.get("balance", {}).get("name")):
        result["balance"] = balance
        # 返回结果中还包含哪些列可供核对。各项如何计入和运算仍由本机按原定义执行。
        fields = [ids["property", f] for f in measure["balance"].get("deductions", ())
                  if ("property", f) in ids]
        if fields:
            result["resultFields"] = fields
    return result


def build_read_catalog(
    rows: Mapping[CatalogRef, dict], measures: MeasureCatalog, *,
    approved_notes: Mapping[CatalogRef, str] | None = None, approved_units: Collection[str] = (),
    approved_enums: Mapping[CatalogRef, tuple[str, ...]] | None = None,
) -> ReadCatalog:
    """仅接收本次可见、可外发的目录及口径。说明、动态单位和逐列枚举须独立核准。"""
    current = {
        ref: row for ref, row in rows.items()
        if ref.kind in _PREFIX and usable(row.get("status"), False)
    }
    if any(
        type(ref) is not CatalogRef or (row.get("kind"), row.get("id"), row.get("version")) != ref
        for ref, row in current.items()
    ) or len({r.key for r in current}) != len(current):
        raise ValueError("invalid_catalog")
    types = {r.ref for r in current if r.kind == "objectType"}
    # API 只为目录原件签发口径。仅名称相同的查询或跨访问复制的引用不能获得 m 编号。
    issued = {item.ref: item for item in measures.items} if measures.state in ("complete", "missing") else {}

    def included(ref: CatalogRef) -> bool:
        row = current[ref]
        if ref.kind == "linkType":
            return row.get("from") in types and row.get("to") in types and bool(directions(row))
        if ref.kind == "query":
            item = issued.get(ref)
            return (item is not None and item.ref is ref and item.definition["measure"]["subject"] in types
                    and all(dep in current for dep in item.requires))
        if ref.kind == "function":
            return (row.get("objectType") in types and row.get("category") == "rule"
                    and row.get("implementation") == {"kind": "expression"})
        return ref.kind == "objectType" or row.get("objectType") in types

    counts, refs, ids = Counter(), {}, {}
    for ref in sorted(current):
        if included(ref):
            counts[ref.kind] += 1
            token = f"{_PREFIX[ref.kind]}{counts[ref.kind]}"
            refs[token] = ref
            ids[ref.key] = token
    if not types:
        raise ValueError("empty_catalog")
    entries, outputs, identifiers = {}, {}, set()
    for token, ref in refs.items():
        row = current[ref]
        doc = issued[ref].definition["measure"] if ref.kind == "query" else row
        entry = entries[token] = dict(id=token, **_names(doc, ref))
        if ref.kind == "objectType":
            if key := ids.get(("property", row.get("primaryKey", {}).get("property"))):
                identifiers.add(key)
            # 只交代本体声明的编号用途，不从相似的代码列或常见日期字段猜测。
            scoped = row.get("scopedIdentifier")
            if isinstance(scoped, dict):
                code, day = (ids.get(("property", scoped.get(k))) for k in ("code", "businessDate"))
                if code and day and code != day and all(
                    current[refs[k]].get("objectType") == ref.ref for k in (code, day)
                ):
                    entry.update(suffixField=code, businessDateField=day)
                    identifiers.add(code)
        elif ref.kind == "linkType":
            entry["from"], entry["to"] = (ids["objectType", row[k]] for k in ("from", "to"))
            entry.update(directions(row))
            if row.get("cardinality") in ("one-to-one", "one-to-many", "many-to-one", "many-to-many"):
                entry["cardinality"] = row["cardinality"]
        elif ref.kind == "query":
            entry.update(_measure(doc, ids))
        elif ref.kind in ("property", "function"):
            entry["owner"] = ids["objectType", row["objectType"]]
            if ref.kind == "function":
                _function(row, ref, token, ids, outputs, entries)
                continue
            if row.get("baseType") in _TYPES:
                entry["type"] = row["baseType"]
            if row.get("role") in _ROLES:
                entry["role"] = row["role"]
            if row.get("role") in {"code", "id", "identifier", "key", "primaryKey", "foreignKey"}:
                identifiers.add(token)
            for flag in ("searchable", "filterable"):
                if row.get(flag) is True:
                    entry[flag] = True
            if unit := ids.get(("property", row.get("unitProperty"))):
                entry["unitField"] = unit
            elif fixed := _label(row.get("unit")):
                entry["unit"] = fixed
    notes = {}
    for ref, text in (approved_notes or {}).items():
        token = ids.get(ref.key)
        if not token or refs[token] is not ref or not _label(text, ref.ref, current[ref].get("description")):
            raise ValueError("invalid_note")
        notes[token] = text
    if isinstance(approved_units, str) or not all(_label(unit) for unit in approved_units):
        raise ValueError("invalid_unit")
    if approved_enums is not None:
        if not isinstance(approved_enums, Mapping):
            raise ValueError("invalid_enum")
        # 外键不一定标有角色。已签发口径中的明细和上级关联键同样只留在本机。
        bridges = set()
        for item in issued.values():
            spec = item.definition["measure"]
            parent = spec.get("parent") or {}
            bridges.update((spec.get("subjectForeignKey"), parent.get("subjectForeignKey"), parent.get("foreignKey")))
        for ref, values in approved_enums.items():
            token = ids.get(ref.key) if type(ref) is CatalogRef else None
            if not token or refs[token] is not ref or ref.kind != "property" or ref.ref in bridges:
                raise ValueError("invalid_enum")
            owner = refs[entries[token]["owner"]]
            # 未投影为工具编号的定义仍有内部标识，执行和投影均按原目录排除。
            if not matches_enum(rows, owner, ref, values):
                raise ValueError("invalid_enum")
            entries[token]["enumValues"] = list(values)
    return ReadCatalog(
        MappingProxyType(refs), MappingProxyType({r: k for k, r in refs.items()}), MappingProxyType(outputs),
        MappingProxyType(entries), MappingProxyType(notes), frozenset(approved_units), frozenset(identifiers),
    )
