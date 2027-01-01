"""把一轮实查结果投影给模型，按已披露成员反查跟进对象。名称、真实键和原件只留在服务端。"""

from decimal import Decimal
from types import SimpleNamespace

from ontology_agent.adapters.models.read_tools import ReadView, _anonymous_value
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .derive_facts import Compared, Evaluated, Measured
from .interactive_titles import subject
from .interactive_values import SubjectTitles
from .object_sets import Key, ObjectSet
from .read_catalog import ReadCatalog
from .read_result import Finding, chain, column_key


_MEMBER_LIMIT = 64
_LINK_LIMIT = 96
_VALUE_LIMIT = 128


def feedback_gap(reason: str) -> str:
    """回传可操作的原因。上游错误原文及授权细节不能进入下一轮。"""
    if reason in {"unknown_ref", "wrong_owner", "wrong_direction", "ambiguous", "missing_input",
                  "missing_source", "unchanged", "budget", "invalid_request", "unit_mismatch", "different_scope",
                  "invalid_items", "no_unique_subject", "incomplete_origin"}:
        return reason
    if reason in {"wrong_origin", "invalid_field", "invalid_measure", "invalid_rule"}:
        return "wrong_owner"
    if reason in {"invalid_link", "missing_origin", "wrong_keys"}:
        return "wrong_direction"
    if reason in {"invalid_mention", "invalid_condition", "invalid_time", "invalid_day", "invalid_range"}:
        return "bad_value"
    if reason in {"missing_column", "missing_key", "missing_baseline"}:
        return "missing_input"
    if reason in {"no_matches", "unlinked"}:
        return "not_found"
    if reason in {"stale", "scope_mismatch", "missing_scope"}:
        return "different_scope"
    if reason in {"unsupported", "invalid_operation", "unavailable"}:
        return "unsupported"
    return "incomplete"


