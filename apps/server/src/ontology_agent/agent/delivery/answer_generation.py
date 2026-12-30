"""将已登记的事件判断投影为当前可见的目标和事实，草稿不能提供新事实。"""

import re
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime

from ontology_agent.domain.event_window import EventClaim, event_instant


@dataclass(frozen=True, slots=True, repr=False)
class EventStatement:
    """运行端将引用绑定到原断言后供内部核对。三个局部引用依次指向定位、关联与规则。"""

    claim: EventClaim
    subject: str
    event: str
    claim_id: str
    evidence_refs: tuple[str, str, str]


@dataclass(frozen=True)
class EventPresentation:
    """只有 goal 和非空 claim 可用于接口响应，草稿拒绝标记仅用于内部追查。"""

    goal: dict[str, str]
    claim: dict[str, str | list[str]] | None
    draft_rejected: bool


def same_record(expected: object, proposed: object) -> bool:
    """逐字段比对登记值和复核副本。普通等值会忽略时间条件的原文与出处，且允许布尔值代替整数键。"""
    if expected is proposed:
        return True
    if type(expected) is not type(proposed):
        return False
    if isinstance(expected, datetime):
        # 同一瞬间转到另一时区后显示的日期、钟点和偏移可能都变了。
        return expected.isoformat() == proposed.isoformat()
    if is_dataclass(expected):
        return all(same_record(getattr(expected, f.name), getattr(proposed, f.name)) for f in fields(expected))
    if isinstance(expected, (tuple, list)):
        return len(expected) == len(proposed) and all(same_record(a, b) for a, b in zip(expected, proposed))
    if isinstance(expected, dict):
        return expected.keys() == proposed.keys() and all(same_record(v, proposed[k]) for k, v in expected.items())
    return expected == proposed


def _local_ref(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def _event_text(statement: EventStatement) -> str:
    """状态由证据模块判定。只比较是否恰在端点以解释措辞，展示始终使用原始时间串。"""
    claim = statement.claim
    target = claim.observation.request.target
    link, rule = target.link, target.rule
    row, = claim.observation.rows
    values = dict(row.properties)
    start, end, actual = values[link.start], values[link.end], values[link.actual]
    subject = f"{statement.subject}的{statement.event}"
    if actual is None:
        # 尚未过截止也可能还没到开始时间，不能写成事件在窗内。
        state = {"unseen_past_end": "已过截止", "unseen_not_past_end": "尚未过截止"}[claim.status]
        text = f"截至 {target.as_of}，未见{subject}记录，按规则{state}。"
    else:
        state = {"early": "按规则判为提前", "in_window": "在窗口内", "late": "按规则已超过截止"}[claim.status]
        instant = event_instant(actual)
        edge = ""
        if instant == event_instant(end):
            edge = "恰在截止时刻，"
        elif instant == event_instant(start):
            edge = "恰在开始时刻，"
        text = f"{subject}{edge}{state}。实际时刻为 {actual}，观察时刻为 {target.as_of}。"
    lower = "含" if rule.include_start else "不含"
    upper = "含" if rule.include_end else "不含"
    return f"{text}窗口从 {start}（{lower}）到 {end}（{upper}）。"


def present_event(
    registered: EventClaim | None, *, goal_id: str, approved: EventStatement | None,
    draft: EventStatement | None = None, confirmed_window: bool = False,
) -> EventPresentation:
    """运行端逐项核权并分配引用后调用。缺少核准材料只保留目标，措辞有误则整项回退。"""
    if not _local_ref(goal_id):
        raise ValueError("需要有效的局部目标引用")
    goal = {"goalId": goal_id, "kind": "fact"}
    if (
        not isinstance(registered, EventClaim) or type(approved) is not EventStatement
        or not same_record(registered, approved.claim)
        or registered.basis != "current_records" or registered.observation.coverage != "complete"
        or not all(isinstance(label, str) and label.strip() for label in (approved.subject, approved.event))
        or not _local_ref(approved.claim_id) or type(approved.evidence_refs) is not tuple
        or len(approved.evidence_refs) != 3
        or not all(map(_local_ref, approved.evidence_refs)) or len(set(approved.evidence_refs)) != 3
    ):
        return EventPresentation(
            {**goal, "coverage": "unknown", "gap": "目前无法核实这项目标。"}, None, draft is not None,
        )
    # 范围与回看依据不单独写入正文，仍须随整份断言核对，草稿不能删改。
    rejected = draft is not None and not same_record(approved, draft)
    # 仅说明用户确认的窗口核对。事件名来自本次获准的断言，不能把原问中的状态词当成规则含义。
    scope = f"本次只核实{approved.event}是否在窗口内。" if confirmed_window else ""
    claim = {
        **goal, "claimId": approved.claim_id, "text": scope + _event_text(approved),
        "asOf": registered.observation.request.target.as_of, "evidenceRefs": list(approved.evidence_refs),
    }
    return EventPresentation({**goal, "coverage": "complete"}, claim, rejected)
