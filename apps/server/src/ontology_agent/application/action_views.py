"""核准当前查看资格后，逐列构造卡片与证据。业务编号、内部键、票据和原始平台回执留在账本。"""

from ontology_agent.adapters.platform._read import same_value

from .action_session import require
from .quantity_presentation import number


def display_fields(sets, checked: dict) -> dict:
    """保留预检时的展示顺序和时间字段名称，防止 JSONB 排序改变阅读顺序或露出内部列名。"""
    doc = checked["definition"]
    return {
        "order": list(doc["parameters"]),
        "clock": {p: sets.doc("property", p)["name"] for p in doc["submitTime"]},
    }


def _text(value) -> str:
    if type(value) is bool:
        return "是" if value else "否"
    return str(value)


def _field(name: str, value, unit=None, origin=None):
    result = {"name": name, "value": _text(value)}
    if unit:
        result["unit"] = unit
    if origin:
        result["origin"] = origin
    return result


def _value(checked, parameter, value):
    """对象键只用本次已核准的业务显示名替代，不能把另一个对象的名称拼到修改前的值。"""
    if value is None:
        return None
    if "object" in parameter:
        for item in checked["objects"].values():
            if item["objectType"] == parameter["object"]["objectType"] and same_value(item["key"], value):
                return item["label"]
        return "原关联对象名称未核实"
    for entry in parameter.get("constraints", {}).get("oneOf", ()):
        if same_value(entry["value"], value) and entry.get("label"):
            return entry["label"]
    # 实际写入常按定点列补零。仅在展示时收起小数尾零，保留文本、指数和原回执精度。
    if parameter.get("baseType") == "decimal" and type(value) is str and "e" not in value.lower():
        return number(value)
    return _text(value)


def _unit(params, declaration, values, checked):
    unit = declaration.get("unit", {})
    if "fixed" in unit:
        return unit["fixed"]
    if key := unit.get("fromProperty"):
        for name, field in params.items():
            if field.get("property") == key and name in values:
                return values[name]
        for name, field in params.items():
            if field.get("target"):
                return checked["objects"][name]["properties"].get(key.partition(".")[2])


def _effect(doc: dict) -> str:
    """写入摘要由平台生成，业务说明可另有限定。只展示同版已授权文本，不采用工具指令。"""
    effect = doc["effect"].strip()
    note = doc.get("description")
    if not isinstance(note, str) or not note.strip() or note.strip() == effect:
        return effect
    return effect.rstrip("。") + "。" + note.strip()


def _business(item):
    """参数从可核提议还原。省略的项不会伪造成清空，补齐值与用户显式输入分开标记。"""
    checked = item["checked"]
    doc = checked["definition"]
    fields = doc["parameters"]
    preview = item.get("preview")
    values = preview["parameters"] if preview and preview["status"] == "met" else checked["parameters"]
    target = next((k for k, p in fields.items() if p.get("target")), checked["origin"])
    parameters = []
    for name in item["display"]["order"]:
        if name not in values:
            continue
        field = fields[name]
        value = _value(checked, field, values[name])
        origin = "平台补齐" if name not in checked["parameters"] else None
        parameters.append(_field(field["name"], value, _unit(fields, field, values, checked), origin))
    return dict(action=doc["name"], effect=_effect(doc), target=checked["objects"][target]["label"],
                parameters=parameters, evidenceRefs=[item["evidenceRef"]])


def _changes(item, *, applied: bool):
    """仅提交结果提供实际变更。未公开的列、被扣留的提交时刻均不从预检反填。"""
    checked = item["checked"]
    values = item["preview"]["parameters"]
    params = checked["definition"]["parameters"]
    display = item["display"]
    change, = item["result" if applied else "preview"]["changes"]
    columns = [(p["property"], p) for k in display["order"] if "property" in (p := params[k])]
    columns.extend((key, {"name": display["clock"][key]}) for key in change["submitTime"])
    rows = []
    for prop, param in columns:
        clock = prop in change["submitTime"]
        if prop not in change["set"] and not clock:
            continue
        row = {"name": param["name"]}
        if prop in change.get("before", {}):
            row["before"] = _value(checked, param, change["before"][prop])
        if clock and not applied:
            row["atSubmission"] = True
        else:
            row["after"] = _value(checked, param, change["set"][prop])
        if unit := _unit(params, param, values, checked):
            row["unit"] = unit
        rows.append(row)
    return rows