class Projection:
    """每次领取重新编号。只在当前数据清单内用同一匿名号表示同一行。"""

    def __init__(self, book: ReadCatalog):
        self.book = book
        self._labels = {}
        self._members: dict[str, dict[str, Key]] = {}
        self._visible = set()

    def _id(self, owner, key) -> str:
        return self._labels.setdefault((owner.detail.ref, key), f"r{len(self._labels) + 1}")

    def disclose(self, feedback, facts: dict[str, Finding], *, intent, zone, catalog) -> None:
        """按同批已核原件判断能否称呼对象。只补本轮新摘要，不回写已发出的消息前缀。"""
        fresh = self._members.keys() - self._visible
        if not fresh:
            return
        # 与交付共用名称、列权及关联核验。只外发是否缺名，父任务的原值不参与判断。
        titles = SubjectTitles(SimpleNamespace(facts=tuple(facts.values()), intent=intent, zone=zone, catalog=catalog))
        for row in feedback:
            for layer in (row, *row.get("origins", ())):
                handle = layer.get("handle")
                if handle in fresh:
                    node = facts[handle].original
                    if any(not titles.named(node, r) for r in node.rows[:len(layer["members"])]):
                        layer["needs_label"] = True
        self._visible.update(fresh)

    def includes(self, handle: str, items: list[str]) -> bool:
        """纠错候选和执行使用同一批已披露的成员。"""
        return handle in self._visible and all(i in self._members[handle] for i in items)

    def selected(self, handle: str, items: list[str]) -> tuple[Key, ...]:
        """按该结果实际披露的成员反查实键。其他集合、路径上游和被截短的行都不在此映射中。"""
        if not self.includes(handle, items):
            raise QuantityGap("invalid_items")
        return tuple(key for label, key in self._members[handle].items() if label in items)

    def follow_ups(self, options, requested: dict[str, Finding], mapping: dict[str, str]) -> tuple[tuple, bool]:
        """返回可核实的跟进范围及是否有选择失效。坏选项既不能扩大为整组，也不取消其他有效点选。"""
        if type(options) is not list:
            return (), True
        whole, selected = set(), {}
        rejected = False
        for option in options:
            if (type(option) is not dict or option.keys() != {"ref", "items"}
                    or type(option["ref"]) is not str or type(option["items"]) is not list):
                rejected = True
                continue
            ref = mapping.get(option["ref"], option["ref"])
            if ref not in requested:
                rejected = True
                continue
            if not option["items"]:
                whole.add(ref)
            elif ref in self._visible:
                members = self._members[ref]
                for item in option["items"]:
                    if type(item) is str and item in members:
                        target = subject(requested[ref].original, members[item])
                        selected.setdefault(ref, {})[target] = None
                    else:
                        rejected = True
            else:
                rejected = True
        choices = tuple((h, () if h in whole else tuple(selected[h])) for h in requested if h in whole or h in selected)
        return choices, rejected

    def _show_members(self, fact: Finding) -> list[str]:
        """同一实键沿用匿名号，但可选的行按引用独立登记，不能借其他层的行号绕过摘要截取。"""
        source = fact.original
        shown = {self._id(source.owner, key): key for key in source.keys[:_MEMBER_LIMIT]}
        self._members[fact.handle] = shown
        return list(shown)

    def summary(self, fact: Finding, view: ReadView, refs: list[str], *, origins: tuple[Finding, ...] = ()) -> dict:
        """投影有界样本，保留真实总行数。截短只影响模型视图，证据和计算始终覆盖全部已核行。"""
        out = fact.result
        data = dict(tool=fact.kind, status="ok", handle=fact.handle, refs=refs)
        if fact.subset:
            data["subset"] = True
        pairs, cells = {}, []
        incomplete = False
        if selection := fact.selection:
            # 筛选计数针对函数主体。沿关联查出的终点可能合并或一对多，仍单独报告 count。
            data["selection"] = dict(matched=len(selection.matched), excluded=len(selection.excluded),
                                     unknown=len(selection.unknown))
            incomplete = bool(selection.unknown)

        def add(item, field, value, unit=None):
            if isinstance(value, Decimal):
                value = format(value, "f")
            if not _anonymous_value(value):
                return
            cell = dict(field=field, value=value)
            if item:
                cell["item"] = item
            if unit in view.units:
                cell["unit"] = unit
            cells.append(cell)

        if details := fact.breakdown:
            # 只报告已对账的分笔。未知、证空和量为零分别表示，不能用差额反推分笔值。
            count = len(out.rows)
            for key, checked in details.items:
                subject = self._id(out.parent.owner, key)
                # 已明确不满足计入条件也是有效判断，不能诱发模型反复查同一组明细。
                incomplete |= checked.gap not in (None, "ineligible")
                if checked.difference is not None and checked.parents:
                    add(subject, "unallocated", checked.difference, checked.parents[0].unit)
                if not checked.parents and not checked.gap:
                    add(subject, "no_parts", True)
                for part in checked.parents:
                    label = self._id(out.owner, part.key)
                    pairs[subject, label] = None
                    add(label, "eligible", part.eligible)
                    add(label, "baseline", part.baseline, part.unit)
                    if not part.gap:
                        add(label, "total", part.included, part.unit)
                        add(label, "difference", part.difference, part.unit)
                    incomplete |= part.gap not in (None, "ineligible")
        elif isinstance(out, ObjectSet):
            count = len(out.rows)
            for level in chain(out):
                incomplete |= any(reason == "unresolved" for _, reason in level.gaps)
                # 仅披露通过所有筛选的来源。沿途未命中的行即使在原页也不得进入摘要。
                selected = {pk for keys in out.ancestors(level).values() for pk in keys}
                names = {d.ref.ref: column_key(d) for d in level.columns}
                for row in level.rows:
                    if row.key not in selected:
                        continue
                    label = self._id(level.owner, row.key)
                    if level.parent:
                        for origin in row.origins:
                            pairs[self._id(level.parent.owner, origin), label] = None
                    values = row.properties
                    for column in level.columns:
                        ref = self.book.ids.get(column.ref)
                        if DefinitionRef(*column.ref) not in fact.columns:
                            continue
                        value = values.get(column_key(column))
                        if ref in view.text_ids:
                            # 发布声明和本次审批缺一不可。脏值、未登记的新值和普通文本均只报告是否有值。
                            if type(value) is str and value in view.enums.get(ref, ()):
                                cells.append(dict(item=label, field=ref, value=value))
                            else:
                                cells.append(dict(item=label, field=ref, present=bool(value and value.strip())))
                            continue
                        if ref not in view.value_ids:
                            continue
                        doc = column.definition
                        unit = values.get(names.get(doc.get("unitProperty")), doc.get("unit"))
                        add(label, ref, value, unit)
        elif isinstance(out, Measured):
            count = len(out.evidence.items)
            incomplete = bool(out.gaps)
            for item in out.evidence.items:
                label = self._id(out.source.owner, item.key)
                for field in ("total", "baseline", "difference", "balance"):
                    unit = item.baseline_unit if field == "baseline" else item.unit
                    add(label, field, getattr(item, field, None), unit)
                for _, value in item.deductions:
                    add(label, "deducted", value, item.unit)
        elif isinstance(out, Evaluated):
            count = len(out.items)
            incomplete = bool(out.gaps)
            for key, result in zip(out.source.keys, out.items, strict=True):
                label = self._id(out.source.owner, key)
                for token, ref in self.book.outputs.items():
                    if ref.function == DefinitionRef(*out.rule.function.ref) and token in view.value_ids:
                        add(label, token, result["outputs"].get(ref.key, {}).get("value"))
        else:
            assert isinstance(out, Compared)
            count = len(out.items)
            incomplete = bool(out.gaps)
            eligible = set(fact.original.keys) if fact.original else set()
            for comparison in out.items:
                if out.op == "group_total":
                    # 一组不是一行真实对象。文字分组值保留在服务端，不签发行号或新的查询起点。
                    add(None, "total", comparison.value, comparison.unit)
                    add(None, "count", str(len(comparison.left)))
                    continue
                label = self._id(comparison.owner, comparison.key) if comparison.key in eligible else None
                add(label, "matched" if out.op == "equal" else "value", comparison.value, comparison.unit)

        data["count"] = count
        source = fact.original
        truncated = len(pairs) > _LINK_LIMIT or len(cells) > _VALUE_LIMIT
        if source:
            incomplete |= source.has_unknown
        if source and source.keys:
            data["members"] = self._show_members(fact)
            truncated |= len(source.rows) > _MEMBER_LIMIT
        if origins:
            data["origins"] = [
                dict(handle=f.handle, owner=self.book.ids[f.subject], members=self._show_members(f))
                for f in origins
            ]
            truncated |= any(len(f.result.rows) > _MEMBER_LIMIT for f in origins)
        if pairs:
            data["links"] = list(pairs)[:_LINK_LIMIT]
        if cells:
            data["values"] = cells[:_VALUE_LIMIT]
        if truncated:
            data["truncated"] = True
        if incomplete:
            data.update(status="partial", gap="incomplete")
        elif not count and not cells:
            data["status"] = "empty"
        return data
