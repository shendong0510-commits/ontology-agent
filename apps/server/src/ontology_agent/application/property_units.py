"""按本体核对量值与单位列的对应。已发布的声明同时约束原值读取、属性定位和明细核算。"""


def same_unit(listed: dict, detail: dict) -> bool:
    """任一侧单独出现声明也是冲突，不能把缺字段当成显式空值。"""
    return all(
        (key in listed) == (key in detail) and listed.get(key) == detail.get(key)
        for key in ("unit", "unitProperty")
    )


def matches_unit(
    detail: dict, *, fixed: str | None, column: str | None, listed: dict | None = None,
) -> bool:
    """目录和详情须给出相同的单一声明。两处都未声明时，旧读法仍可另凭受信规则核准。"""
    if listed is not None and not same_unit(listed, detail):
        return False
    if "unit" in detail:
        value = detail["unit"]
        return "unitProperty" not in detail and type(value) is str and bool(value.strip()) and value == fixed
    if "unitProperty" in detail:
        value = detail["unitProperty"]
        return type(value) is str and bool(value.strip()) and value == column
    return True
