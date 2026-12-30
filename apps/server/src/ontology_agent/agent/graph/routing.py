"""用一张只读图按证据和预算选择下一项读取。图进度只带修订、局部引用与停止状态。"""

from asyncio import CancelledError, current_task
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from ontology_agent.domain.event_window import EventObservation, EventTarget
from ontology_agent.domain.property_reads import PropertyInput, PropertyOption, PropertyRequest, PropertyView
from ontology_agent.domain.quantities import QuantityObservation, QuantityTarget
from ontology_agent.domain.reading import ModelInput, ReadOption, ReadRequest, ReadTarget, Target, View
from ontology_agent.domain.selection import SelectionRecord
from ontology_agent.ports.reading import AsyncReadRun, AsyncSelector, PropertyRun, ReadRun, SelectionRun, Selector

from .. import context, delivery, evidence, grounding, memory, planning, tools
from .state import Progress

type _View = View | PropertyView
type _Options = tuple[ReadOption, ...] | tuple[PropertyOption, ...]
type _ChoiceTarget = Target | QuantityTarget | PropertyView


@dataclass(frozen=True, repr=False)
class ReadCycle:
    """显式装配的交互式取证节点。各节点共用本次领取的工作集，传给图的只有执行进度。"""

    reason: Callable[[Progress], Awaitable[Progress]]
    execute: Callable[[Progress], Awaitable[Progress]]
    verify: Callable[[Progress], Awaitable[Progress]]


def _bind(view: View) -> tuple[ReadTarget | None, str]:
    """每次定位均重新检查指代。目标、条件和来源只在当前节点使用。"""
    inherited = memory.reusable_ref(view.follow_up, view.scope)
    return grounding.bind_target(view, inherited)


def _assess(view: View, target: ReadTarget, state: Progress):
    """按目标语义核验。关联重入仍须核对原读法，不能把缺资格的明细降为整件计数。"""
    pending = state.get("status") == "continue"
    if isinstance(target, QuantityTarget):
        replay = view.observation is not None or view.previous or view.quantity_requests
        options, _ = tools.eligible(view, target) if replay else ((), None)
        return evidence.assess_quantity(
            view, target, options, pending_revision=state["revision"] if pending else None,
        )
    if view.quantity_requests or any(isinstance(item, QuantityObservation) for item in (*view.previous, view.observation)):
        return None, "stale"
    if isinstance(target, EventTarget):
        options, _ = tools.eligible(view, target) if view.observation is not None else ((), None)
        return evidence.assess_event(
            view, target, options[0] if options else None,
            pending_revision=state["revision"] if pending else None,
        )
    if isinstance(view.observation, EventObservation) or view.event_request is not None:
        return None, "invalid"
    return evidence.assess_count(
        view.scope, target, view.observation, previous=view.previous,
        attempted=bool(view.attempted) or pending, required_grain=view.required_grain,
    )


def _matches_attempts(view: View, state: Progress) -> bool:
    """已派发的读法与观察须一一对应。仅推进版本或沿用上次结果都不能证明本次取数成功。"""
    latest = view.observation
    if latest is None:
        return False
    if state.get("status") == "continue":
        if not state.get("choice") or latest.option_ref != state["choice"]:
            return False
        if view.attempted != state.get("expected_attempts"):
            return False
    if not view.attempted:
        return not view.previous and latest.option_ref is None and latest.coverage == "complete"
    refs = {item.option_ref for item in (*view.previous, latest)}
    return (
        len(view.previous) + 1 == len(view.attempted) and refs == view.attempted
        and all(isinstance(ref, str) and ref and ref == ref.strip() for ref in refs)
    )


def _review(view: View, target: ReadTarget, state: Progress):
    """决定是否还需取证时，也核对尝试和观察的对应关系。"""
    claim, result = _assess(view, target, state)
    if result in {"verified", "partial"} and not _matches_attempts(view, state):
        return None, "invalid"
    return claim, result


