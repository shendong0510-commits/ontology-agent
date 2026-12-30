"""把对象集条件绑定到原问、逐列核准的枚举、业务日和观察时点。关联终点按返回原值核对。"""

import re
from dataclasses import dataclass
from datetime import date, time, timedelta

from ontology_agent.adapters.platform import CatalogRef, Condition, DefinitionDetail
from ontology_agent.adapters.platform.query import _COMPARE, _can_filter, _value
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.semantic_binding import local_instant, question_clocks
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .enum_values import matches_enum
from .filtered_goal import _QUALIFIER, _QUANTITY
from .first_lookup import FirstLookup
from .published_event import EventIntent
from .scoped_identifier import identifier_range


@dataclass(frozen=True, repr=False)
class SetFilter:
    """模型仅提议列、操作和值。enum_values 只能由服务端从该列本次可见且已批准的目录注入。"""

    field: DefinitionRef
    op: str
    value: str
    enum_values: tuple[str, ...] = ()


@dataclass(frozen=True, repr=False)
class Predicate:
    """传输值保持平台格式。即便同列不能下推，仍按同一声明做精确比较。"""

    field: DefinitionRef
    op: str
    value: str | bool
    separator: str = ""

    def condition(self, column: DefinitionDetail) -> Condition | None:
        if _can_filter(column.definition, self.op):
            return Condition(column, self.op, self.value)
        return None

    def matches(self, column: DefinitionDetail, raw: object) -> bool | None:
        """None 是缺少比较依据。只有明确询问是否有值时才将空值作为可判定的条件。"""
        if self.op in ("present", "absent"):
            # 调用方已核实该行确实返回了这列。数值零和布尔假都有值。
            present = raw is not None and (type(raw) is not str or bool(raw.strip()))
            return present if self.op == "present" else not present
        kind = column.definition["baseType"]
        actual = _value(kind, raw)
        if actual is None or kind == "string" and not actual.strip():
            return None
        if self.op == "suffix":
            _, separator, last = actual.rpartition(self.separator)
            return bool(separator) and last == self.value
        return _COMPARE[self.op](actual, _value(kind, self.value))


def _clock_in_question(question: str, value: str) -> time:
    """接受等值的本地钟点写法。不能截取秒数、日期或把下午的钟点当成上午。"""
    if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", value, flags=re.ASCII):
        raise QuantityGap("invalid_time")
    expected = time(*map(int, value.split(":")))
    if any(clock == expected for _, clock in question_clocks(question)):
        return expected
    raise QuantityGap("invalid_time")


def _time_terms(
    term: SetFilter, session: FirstLookup, intent: EventIntent, kind: str, source: str | None = None,
) -> tuple[Predicate, ...]:
    """日期等值在时刻列上表示本地自然日。用下一日午夜作开端点，不能假定每个自然日都是 24 小时。"""
    ref, op, word = term.field, term.op, term.value
    zone = session.directory_zone(session.view.zone)
    day = intent.business_date(zone.key) if zone else None
    if not day:
        raise QuantityGap("invalid_day")
    if word == "today" and kind == "date":
        return (Predicate(ref, op, day),)
    if word == "now" and kind == "timestamp":
        return (Predicate(ref, op, intent.as_of),)

    def boundary(clock: time, offset: int = 0) -> str:
        stamp = local_instant(date.fromisoformat(day) + timedelta(days=offset), clock, zone)
        if stamp is None:
            raise QuantityGap("invalid_time")
        return stamp.isoformat()

    if word == "today" and kind == "timestamp":
        if op == "eq":
            return (Predicate(ref, "gte", boundary(time())), Predicate(ref, "lt", boundary(time(), 1)))
        if op in ("lte", "gt"):
            return (Predicate(ref, "lt" if op == "lte" else "gte", boundary(time(), 1)),)
        return (Predicate(ref, op, boundary(time())),)
    if source is None:
        source = session.view.question
    if word in source and _value(kind, word) is not None:
        return (Predicate(ref, op, word),)
    if kind == "timestamp":
        return (Predicate(ref, op, boundary(_clock_in_question(source, word))),)
    raise QuantityGap("invalid_time")


