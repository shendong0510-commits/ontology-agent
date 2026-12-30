"""把本次完整核准的事件依据展开为三个局部引用，区分业务时刻、观察时刻和数据覆盖。"""

from .answer_generation import EventStatement


def present_event_evidence(
    statement: EventStatement, rule_label: str, *, lookup_through: str, linked_through: str,
    business_day: str | None = None, zone: str | None = None,
) -> dict:
    """调用方已复核全部资料。原页只给出数据水位，没有独立读取时间可填 observedAt。"""
    claim = statement.claim
    target = claim.observation.request.target
    link, rule = target.link, target.rule
    row, = claim.observation.rows
    values = dict(row.properties)
    lookup, linked, policy = statement.evidence_refs
    selection = [{"name": "对象", "value": statement.subject}]
    if business_day is not None:
        selection.append({"name": "业务日", "value": business_day})
        # 时间戳的自然日需要时区，只有实际用钟点消歧时才展示钟点。
        if zone is not None:
            selection.append({"name": "时区", "value": zone})
        if target.condition is not None:
            selection.append({"name": "业务钟点", "value": target.condition.value.isoformat()})
    actual = values[link.actual]
    if actual is None:
        # 只有证据核准的空值能到这里。未见不能改写为最终没有发生。
        actual = "截至观察时刻未见记录"
        formula = "按规则，未填写实际时刻表示暂未见到记录。将观察时刻与截止时刻比较。"
    else:
        formula = "按起止端点的包含规则，将实际时刻与窗口比较。"
    return {
        "claimId": statement.claim_id,
        "items": [
            {
                "ref": lookup, "state": "verified", "label": "对象定位",
                "coverage": f"数据覆盖至 {lookup_through}",
                "values": selection,
            },
            {
                "ref": linked, "state": "verified", "label": statement.event,
                "coverage": f"数据覆盖至 {linked_through}",
                "values": [
                    {"name": "窗口开始", "value": values[link.start]},
                    {"name": "窗口截止", "value": values[link.end]},
                    {"name": "实际时刻", "value": actual},
                    {"name": "观察时刻", "value": target.as_of, "origin": "本次提问的观察条件"},
                ],
            },
            {
                "ref": policy, "state": "verified", "label": rule_label,
                "values": [
                    {"name": "规则版本", "value": rule.version},
                    {"name": "开始时刻", "value": "含" if rule.include_start else "不含"},
                    {"name": "截止时刻", "value": "含" if rule.include_end else "不含"},
                ],
            },
        ],
        "formula": formula,
        "limitations": [],
    }