@dataclass(frozen=True, repr=False)
class _Selection:
    """别名映射和选择依据只活在一次节点调用内，不进图进度或诊断流。"""

    view: _View
    target: _ChoiceTarget
    options: _Options
    aliases: tools.ReadChoices
    request: ModelInput | PropertyInput
    record: SelectionRecord

    def current(self, view: _View) -> _ChoiceTarget | None:
        """同版也要重绑，并用原别名重建获准输入。仅调换候选展示顺序不影响稳定引用。"""
        if isinstance(view, PropertyView) or isinstance(self.view, PropertyView):
            # 逐键视图由运行端从原件与取证账重建，全部字段均为不可变纯值。
            return view if delivery.same_record(self.view, view) else None
        if not delivery.same_record(self.view, replace(view, options=self.view.options)):
            return None
        target, _ = _bind(view)
        if target is None or isinstance(target, EventTarget) or not delivery.same_record(self.target, target):
            return None
        options, _ = tools.available(view, target)
        if not delivery.same_record(
            {item.ref: item for item in self.options}, {item.ref: item for item in options},
        ):
            return None
        # 材料中的映射可能原地更新。比较实际投影和出处，不能只比较视图对象。
        refs = tuple(item.ref for item in self.options)
        request, basis = context.selection(view, target, refs, self.aliases.choices)
        if request is not None and self.record.result == "trimmed":
            request = replace(request, examples=())
        return target if delivery.same_record((self.request, self.record.checked), (request, basis.checked)) else None

    def restore(self, proposal: object) -> Progress:
        """只还原这次提议，不从无效输出取参数或改选首项。"""
        choice = self.aliases.restore(proposal)
        if choice is None:
            get_stream_writer()({"stage": "tools", "result": "invalid_choice"})
            return {"status": "limited"}
        return {"status": "read", "revision": self.view.revision, "choice": choice}


def _selection(
    run: SelectionRun, view: _View, target: _ChoiceTarget, options: _Options,
) -> _Selection | Progress:
    """同步和异步共用最终输入计量。只可整组删例，材料不足和登记失败都不能外发。"""
    aliases = tools.ReadChoices(options)
    request, record = context.selection(view, target, tuple(item.ref for item in options), aliases.choices)
    if request is not None:
        record = context.check_budget(record, run.measure_input(view.revision, request))
        if record.result == "over_budget" and isinstance(request, ModelInput) and request.examples:
            request = replace(request, examples=())
            record = context.check_budget(record, run.measure_input(view.revision, request))
    result = record.result if run.record_context(record) else "stale"
    get_stream_writer()({"stage": "context", "result": result})
    if request is None or result not in {"ready", "trimmed"}:
        return {"status": "stale" if result == "stale" else "limited"}
    return _Selection(view, target, options, aliases, request, record)


