"""目录外发和筛选绑定共用同一份枚举核验。审批来自服务端，不能从标签或实例取值推导。"""

from collections.abc import Mapping

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.grounding import usable


def matches_enum(
    rows: Mapping[CatalogRef, dict], owner: CatalogRef, field: CatalogRef, approved: tuple[str, ...],
) -> bool:
    """按本次类型、属性版本和发布顺序逐项比对。列名和角色都不能代替独立审批。"""
    if type(approved) is not tuple or not approved or owner.kind != "objectType" or field.kind != "property":
        return False
    subject, column = rows.get(owner, {}), rows.get(field, {})
    for ref, row in ((owner, subject), (field, column)):
        if (row.get("kind"), row.get("id"), row.get("version")) != ref or not usable(row.get("status"), False):
            return False
    if (
        column.get("objectType") != owner.ref or not field.ref.startswith(owner.ref + ".")
        or column.get("baseType") != "string" or "role" in column and column["role"] != "status"
    ):
        return False
    # 即使未标角色，标题、主键、业务编号及其分区也可能承载身份信息。
    primary, scoped = subject.get("primaryKey", {}), subject.get("scopedIdentifier", {})
    if (
        type(primary) is not dict or type(scoped) is not dict
        or field.ref in (primary.get("property"), subject.get("displayProperty"))
        or any(field.ref == scoped.get(k) for k in ("code", "plant", "businessDate"))
    ):
        return False
    declared = column.get("oneOf")
    if type(declared) is not list or len(declared) != len(approved):
        return False
    seen = set()
    for value, item in zip(approved, declared, strict=True):
        if (
            type(value) is not str or not value.strip() or not value.isprintable() or value in seen
            or type(item) is not dict or not item.keys() <= {"value", "label"}
            or type(item.get("value")) is not str or item["value"] != value
            or type(item.get("label", "")) is not str
        ):
            return False
        seen.add(value)
    # 阻止把原件编号或描述作为选项外发，标签本身从不进入结果。
    return column.get("description") not in seen and all(
        ref.ref not in seen and row.get("apiName") not in seen for ref, row in rows.items()
    )
