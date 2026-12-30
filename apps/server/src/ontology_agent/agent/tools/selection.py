"""在当前受权目录中筛选能独立证明目标的明细读法。"""

from datetime import datetime
from typing import Literal

from ontology_agent.domain.event_window import EventLink, EventTarget, WindowRule, event_instant
from ontology_agent.domain.quantities import AtOrBefore, Equals, QuantityOutput, QuantityRule, QuantityTarget
from ontology_agent.domain.reading import ReadOption, ReadTarget, View


type ReadStop = Literal["invalid_refs", "no_eligible", "exhausted"]


def _present(*values: str | None) -> bool:
    """两个空白字段即使相等，也无法证明请求有合法绑定。"""
    return all(isinstance(value, str) and value.strip() for value in values)


def valid_event_window(link: EventLink, rule: WindowRule, as_of: str) -> bool:
    """首读前和图内共用的静态条件。命中的键值、实际清单和候选出处留给读后核对。"""
    if not isinstance(rule, WindowRule) or not isinstance(link, EventLink):
        return False
    columns = link.start, link.end, link.actual
    return (
        _present(rule.source, rule.version, link.grain, link.name, link.api_name, link.target_type, *columns)
        and event_instant(as_of) is not None
        and link.direction in ("forward", "reverse") and len(set(columns)) == 3
        and all(type(flag) is bool for flag in (rule.include_start, rule.include_end, rule.null_means_unseen))
    )


def _event_bound(view: View, target: EventTarget) -> bool:
    """起点、取列和版本化规则均由运行端批准。缺语义时不能先读再猜。"""
    return (
        valid_event_window(target.link, target.rule, target.as_of)
        and target.scope == view.scope and target.task_id == view.task_id and target.link.grain == view.required_grain
        and len(target.sources) == 3 and type(target.lookup_page) is int and target.lookup_page > 0
        and _present(target.task_id, target.object_type, *target.sources, target.lookup_version)
        and (type(target.key) is int or _present(target.key))
        and (target.condition is None or _present(target.condition.source))
    )


def _quantity_bound(view: View, target: QuantityTarget) -> bool:
    """先核准一条终点业务行的含义，拒绝跨对象的属性路径和未声明的资格。"""
    rule = target.rule
    if not isinstance(rule, QuantityRule) or not rule.conditions:
        return False
    for term in rule.conditions:
        if isinstance(term, Equals):
            if type(term.value) not in (str, bool):
                return False
        elif not isinstance(term, AtOrBefore) or type(term.null_means_unseen) is not bool:
            return False
    fields = (rule.key, rule.amount, rule.unit, *(term.field for term in rule.conditions))
    clock = target.condition
    return (
        target.scope == view.scope and target.task_id == view.task_id and rule.grain == view.required_grain
        and len(target.sources) == 3 and type(target.lookup_page) is int and target.lookup_page > 0
        and _present(target.task_id, target.object_type, *target.sources, target.lookup_version,
                     rule.source, rule.version, rule.object_type, *fields)
        and all("." not in name and name == name.strip() for name in fields) and len(set(fields)) == len(fields)
        and rule.key_type in ("string", "integer") and (type(target.key) is int or _present(target.key))
        and type(target.empty_means_zero) is bool and event_instant(target.as_of) is not None
        and (clock is None or (type(clock.start) is int and clock.start >= 0 and _present(clock.text, clock.source)))
    )


def _covers(rule: QuantityRule, output: QuantityOutput | None) -> bool:
    """独立核对主键、未预筛的行与所有必要列。缺一列的读法不能留给模型选择。"""
    if not isinstance(output, QuantityOutput) or output.unfiltered is not True:
        return False
    columns = dict(output.columns)
    return (
        (output.object_type, output.key, output.key_type) == (rule.object_type, rule.key, rule.key_type)
        and len(columns) == len(output.columns)
        and all(columns.get(name) == kind for name, kind in rule.columns)
    )


def eligible(view: View, target: ReadTarget) -> tuple[tuple[ReadOption, ...], ReadStop | None]:
    """核对本轮目录、读法和任务。重入核对已有结果时也须满足相同资格。"""
    # 运行方按稳定引用找请求。即使重号项属于别的目标或写操作，也不能先过滤掉。
    refs = set()
    for item in view.options:
        if not _present(item.ref) or item.ref != item.ref.strip() or item.ref in refs:
            return (), "invalid_refs"
        refs.add(item.ref)
    if not _present(
        view.revision, view.scope.access, view.scope.release, view.scope.snapshot, view.required_grain,
        target.ref, target.as_of,
    ) or (target.object_type is not None and not _present(target.object_type)):
        return (), "no_eligible"
    event = isinstance(target, EventTarget)
    quantity = isinstance(target, QuantityTarget)
    if event:
        if not _event_bound(view, target):
            return (), "no_eligible"
    elif not _present(target.metric, target.unit):
        return (), "no_eligible"
    elif quantity and not _quantity_bound(view, target):
        return (), "no_eligible"

    # 旧视图可直接给出已绑定目标，不能把缺时区或归属不明的条件交给选择器或直读。
    condition = target.condition
    if condition is not None and (
        not _present(condition.owner, condition.attribute) or condition.owner != target.object_type
        or condition.operator != "eq" or not isinstance(condition.value, datetime)
        or condition.value.utcoffset() is None
    ):
        return (), "no_eligible"

    signatures: dict[str, set[str]] = {}
    for operation, signature in view.catalog:
        signatures.setdefault(operation, set()).add(signature)

    # 目录中同一操作有多个签名时不能任选一个。事件只支持已绑定的一步关联明细。
    options = tuple(
        item for item in view.options
        if item.operation in ({"query_objects"} if event else {"query_objects", "call_function"})
        and _present(item.signature) and signatures.get(item.operation) == {item.signature}
        and item.scope == view.scope and _present(item.description)
        and (target.matches(item.target) if event or quantity else item.target == target)
        and (not quantity or _covers(target.rule, item.quantity))
        and item.inputs_verified is True and item.output == "rows"
        and item.grain == view.required_grain and item.can_cover is True
    )
    if not options or (event and len(options) != 1):
        return (), "no_eligible"
    return options, None


def available(view: View, target: ReadTarget) -> tuple[tuple[ReadOption, ...], ReadStop | None]:
    """只有未尝试的合格读法可以派发。"""
    options, stop = eligible(view, target)
    if stop:
        return (), stop
    remaining = tuple(item for item in options if item.ref not in view.attempted)
    return remaining, None if remaining else "exhausted"