def build_read_graph(
    run: ReadRun | AsyncReadRun | PropertyRun | ReadCycle, selector: Selector | AsyncSelector | None = None,
    *, asynchronous: bool = False,
):
    """同步和异步沿用同一张图。异步选择与派发由调用方的事件循环驱动。"""

    def decide(state: Progress) -> Progress:
        view = run.current()
        if state.get("status") == "continue" and (not state.get("revision") or state["revision"] == view.revision):
            return {"status": "stale"}
        if isinstance(view, PropertyView):
            # 一次提议可有多个独立目标。每次只消费一项，回流后以已核准的缺口重新判断。
            if not asynchronous or view.stop == "stale" or (
                state.get("status") == "continue" and view.attempted != state.get("expected_attempts")
            ):
                return {"status": "stale"}
            target, reason = view, "bound"
            claim = None
            result = "verified" if not view.gaps else "partial" if view.verified else "missing"
            options, stop = view.options, view.stop
        else:
            target, reason = _bind(view)
        # 内部流只传固定阶段与分类。原话、候选和回执留在服务端，关闭流不改变判断。
        get_stream_writer()({"stage": "decide", "result": reason})
        if target is None:
            # 计数的旧定位失败仍按证据不足处理，关联任务的旧授权则须先重建整个访问。
            if reason == "stale" and any(isinstance(item, (EventTarget, QuantityTarget)) for item in view.candidates):
                return {"status": "stale"}
            return {"status": "clarify" if reason in {"ambiguous", "invalid_ref"} else "limited"}

        if isinstance(view, View):
            claim, result = _review(view, target, state)
            options, stop = (), None
            if result in {"missing", "partial"} and view.reads_left > 0:
                options, stop = tools.available(view, target)
        get_stream_writer()({"stage": "evidence", "result": result})
        if stop:
            get_stream_writer()({"stage": "tools", "result": stop})
        step = planning.next_step(evidence=result, remaining=view.reads_left, choices=len(options))
        if step == "deliver" and isinstance(view, PropertyView):
            return {"status": "answered"}
        if step == "deliver" and claim is not None:
            saved = run.record_claim(view.revision, claim)
            return {"status": "answered" if saved else "stale"}
        if step == "stop":
            return {"status": "stale" if result == "stale" else "limited"}

        if step == "select":
            if not isinstance(run, SelectionRun) or isinstance(target, EventTarget):
                return {"status": "limited"}
            if asynchronous:
                # 异步等待和派发留在同一节点，不能把映射存到图上或借用上一轮选择。
                if not isinstance(selector, AsyncSelector):
                    return {"status": "limited"}
                return {"status": "read", "revision": view.revision, "choice": None}
            if not isinstance(selector, Selector):
                return {"status": "limited"}
            pending = _selection(run, view, target, options)
            if isinstance(pending, _Selection):
                return pending.restore(selector.choose(view.revision, pending.request))
            return pending
        return {"status": "read", "revision": view.revision, "choice": options[0].ref}

    def prepare(state: Progress) -> tuple[_View, ReadRequest | PropertyRequest | None]:
        # 用户可能刚补答、撤权或切换清单。此处不能直接执行模型给出的字符串。
        view = run.current()
        if view.revision != state["revision"] or view.reads_left <= 0:
            return view, None
        if isinstance(view, PropertyView):
            return view, view.resolve(state["choice"])
        target, _ = _bind(view)
        request = tools.resolve(view, target, state["choice"]) if target is not None else None
        return view, request

    def dispatched(view: _View, request: ReadRequest | PropertyRequest | None, sent: bool) -> Progress:
        get_stream_writer()({"stage": "dispatch", "result": "bound" if sent else "stale"})
        if not sent or request is None:
            return {"status": "stale", "choice": None}
        # 接续时核对最新读法及本组应有的尝试，业务行和回执只从运行服务读取。
        return {
            "status": "continue", "choice": request.option_ref,
            "expected_attempts": view.attempted | {request.option_ref},
        }

    def read(state: Progress) -> Progress:
        view, request = prepare(state)
        return dispatched(view, request, request is not None and run.dispatch(request))

    async def aread(state: Progress) -> Progress:
        if state["choice"] is not None:
            view, request = prepare(state)
        else:
            view = run.current()
            if (
                not isinstance(selector, AsyncSelector) or not isinstance(run, SelectionRun)
                or view.revision != state["revision"] or view.reads_left <= 0
            ):
                return dispatched(view, None, False)
            if isinstance(view, PropertyView):
                target, options = view, view.options
            else:
                target, _ = _bind(view)
                if (
                    target is None or isinstance(target, EventTarget)
                    or _review(view, target, state)[1] not in {"missing", "partial"}
                ):
                    return dispatched(view, None, False)
                options, _ = tools.available(view, target)
            if len(options) < 2:
                return dispatched(view, None, False)
            pending = _selection(run, view, target, options)
            if not isinstance(pending, _Selection):
                return pending
            if pending.current(run.current()) is None:
                return dispatched(view, None, False)
            proposal = await selector.achoose(view.revision, pending.request)
            # 选择器若在清理时吞掉取消异常，迟到的别名仍然没有派发资格。
            task = current_task()
            if task is not None and task.cancelling():
                raise CancelledError
            # 等待期间可能已撤权或换了绑定。重核至派发不再让出事件循环，运行端仍需终核记账。
            view = run.current()
            target = pending.current(view)
            if target is None:
                return dispatched(view, None, False)
            decision = pending.restore(proposal)
            if decision["status"] != "read":
                return decision
            request = (
                view.resolve(decision["choice"]) if isinstance(view, PropertyView)
                else tools.resolve(view, target, decision["choice"])
            )
        return dispatched(view, request, request is not None and await run.adispatch(request))

    graph = StateGraph(Progress)
    if isinstance(run, ReadCycle):
        if not asynchronous or selector is not None:
            raise ValueError("交互式取证只能由本次异步访问选择操作")
        graph.add_node("reason", run.reason)
        graph.add_node("read", run.execute)
        graph.add_node("verify", run.verify)
        graph.add_edge(START, "reason")
        # 提议中断时仍要回到核验节点，让独立成立的结果有机会交付。
        graph.add_conditional_edges("reason", lambda s: "read" if s["status"] == "read" else "verify")
        graph.add_edge("read", "verify")
        graph.add_conditional_edges("verify", lambda s: "reason" if s["status"] == "continue" else END)
    else:
        graph.add_node("decide", decide)
        graph.add_node("read", aread if asynchronous else read)
        graph.add_edge(START, "decide")
        graph.add_conditional_edges("decide", lambda s: "read" if s["status"] == "read" else END)
        graph.add_conditional_edges("read", lambda s: "decide" if s["status"] == "continue" else END)
    return graph.compile()
