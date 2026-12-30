"""核对原话中的业务钟点及其属性归属，筛选出与全部条件相符的读取目标。"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ontology_agent.domain.entities import EntityCandidate, EntityLookup
from ontology_agent.domain.reading import GroundingStop, Scope, Target, View
from ontology_agent.domain.temporal import ClockProposal, TimeCondition, TimeSpec

from .entity_linking import EntityLink, bind, link_entity


_CLOCK = re.compile(
    r"(?<!\d)(?<!\d[:：])([01]?[0-9]|2[0-3])"
    r"(?:\s*点(?:\s*(?:(半)|([0-5]?[0-9])\s*分))?|[:：]([0-5][0-9]))"
    r"(?!\s*[\d:：半刻分秒])"
)
_RANGE = r"[-—至到~～]"
_DATE_OR_PERIOD = re.compile(
    r"(?:[昨明前后][天日]|[上中下]午|凌晨|[早晚]上|(?:周|星期)[一二三四五六日天\d]?|"
    rf"{_CLOCK.pattern}\s*{_RANGE}|"
    r"\d+[月日号]|\d+[-./]\d+|约|[早晚迟大小]于|截至|截止到?|[<>≤≥])\s*$"
)
# 独立绑定也要核对引文外的精度与范围，不能从一刻钟或一段时间中截出整点。
_CLOCK_SUFFIX = re.compile(
    rf"\s*(?:及?[之以]?[前后]|左右|上下|多(?!少)|[零一二两三四五六七八九十]+\s*[刻分秒]|{_RANGE}\s*\d)"
)


# 交互式筛选从整句反查 HH:mm 的依据。旧提议仍要求 _CLOCK 与原位引文完全一致。
_DIGITS = "零一二三四五六七八九"
_NUMERAL = rf"[0-9]{{1,2}}|[二三四五]?十[一二三四五六七八九]?|[零〇]?[{_DIGITS}〇]|两"
_PERIOD = "凌晨|午夜|早上|今早|上午|中午|正午|下午|午后|晚上|今晚"
_QUESTION_CLOCK = re.compile(
    rf"(?:(?P<period>{_PERIOD})\s*)?"
    rf"(?<![\d{_DIGITS}〇两十百千万亿A-Za-z_.+])(?<!\d[:：])(?P<hour>{_NUMERAL})"
    rf"(?:[:：](?P<digits>[0-9]{{2}})|\s*[点时]"
    rf"(?:\s*(?:(?P<half>半)|钟?整|钟|(?P<minute>{_NUMERAL})(?P<unit>\s*分)?))?)"
)
_UNBOUND_PREFIX = re.compile(
    rf"(?:(?:[昨明前后][天日早晚]|(?:周|星期)[一二三四五六日天\d]|[\d{_DIGITS}十][年月日号]|\d{{1,4}}[-./]\d{{1,2}})的?|"
    r"(?:[Tt]|\d\d:)\d\d:\d\d(?:\.\d+)?-|"
    rf"[\d{_DIGITS}〇两十](?:点[钟半整]?|[刻分])|(?:{_PERIOD})\s*(?:\d{{0,2}}\s*(?:或|还是|/|、))?|"
    r"约|大概|大致|将近|差不多)\s*$"
)
_UNBOUND_SUFFIX = re.compile(
    rf"\s*(?:[\d{_DIGITS}〇两十百千万亿:：点半刻分秒钟整几许]|个?小时|左右|上下|前后|来钟|多(?!少)|"
    rf"[之差过]\s*[\d{_DIGITS}两十]|[.．+]\d|[Zz](?![A-Za-z]))"
)
_MINUTE_END = re.compile(r"\s*(?:$|[，。？！、,?!；;到至前后的]|[以之][前后]|开始|结束|为止)")


def _clock_number(word: str) -> int:
    """仅转换 _NUMERAL 识别的钟点数字，避免把连续的两个小时如“三四”拼成一个数。"""
    if word.isascii():
        return int(word)
    if "十" in word:
        tens, ones = word.split("十")
        return 10 * _DIGITS.index(tens or "一") + _DIGITS.index(ones or "零")
    return _DIGITS.index(word[-1].replace("两", "二").replace("〇", "零"))


def _local_hour(word: str, period: str | None) -> int | None:
    """数字沿用 24 小时制。中文一至十二点需明确时段，不能靠提议反推上午或下午。"""
    hour = _clock_number(word)
    if hour > 23:
        return None
    if period is None:
        return hour if word.isascii() or hour == 0 or hour > 12 else None
    if period == "午夜":
        return 0 if hour in (0, 12) else None
    if period == "凌晨":
        return hour % 12 if hour <= 6 or hour == 12 else None
    if period in ("早上", "今早", "上午"):
        return hour if 0 < hour < 12 else None
    if period == "正午":
        return 12 if hour == 12 else None
    if period == "中午":
        return {11: 11, 12: 12, 1: 13, 13: 13}.get(hour)
    if hour == 0:
        return None
    local = hour + 12 if hour < 12 else hour
    # “晚上两点”及“晚上十二点”涉及换日，不能套用下午的换算。
    return None if period in ("晚上", "今晚") and local < 17 else local


def question_clocks(question: str) -> Iterator[tuple[tuple[int, int], time]]:
    """逐处返回可独立核实的原文范围和钟点。日期、时区和比较运算由调用方另核。"""
    for match in _QUESTION_CLOCK.finditer(question):
        if _UNBOUND_PREFIX.search(question, 0, match.start()) or _UNBOUND_SUFFIX.match(question, match.end()):
            continue
        hour = _local_hour(match["hour"], match["period"])
        part = match["minute"]
        if part and not match["unit"]:
            # 省略“分”只接收“零五”“二十”等明确读法，不能从小数或时长截取钟点。
            if (len(part) == 1 and part != "十") or not _MINUTE_END.match(question, match.end()):
                continue
        minute = 30 if match["half"] else _clock_number(part or match["digits"] or "0")
        if hour is not None and minute < 60:
            yield match.span(), time(hour, minute)


@dataclass(frozen=True)
class TimeBinding:
    """仅 bound 可交给候选筛选。用途不唯一时澄清，其他缺项不能靠去掉条件继续。"""

    as_of: str
    reason: Literal["bound", "ambiguous", "invalid_field", "invalid_clock"]
    condition: TimeCondition | None = None


def parse_instant(value: str | None) -> datetime | None:
    """只用带偏移且精度可核实的时刻比较候选、观察时点和来源水位。"""
    # fromisoformat 会静默截去微秒后的数字，可能把晚于整点的候选判为恰好命中。
    if not isinstance(value, str) or re.search(r"[.,][0-9]{7}", value):
        return None
    try:
        instant = datetime.fromisoformat(value.upper())
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else None


def local_instant(day: date, clock: time, zone: ZoneInfo) -> datetime | None:
    """钟点和午夜都可能被时区切换跳过或重复。两种 fold 偏移不同时无法唯一还原。"""
    value = datetime.combine(day, clock, zone)
    return value if value.utcoffset() == value.replace(fold=1).utcoffset() else None


def _clock(question: str, proposal: ClockProposal, *, span: tuple[int, int] | None = None) -> time | None:
    """按原位核实完整钟点。只有调用方已独立核准比较端点时才传入包含比较词的区间。"""
    match = _CLOCK.match(question, proposal.start)
    if not match or match.start() != proposal.start or match.group() != proposal.text:
        return None
    # 先核原文再检查区间外的修饰，避免把日期、时段、约数或未核定的截止条件读成等值。
    start, end = span or match.span()
    if not 0 <= start <= match.start() < match.end() <= end <= len(question):
        return None
    if _DATE_OR_PERIOD.search(question[:start]) or _CLOCK_SUFFIX.match(question, end):
        return None
    return time(int(match[1]), 30 if match[2] else int(match[3] or match[4] or 0))


def bind_time(question: str, object_type: str, as_of: str, spec: TimeSpec) -> TimeBinding:
    """按任务时区确定观察日。业务条件允许晚于观察时点，不扩大可读事实的时间范围。"""
    proposal = spec.proposal
    fields = {item.attribute: item.source for item in spec.fields if item.owner == object_type}
    if not object_type.strip() or proposal.attribute not in fields or any(
        not name.strip() or not source.strip() for name, source in fields.items()
    ):
        return TimeBinding(as_of, "invalid_field")
    if len(fields) > 1:
        return TimeBinding(as_of, "ambiguous")

    observed = parse_instant(as_of)
    clock = _clock(question, proposal)
    if observed is None or clock is None:
        return TimeBinding(as_of, "invalid_clock")
    try:
        zone = ZoneInfo(spec.zone)
        value = local_instant(observed.astimezone(zone).date(), clock, zone)
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        return TimeBinding(as_of, "invalid_clock")
    if value is None:
        return TimeBinding(as_of, "invalid_clock")

    condition = TimeCondition(
        object_type, proposal.attribute, "eq", value, proposal.start, proposal.text, fields[proposal.attribute],
    )
    return TimeBinding(as_of, "bound", condition)


def matches_time(condition: TimeCondition, value: str | None) -> bool | None:
    """按实际时刻核对一条候选的属性值。未知不能当作排除依据，否则可能制造唯一项。"""
    instant = parse_instant(value)
    if condition.operator != "eq" or instant is None:
        return None
    return instant == condition.value


def bind_lookup(
    lookup: EntityLookup, *, scope: Scope, question: str, as_of: str, clock: TimeSpec | None,
    explicit: str | None = None, inherited: str | None = None,
) -> tuple[EntityLink, TimeCondition | None] | str:
    """计数与事件共用原查找的整组消歧。唯一命中时一并返回起点的钟点条件。"""
    proof = lookup.evidence
    if proof and proof.basis and proof.basis.time is not clock:
        # 不能在读完范围后移除钟点，也不能改用另一个恰好能筛出唯一行的钟点。
        return "unverified"
    condition = None
    predicate = None
    if clock is not None:
        timing = bind_time(question, lookup.rule.object_type, as_of, clock)
        condition = timing.condition
        if condition is None:
            return timing.reason

        # 即使用户明确点选，也先核对该记录的真实属性，不能给其他记录补上所问时间。
        def predicate(item: EntityCandidate) -> bool | None:
            return matches_time(condition, item.attributes.get(condition.attribute))

    elif parse_instant(as_of) is None:
        return "invalid_clock"

    link = link_entity(
        lookup, scope=scope, question=question, explicit=explicit, inherited=inherited,
        predicate=predicate, as_of=as_of,
    )
    return (link, condition) if link.candidate is not None else link.reason


def bind_target(view: View, inherited: str | None) -> tuple[Target | None, str]:
    """按当前授权视图重绑，返回可读目标和固定分类。inherited 只接受记忆模块复核过的引用。"""
    data = view.grounding
    if isinstance(data, GroundingStop):
        return None, data.reason
    if view.explicit_ref is None and view.follow_up is not None:
        if inherited is None or (data is not None and view.follow_up.object_type != data.lookup.rule.object_type):
            return None, "invalid_ref"
    if data is None:
        target = bind(view.candidates, view.explicit_ref, inherited)
        if target is None:
            return None, "ambiguous" if view.candidates else "no_match"
        return target, "bound"

    proof = data.lookup.evidence
    if proof and proof.basis:
        # 即便从事件交接取到了完整范围，回看许可也不能证明计数所需的实时覆盖。
        if proof.basis.review_cutoff is not None:
            return None, "unverified"
        if data.lookup.rule.by == "attributes" and proof.basis.task_id != view.task_id:
            return None, "stale"
    result = bind_lookup(
        data.lookup, scope=view.scope, question=view.question, as_of=data.as_of, clock=data.time,
        explicit=view.explicit_ref, inherited=inherited,
    )
    if isinstance(result, str):
        return None, result
    link, condition = result
    return Target(
        link.candidate.ref, data.metric, data.as_of, data.unit, data.empty_means_zero,
        object_type=data.lookup.rule.object_type, condition=condition, sources=link.sources,
    ), "bound"
