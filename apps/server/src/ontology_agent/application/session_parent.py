"""仅从选中的父任务复核本轮可用的只读主体。历史原件留在原登记，引用不进入图或模型。"""

import asyncio
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from weakref import ref

from ontology_agent.adapters.models.read_tools import _VALUE_ROLES
from ontology_agent.agent.memory.lifecycle import while_current
from ontology_agent.agent.memory.short_term.session import SessionAnchor, unambiguous
from ontology_agent.domain.selection import DefinitionRef

from .derive_facts import Compared, Evaluated, Measured
from .interactive_delivery import statements
from .interactive_review import InteractiveReport
from .interactive_values import _receipt, subject
from .local_names import OutputRef
from .object_sets import ObjectSet
from .read_result import Finding, chain, relied_on
from .run_creation import RunCreation, RunPrincipal, RunRequest
from .set_filters import SetFilter

type Anchor = SessionAnchor[SetFilter, OutputRef]


@dataclass(frozen=True, slots=True, repr=False)
class SessionParent:
    """只在本次领取期间有效。开启新目录后须核对签名、时区和发布，每次派发还须调用 current。"""

    directory: str
    zone: str
    release: int
    anchors: tuple[Anchor, ...]
    current: Callable[[], bool]


def _fields(report, node, lines) -> tuple[DefinitionRef, ...]:
    """只取实际交付主体上选用的列。判断旁的补查也须逐键在同一原页的证据中出现。"""
    shown = {(item.source, item.hop.receipt) for line in lines for item in line.evidence if item.source and item.hop}
    keys, selected = set(node.keys), {}
    for fact in report.facts:
        if not isinstance(fact.result, ObjectSet) or not fact.columns:
            continue
        for layer in chain(fact.result):
            if layer.owner != node.owner or not keys.issubset(layer.keys):
                continue
            if all((subject(node, k), _receipt(layer)) in shown for k in node.keys):
                columns = {DefinitionRef(*c.ref) for c in layer.columns}
                selected.update(dict.fromkeys(c for c in fact.columns if c in columns))
    return tuple(selected)


def _repeatable(path, facts, dependencies) -> bool:
    """显式根键没有最初的选择条件。反查上游、结果筛选和跨来源比较也不能截取路径重放。"""
    if path[0].groups[0].keys is not None or len({n.owner.name for n in path}) != len(path):
        return False
    for fact in dependencies:
        if fact.origin or fact.selected or fact.selection or fact.breakdown or isinstance(fact.result, Compared):
            return False
        if isinstance(fact.result, (Measured, Evaluated)) and fact.original is not facts[fact.requires[0]].result:
            # 计算归属在上游，入选还依赖到达下游的记录。只重放到计算主体会扩大范围。
            return False
    return all(n.subset_keys is None and all(p.subset_keys is None for p in n.post_filters) for n in path)


def _anchor(report: InteractiveReport, facts: dict[str, Finding], fact: Finding, lines) -> Anchor | None:
    """以交付主事实逐笔核对出处。共享、聚合、选行或未决结果不能把其底层明细签成原批次。"""
    node = fact.original
    if not node or not node.keys or fact.breakdown or len(lines) != len(node.keys):
        return None
    pending = {subject(node, k) for k in node.keys}
    for line in lines:
        if line.gap or len(line.subjects) != 1 or line.subjects[0] not in pending:
            return None
        target, = line.subjects
        if not any(r.source == target and r.hop and r.hop.receipt == _receipt(node) for r in line.evidence):
            return None
        pending.remove(target)

    dependencies = relied_on(facts, (fact.handle,))
    for source in dependencies:
        if source.subset or source.selection and source.selection.unknown:
            return None
        if isinstance(source.result, ObjectSet) and (
            source.result.has_unknown or any(n.gaps for n in chain(source.result))
        ):
            return None
    path = chain(node)
    definition = None
    if isinstance(fact.result, Measured):
        definition = DefinitionRef(*fact.result.definition.ref)
    elif isinstance(fact.result, Evaluated):
        definition = DefinitionRef(*fact.result.rule.function.ref)
    fields = _fields(report, node, lines)
    focus = tuple(t for t in report.focus if t in fields or t in _VALUE_ROLES
                  or isinstance(t, OutputRef) and t.function == definition)
    return SessionAnchor(
        DefinitionRef(*node.owner.detail.ref), node.keys, DefinitionRef(*path[0].owner.detail.ref),
        tuple(DefinitionRef(*n.via.link.ref) for n in path[1:]), fields,
        tuple(term for n in path for term in n.where), definition, focus, _repeatable(path, facts, dependencies),
    )


def _anchors(report: InteractiveReport) -> tuple[Anchor, ...]:
    """按结构化断言分组，未作交付选择时的探索保底结果不产生指代。"""
    if report.partial:
        return ()
    facts = {f.handle: f for f in report.facts}
    primary = defaultdict(list)
    for _, line in statements(report):
        if line.group in facts and line.kind == "fact" and not line.supporting and not line.matched:
            primary[line.group].append(line)
    return unambiguous(
        anchor for handle, lines in primary.items()
        if (anchor := _anchor(report, facts, facts[handle], lines)) is not None
    )


def _capture(service, principal, session_id, run_id, context, current):
    """在工作线程重读指定父任务，未交付或已被替换的登记不允许回退为普通查询。"""
    if principal.can_read is not True or current() is not True:
        raise PermissionError
    run = service.store.find(principal, run_id)
    if run is None or not run.delivered_to(principal, session_id, run_id, context):
        raise PermissionError
    # 只保留弱引用以核对同一条登记，不把原问、原页和结果副本带到新任务。
    registered = ref(run)

    def bound():
        parent = registered()
        return (parent is not None and current() is True and service.store.find(principal, run_id) is parent
                and parent.delivered_to(principal, session_id, run_id, context))

    request = RunRequest(principal, service, while_current(bound))
    position = request._reference(run)
    if position is None:
        raise PermissionError
    report = run.measure
    if not isinstance(report, InteractiveReport):
        return None
    if dict(report.context) != context or not report.review_sources(
        run.access, position, service, principal, lambda: request._visible(run),
    ):
        raise PermissionError
    versions = {(p.release, p.data_snapshot) for fact in report.facts for group in fact.groups for p in group.result.pages}
    if len(versions) != 1:
        raise PermissionError
    (release, _), = versions
    anchors = _anchors(report)

    def permitted():
        parent = registered()
        return (parent is not None and request._visible(parent)
                and parent.measure.authorized(service, principal) and request.current())

    if not permitted():
        raise PermissionError
    return SessionParent(report.directory, report.zone, release, anchors, while_current(permitted)) if anchors else None


async def capture_parent(
    service: RunCreation, principal: RunPrincipal, session_id: str, parent_run_id: str | None,
    context: dict[str, str], *, current: Callable[[], bool],
) -> SessionParent | None:
    """在新委托前传入原始领取资格。仅无适用主体返回 None，核验失败必须停止本次续问。"""
    if parent_run_id is None:
        return None
    try:
        parent = await asyncio.to_thread(
            _capture, service, principal, session_id, parent_run_id, dict(context), current,
        )
        if current() is True and (parent is None or parent.current()):
            return parent
    except Exception:
        pass
    raise PermissionError("parent_unavailable")