def bind_filters(
    session: FirstLookup, rows: dict[CatalogRef, dict], owner: CatalogRef, terms: tuple[SetFilter, ...],
    intent: EventIntent, plant: DefinitionRef | None, *, inherited: tuple[SetFilter, ...] = (),
) -> tuple[Predicate, ...]:
    """只对服务端恢复的原条件本身沿用旧出处。同值的新提议仍须从当前问题或当列闭集核准。"""
    props = {DefinitionRef(*r): d for r, d in rows.items() if r.kind == "property"}
    result = []
    for term in terms:
        if type(term) is not SetFilter or type(term.field) is not DefinitionRef:
            raise QuantityGap("invalid_field")
        field, op, value = term.field, term.op, term.value
        doc = props.get(field)
        if not doc or doc.get("objectType") != owner.ref:
            raise QuantityGap("invalid_field")
        if type(value) is not str or type(op) is not str or op not in (*_COMPARE, "suffix", "present", "absent"):
            raise QuantityGap("invalid_condition")
        if op in ("present", "absent"):
            if value != "" and (op, value) != ("present", "true"):
                raise QuantityGap("invalid_condition")
            result.append(Predicate(field, op, ""))
            continue
        if not value.strip() or "\x00" in value:
            raise QuantityGap("invalid_condition")
        retained = any(term is old for old in inherited)
        question = value if retained else session.view.question
        kind = doc.get("baseType")
        if op in ("contains", "suffix") and kind != "string" or kind in ("boolean", "string") and op in (
            "gt", "gte", "lt", "lte",
        ):
            raise QuantityGap("invalid_condition")
        if kind in ("date", "timestamp"):
            result.extend(_time_terms(term, session, intent, kind, question))
            continue
        # 原问之外只允许该列核准闭集的精确等值，不能把枚举借给片段、末段或分区条件。
        if value not in question and not (
            op == "eq" and field != plant
            and matches_enum(rows, owner, CatalogRef(field.kind, field.ref, field.version), term.enum_values)
            and value in term.enum_values
        ):
            raise QuantityGap("invalid_mention")
        if op == "suffix":
            # 题中相同片段可能先出现在完整编码里。只要有独立可核实的一处，就能定位该末段。
            for hit in re.finditer(re.escape(value), question):
                spec = identifier_range(session, rows, owner, Mention(hit.start(), value), intent,
                                        verified_segment=value if retained else None)
                if spec != "invalid_mention":
                    break
            if isinstance(spec, str):
                raise QuantityGap(spec)
            if DefinitionRef(*spec.identifier) != field or DefinitionRef(*spec.conditions[0].field) != plant:
                raise QuantityGap("invalid_field")
            result.append(Predicate(field, op, value, spec.separator))
            continue
        if kind in ("decimal", "integer"):
            # 原话也可把数值与单位写成一项。单位来自同行列时必须同时限定，不能只取裸数。
            if amount := _QUANTITY.fullmatch(value):
                if _QUALIFIER.search(amount[2]):
                    raise QuantityGap("invalid_condition")
                scale = next((r for r in props if r.ref == doc.get("unitProperty")), None)
                if scale and props[scale].get("objectType") == owner.ref:
                    result.append(Predicate(scale, "eq", amount[2]))
                elif doc.get("unit") != amount[2]:
                    raise QuantityGap("unit_mismatch")
                value = amount[1]
            if not re.search(r"(?<![-\d.])" + re.escape(value) + r"(?!\d|\.\d)", question):
                raise QuantityGap("invalid_mention")
        raw = value == "true" if kind == "boolean" and value in ("true", "false") else value
        if _value(kind, raw) is None:
            raise QuantityGap("invalid_condition")
        result.append(Predicate(field, op, raw))
    return tuple(dict.fromkeys(result))