def _conditions(response):
    """平台声明的是不满足时的提示。通过时只报核实数量，避免把否定文案写成已发生的事实。"""
    conditions = response["conditions"]
    errors = [row["message"] for row in conditions if row["status"] == "failed"]
    if any(row["status"] == "unknown" for row in conditions):
        errors.append("部分条件缺少判断依据。")
    if errors:
        return errors
    count = sum(row["status"] == "met" for row in conditions)
    skipped = len(conditions) - count
    return ([f"已通过 {count} 项条件"] if count else []) + ([f"{skipped} 项不适用"] if skipped else [])


def proposal(item, meta):
    """仅将当前可审阅的一个提议投影到确认区，和账本的实际结果互斥。"""
    require(item["state"] == "validated" and item["itemRef"] == meta["itemRef"])
    return {
        **{k: meta[k] for k in ("proposalId", "proposalVersion", "itemRef", "expiresAt")},
        **_business(item), "conditions": _conditions(item["preview"]), "changes": _changes(item, applied=False),
    }


def public_item(item):
    """状态区不附带内部派发信息，只为可核实终态展示操作号。"""
    state = item["state"]
    result = {key: item[key] for key in (
        "state", "itemRef", "proposalId", "intentRef", "lastCheckedAt", "checkState", "confirmationExpiresAt", "message",
    ) if key in item}
    if "checked" not in item or state == "validated":
        return result
    result.update(_business(item))
    response = item.get("result") or item.get("preview")
    if state in ("applied", "invalid"):
        require(response and response["status"] == state)
        result["operationId"] = response["operationId"]
    if state == "applied":
        result.update(appliedAt=response["appliedAt"], changes=_changes(item, applied=True))
        if response["withheld"]:
            result["withheld"] = [f"平台未公开 {len(response['withheld'])} 项变更。"]
    if response and state in ("applied", "invalid", "drafted"):
        result["conditions"] = _conditions(response)
        parameters = item["checked"]["definition"]["parameters"]
        if response.get("parameterErrors"):
            result["parameterErrors"] = [
                _field(parameters[row["parameter"]]["name"], "必填项缺失" if row["code"] == "required" else "未通过字段约束")
                for row in response["parameterErrors"]
            ]
    return result


def evidence(item: dict, facts: list[dict]) -> dict:
    """用原件重算的核查项和同批对象构建依据，只公开同一项的范围与算式。"""
    checked = item["checked"]
    params = checked["definition"]["parameters"]
    ref = item["evidenceRef"]
    rows, formulas = [], []

    def append(label, fields):
        rows.append(dict(ref=f"{ref}_{len(rows) + 1}", state="verified", label=label, values=fields,
                         release=str(checked["release"]), observedAt=checked["asOf"]))

    append("已核对的对象", [_field(params[k]["name"], checked["objects"][k]["label"])
                       for k in item["display"]["order"] if k in checked["objects"]])
    for fact in facts:
        count = fact["count"]
        if fact["mode"] == "empty":
            fields = [_field("匹配记录", count, "条"), _field("结论", "未查到相同记录")]
        elif fact["mode"] == "nonempty":
            fields = [_field("匹配记录", count, "条"), _field("结论", "归属已核实")]
        else:
            unit, value, limit = fact["unit"], fact["requested"], fact["limit"]
            fields = [_field("计入明细", count, "条")]
            if amount := fact.get("amount"):
                fields.extend((_field("基准量", amount["baseline"], unit), _field("已计入", amount["included"], unit)))
                operands = [amount["baseline"], amount["included"]] + [d["amount"] for d in fact["deductions"]]
                formulas.append(" − ".join(operands) + f" = {limit} {unit}")
            fields.extend((_field("核实上限", limit, unit), _field("本次填写", value, unit)))
            formulas.append(f"{value} ≤ {limit} {unit}")
        append(fact["name"], fields)
    result = dict(evidenceRef=ref, items=rows)
    if formulas:
        result["formula"] = " · ".join(formulas)
    return result
