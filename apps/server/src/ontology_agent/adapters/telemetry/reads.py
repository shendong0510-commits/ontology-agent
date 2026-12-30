"""把已核准的交互轨迹写入显式传入的 Tracer。不激活 span，也不访问全局提供方。"""

from collections import defaultdict
from contextlib import suppress
from typing import NamedTuple

from opentelemetry.context import Context
from opentelemetry.trace import SpanKind, StatusCode, Tracer, set_span_in_context


class _Interval(NamedTuple):
    """起止均为本次执行内的纳秒偏移。父子关系来自采集时的归属，不能用时序猜测。"""

    name: str
    start: int
    end: int
    attributes: dict
    children: tuple["_Interval", ...] = ()


def _attrs(row: dict, *keys: str) -> dict:
    """缺报的属性省略，保留实测的零与否。"""
    return {"ontology." + k: row[k] for k in keys if row[k] is not None}


def _plan(record: dict) -> _Interval:
    """按发起时间稳定排列同级调用。回调本地失败与传输失败分列，未派发的回调不造 chat。"""
    sdk = defaultdict(list)
    for call in record["calls"]:
        attrs = _attrs(call, "number", "operation", "outcome", "responded", "tool_number")
        if call["operation"] == "list_tools":
            attrs["mcp.method.name"] = "tools/list"
        else:
            attrs["mcp.method.name"] = "tools/call"
            attrs["gen_ai.tool.name"] = call["operation"]
        if call["outcome"] not in ("verified", "cancelled"):
            attrs["error.type"] = call["outcome"]
        sdk[call["tool_number"]].append(_Interval("sdk", call["start_ns"], call["end_ns"], attrs))

    children = sdk[None]
    for model in record["models"]:
        wire = model["transport"]
        if wire is None or not wire["sent"]:
            continue
        attrs = {
            "gen_ai.operation.name": "chat", "gen_ai.provider.name": "openai",
            "ontology.callback_outcome": model["outcome"], "ontology.outcome": wire["outcome"],
            "ontology.repair": wire["repair"],
            **_attrs(model, "turn", "retry_index", "round_number", "after_sdk"),
        }
        for field, usage in (
            ("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
            ("cached_tokens", "cache_read.input_tokens"), ("reasoning_tokens", "reasoning.output_tokens"),
        ):
            if wire[field] is not None:
                attrs["gen_ai.usage." + usage] = wire[field]
        if wire["outcome"] not in ("completed", "cancelled"):
            attrs["error.type"] = wire["outcome"]
        children.append(_Interval("chat", wire["start_ns"], wire["end_ns"], attrs))

    for wait in record["backoffs"]:
        attrs = _attrs(wait, "turn", "retry_index", "outcome")
        if wait["outcome"] == "failed":
            attrs["error.type"] = "failed"
        children.append(_Interval("backoff", wait["start_ns"], wait["end_ns"], attrs))
    for tool in record["tools"]:
        attrs = {
            "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": tool["name"],
            **_attrs(tool, "number", "turn", "outcome", "reused", "gap"),
        }
        if tool["outcome"] == "failed":
            attrs["error.type"] = "failed"
        children.append(_Interval(
            "execute_tool", tool["start_ns"], tool["end_ns"], attrs, tuple(sdk[tool["number"]]),
        ))

    attrs = {
        "gen_ai.operation.name": "invoke_agent",
        **_attrs(record, "sequence", "claim_attempt", "result"),
        **{"ontology." + k: v for k, v in record["metrics"].items() if v is not None},
    }
    if record["result"] in ("failed", "expired", "rejected", "budget_exhausted"):
        attrs["error.type"] = record["result"]
    children.sort(key=lambda child: child.start)
    return _Interval("invoke_agent", 0, record["elapsed_ns"], attrs, tuple(children))


def _write(tracer: Tracer, item: _Interval, origin: int, parent: Context) -> None:
    """只传显式父上下文和封存时钟。子项失败也要结束已开各层，清理异常不能吞掉调用者取消。"""
    span = tracer.start_span(
        item.name, context=parent, start_time=origin + item.start, attributes=item.attributes,
        kind=SpanKind.CLIENT if item.name in ("chat", "sdk") else SpanKind.INTERNAL,
        record_exception=False, set_status_on_exception=False,
    )
    try:
        if not span.is_recording():
            raise RuntimeError("追踪器未采集")
        if "error.type" in item.attributes:
            span.set_status(StatusCode.ERROR)
        if item.children:
            context = set_span_in_context(span, context=parent)
            for child in item.children:
                _write(tracer, child, origin, context)
    except BaseException:
        with suppress(Exception):
            span.end(end_time=origin + item.end)
        raise
    span.end(end_time=origin + item.end)


def _emit(tracer: Tracer, records: list[dict]) -> None:
    """先形成整组区间，再逐次独立起根。由受信排查入口在锁外调用，异常交还调用者处理。"""
    plans = [(record["started_ns"], _plan(record)) for record in records]
    for origin, root in plans:
        _write(tracer, root, origin, Context())
