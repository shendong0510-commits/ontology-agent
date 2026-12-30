"""按当次签发的关系、属性和规则核对时间比较与整时长，不执行通用表达式。"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from ._objects import ObjectType, verified
from ._read import ReadFailure, same_value, valid_version
from .details import DefinitionDetail
from .discovery import ReadAccess
from .query import _value
from .reread import _text
from .rule import RuleResult
from .verdict import _original_rule

type TimeRole = Literal["forecast", "plannedTime", "deadline", "actualTime"]


@dataclass(frozen=True, repr=False)
class RelatedRule:
    """一对输入的比较、差值与适用范围。原件由本次目录保管，不能凭解析结果跨访问派发。"""

    dependencies: tuple[DefinitionDetail, ...]
    types: frozenset[str]
    observed: datetime
    actual: frozenset[str]
    output: str
    duration: str
    left: str
    right: str
    start: str
    end: str
    unit: str
    milliseconds: int

    def check_item(self, item: dict) -> bool:
        """复算两项输出。返回 False 表示实际发生晚于观察时点，回执矛盾则拒绝整组。"""
        inputs = item["inputs"]
        if item.keys() != {"key", "inputs", "outputs"} or inputs.keys() != {self.left, self.right}:
            raise ValueError
        times = {}
        for name, cell in inputs.items():
            if cell.keys() == {"value"} and (instant := _value("timestamp", cell["value"])) is not None:
                times[name] = instant
            # 无参数的时间最大值只会因没有关联行或列值缺失而未知。
            elif (
                cell.keys() != {"unknown", "reason"} or cell["unknown"] is not True
                or cell["reason"] not in ("empty", "null")
            ):
                raise ValueError
        if missing := inputs.keys() - times.keys():
            gap = {"unknown": True, "missing": sorted(missing)}
            expected = {self.output: gap, self.duration: gap}
        else:
            # 精确比较与整单位截断相互独立。负差值也按绝对值整除后恢复符号。
            hit = times[self.left] < times[self.right]
            micros = (times[self.end] - times[self.start]) // timedelta(microseconds=1)
            amount = abs(micros) // (self.milliseconds * 1000) if hit else 0
            expected = {
                self.output: {"case": 1, "value": hit},
                self.duration: {"case": 1 if hit else 2, "value": -amount if micros < 0 else amount, "unit": self.unit},
            }
        if not same_value(item["outputs"], expected):
            raise ValueError
        return all(times[name] <= self.observed for name in self.actual & times.keys())


def _dependencies(
    access: ReadAccess, rule: RuleResult, owner: ObjectType, details: Sequence[DefinitionDetail],
) -> dict[tuple[str, str], DefinitionDetail]:
    """只以函数直接依赖绑定端点。外键等隐含依赖也必须有原件，不能拿同名的可见列补位。"""
    available = {}
    for item in details:
        if type(item) is not DefinitionDetail or item.ref in available:
            raise ReadFailure("contract")
        verified(access, item, item.ref.kind)
        available[item.ref] = item
    available[owner.detail.ref] = owner.detail
    required = rule.function.requires
    if owner.detail.ref not in required or len(set(required)) != len(required):
        raise ReadFailure("contract")
    if not available.keys() >= set(required):
        raise ReadFailure("unavailable")
    result = {ref.key: available[ref] for ref in required}
    for item in (*result.values(), owner.primary_key):
        if item.definition.get("status") not in ("active", "recommended"):
            raise ReadFailure("unavailable")
        if not valid_version(item.ref, access.release):
            raise ReadFailure("contract")
        if item.ref.kind == "property":
            name, _, local = item.ref.ref.partition(".")
            if (
                not _text(local) or "." in local or local.strip() != local
                or item.definition["objectType"] != name or result["objectType", name].ref not in item.requires
            ):
                raise ReadFailure("contract")
    return result


def _aggregate(owner: ObjectType, required: dict, spec: dict, role: TimeRole) -> None:
    """从主体侧唯一端名确定方向，再核两端、值列和同端筛选。聚合值不标作单笔来源。"""
    source = spec["source"]
    via = source["aggregate"]
    if (
        spec.keys() != {"type", "label", "source"} or spec["type"] != "timestamp" or not _text(spec["label"])
        or source.keys() != {"aggregate"} or via.keys() - {"link", "objectType", "op", "value", "where"}
        or via["op"] != "max" or not _text(via["link"]) or via["link"].strip() != via["link"]
    ):
        raise ReadFailure("contract")
    target = required["objectType", via["objectType"]]
    # 自关联也按起点端名判向。两个候选即使指向不同终点，也不能靠猜测消歧。
    (edge, other, direction), = [
        (item, other, direction)
        for (kind, _), item in required.items() if kind == "linkType"
        for side, other, direction in (("from", "to", "forward"), ("to", "from", "reverse"))
        if item.definition[side] == owner.name and item.definition["ends"][side].get("apiName") == via["link"]
    ]
    doc = edge.definition
    column = required["property", via["value"]].definition
    if (
        type(doc["queryable"]) is not list or direction not in doc["queryable"] or doc[other] != target.ref.ref
        or not {owner.detail.ref, target.ref} <= set(edge.requires)
        or doc["cardinality"] not in ("one-to-one", "one-to-many", "many-to-many")
        or column["objectType"] != target.ref.ref or column["baseType"] != "timestamp"
        or column.get("aggregatable") is not True or "unit" in column or "unitProperty" in column
        or role not in ("forecast", "plannedTime", "deadline", "actualTime") or column.get("role", role) != role
    ):
        raise ReadFailure("contract")
    if "where" in via:
        where = via["where"]
        prop = required["property", where["property"]].definition
        kind, value = prop["baseType"], where["value"]
        if (
            where.keys() != {"property", "op", "value"} or where["op"] != "eq"
            or prop["objectType"] != target.ref.ref or prop.get("filterable") is not True
            or _value(kind, value) is None or (kind == "integer" and (type(value) is not int or abs(value) >= 2**53))
            or (kind == "decimal" and not re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?", value))
        ):
            raise ReadFailure("contract")


def bind_related_rule(
    access: ReadAccess, rule: RuleResult, owner: ObjectType, dependencies: Sequence[DefinitionDetail],
    output: str, duration: str, observed: datetime, time_roles: Mapping[str, TimeRole],
) -> RelatedRule:
    """仅接受已核准的时间用途、严格比较和同一条件下的时长。条件与兜底分支须同量纲。"""
    original = _original_rule(access, rule)
    inputs, outputs = original["inputs"], original["outputs"]
    if (
        original["category"] != "rule" or original["objectType"] != owner.name or "appliesAt" in original
        or not _value("timestamp", original["validFrom"]) <= observed
        or ("validUntil" in original and not observed < _value("timestamp", original["validUntil"]))
        or not all(_text(k) and k == k.strip() for k in (*inputs, output, duration))
        or output == duration or outputs.keys() != {output, duration} or inputs.keys() & outputs.keys()
        or not isinstance(time_roles, Mapping) or time_roles.keys() != inputs.keys()
    ):
        raise ReadFailure("contract")
    required = _dependencies(access, rule, owner, dependencies)
    for name, spec in inputs.items():
        _aggregate(owner, required, spec, time_roles[name])

    boolean, elapsed = outputs[output], outputs[duration]
    condition = boolean["cases"][0]["value"]
    left, right = condition["left"]["field"], condition["right"]["field"]
    value = elapsed["cases"][0]["value"]
    start, end = value["from"]["field"], value["to"]["field"]
    unit, scale = elapsed["unit"], elapsed["milliseconds"]
    measure = {"type": "duration", "unit": unit, "milliseconds": scale}
    compare = {"op": "lt", "left": {"field": left}, "right": {"field": right}}
    difference = {
        "op": "elapsed", "from": {"field": start}, "to": {"field": end},
        "measure": measure, "rounding": "truncate",
    }
    if (
        left == right or inputs.keys() != {left, right} or {start, end} != inputs.keys()
        or not _text(unit) or type(scale) is not int or scale < 1
        or not _text(boolean["label"]) or not _text(elapsed["label"])
        or not same_value(boolean, {"label": boolean["label"], "type": "boolean", "cases": [{"value": compare}]})
        or not same_value(elapsed, {**measure, "label": elapsed["label"], "cases": [
            {"when": compare, "value": difference}, {"value": {"constant": 0, "measure": measure}},
        ]})
    ):
        raise ReadFailure("contract")
    return RelatedRule(
        tuple(required.values()), frozenset(name for kind, name in required if kind == "objectType"),
        observed, frozenset(name for name, role in time_roles.items() if role == "actualTime"),
        output, duration, left, right, start, end, unit, scale,
    )
