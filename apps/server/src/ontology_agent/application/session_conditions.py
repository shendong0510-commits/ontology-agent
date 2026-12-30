"""从本轮可见的定位字段和明确操作数识别互斥更正。模型仍负责选择原成员、原条件或独立起查。"""

import re

from ontology_agent.adapters.platform.query import _COMPARE, _value
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.agent.grounding.semantic_binding import _CLOCK_SUFFIX, _DATE_OR_PERIOD, question_clocks
from ontology_agent.domain.grounding import Mention

from .object_sets import ObjectSets
from .read_catalog import ReadCatalog
from .set_filters import SetFilter, _time_terms


def _named(row: dict, question: str) -> bool:
    """只按已批准的名称和别名识别显式归属，内部 API 名不参与匹配。"""
    return any(s and s in question for s in (row.get("name"), *row.get("aliases", ())))


def _identifier(question: str, old: SetFilter, separator: str | None, clocks: tuple) -> str | None:
    """只有一个完整独立编号才可提前排除原批次。日期、钟点片段和不同形式的数值不作证据。"""
    values = set()
    for hit in re.finditer(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", question):
        value = hit.group()
        if any(a < hit.end() and hit.start() < b for (a, b), _ in clocks):
            continue
        if separator and not valid_segment(question, Mention(hit.start(), value), separator):
            continue
        if (value.isdecimal() != old.value.isdecimal() or value.isalpha() != old.value.isalpha()
                or re.fullmatch(r"\d{4}-\d\d-\d\d", value)):
            continue
        values.add(value)
    return next(iter(values)) if len(values) == 1 else None


class SessionConditions:
    """首包的更正要求签发后不再改变。执行时另核新提议，不能反向改写已发清单。"""

    def __init__(self, sets: ObjectSets, book: ReadCatalog, where: tuple[SetFilter, ...]):
        self._sets = sets
        self._where = where
        self.required = tuple(self._changes(book))

    def _changes(self, book: ReadCatalog):
        """只认可唯一归属的值。其他类型的编号或其他时间列仍可作为本轮附加限定。"""
        question = self._sets.session.view.question
        clocks = tuple(question_clocks(question))
        entries = book._entries
        named = {k for k, row in entries.items() if k.startswith(("p", "t")) and _named(row, question)}
        suffixes = {e["suffixField"] for e in entries.values() if "suffixField" in e}
        enum_values = {value for e in entries.values() for value in e.get("enumValues", ())}
        for old in dict.fromkeys(self._where):
            token = book.ids[self._sets._refs[old.field]]
            column = entries[token]
            owner = column["owner"]
            if old.op == "suffix" or old.op == "eq" and column.get("role") in ("code", "identifier"):
                # 裸编号只可归到唯一已声明末段。明确点名了另一列或命中可见枚举时，留待实际提议定归属。
                if named - {owner, token} or not named and suffixes != {token}:
                    continue
                spec = self._sets._catalog[book.refs[owner]].get("scopedIdentifier", {})
                value = _identifier(question, old, spec.get("separator"), clocks)
                if value and value not in enum_values:
                    term = SetFilter(old.field, "suffix" if token in suffixes else "eq", value)
                    if self._conflict(old, term):
                        yield term
            elif old.op == "eq" and column.get("type") == "timestamp" and len(clocks) == 1:
                (start, end), clock = clocks[0]
                # 钟点是比较边界时不能提前认定为等值。执行时按实际操作符核实是否互斥。
                if (_DATE_OR_PERIOD.search(question, 0, start) or _CLOCK_SUFFIX.match(question, end)
                        or any(sign in question for sign in "<>≤≥≠")):
                    continue
                candidates = {k for k, row in entries.items() if row.get("type") == "timestamp" and k.startswith("p")}
                if (named & candidates or candidates) == {token}:
                    term = SetFilter(old.field, "eq", clock.strftime("%H:%M"))
                    if self._conflict(old, term):
                        yield term

    def _conflict(self, old: SetFilter, new: SetFilter) -> bool:
        """同一字段才比较。时间使用本轮时区及业务日绑定，末段按发布的分隔符比较。"""
        if old.field != new.field:
            return False
        sets = self._sets
        row = sets._rows[old.field]
        kind = row["baseType"]
        if kind in ("date", "timestamp"):
            if any(op not in _COMPARE or op == "contains" for op in (old.op, new.op)):
                return False
            a = _time_terms(old, sets.session, sets.intent, kind, old.value)
            b = _time_terms(new, sets.session, sets.intent, kind)
            for point, bounds in ((a, b), (b, a)):
                if len(point) == 1 and point[0].op == "eq":
                    value = _value(kind, point[0].value)
                    return not all(_COMPARE[p.op](value, _value(kind, p.value)) for p in bounds)
            return False
        if old.op not in ("eq", "suffix") or new.op not in ("eq", "suffix"):
            return False
        # 闭集状态也会变化。查原批次的新状态时只核实身份，不能拿上轮状态排除本轮命中。
        if row.get("role") not in ("code", "identifier"):
            return False
        if old.op == new.op:
            return _value(kind, old.value) != _value(kind, new.value)
        full, suffix = (old, new) if old.op == "eq" else (new, old)
        owner = next(r for r in sets._rows if r.kind == "objectType" and r.ref == row["objectType"])
        separator = sets._rows[owner].get("scopedIdentifier", {}).get("separator")
        return bool(separator and not full.value.endswith(separator + suffix.value))

    def check_fixed(self, terms: tuple[SetFilter, ...]) -> None:
        """其他列可以追加，明确排斥原定位条件时只能换源。"""
        if any(self._conflict(old, new) for new in terms for old in self._where):
            raise QuantityGap("change_source")

    def retained(self, terms: tuple[SetFilter, ...]) -> tuple[SetFilter, ...]:
        """同一字段只保留新约束。必改项不得漏填或以其他值顶替，新值随后照常核对出处。"""
        for expected in self.required:
            if not any(t.field == expected.field and t.op == expected.op and not self._conflict(expected, t)
                       for t in terms):
                raise QuantityGap("change_source")
        changed = {t.field for t in terms}
        return tuple(t for t in self._where if t.field not in changed)
