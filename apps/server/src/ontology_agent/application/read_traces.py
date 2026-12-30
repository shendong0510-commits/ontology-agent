"""仅从受信工作台读取交互执行。授权复核前只做内存投影，原件与业务查看入口保持独立。"""

import json
from collections.abc import Callable
from typing import TYPE_CHECKING

from .property_workspace import PropertyWorkspace

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer


def _pick(row: dict, fields: str) -> dict:
    return {key: row[key] for key in fields.split()}


def _executions(summary: dict) -> list[dict]:
    """原件已逐项核过类型、枚举、区间和长度。只取列明的字段，新增内部记录不会自动披露。"""
    result = []
    for record in summary["attempts"]:
        models = []
        for callback in record["models"]:
            wire = callback["transport"]
            models.append({
                **_pick(callback, "turn retry_index round_number after_sdk start_ns end_ns outcome"),
                "transport": None if wire is None else _pick(
                    wire, "sent outcome start_ns end_ns repair "
                          "input_tokens output_tokens cached_tokens reasoning_tokens",
                ),
            })
        result.append({
            "kind": "execution",
            **_pick(record, "sequence claim_attempt result started_ns elapsed_ns"),
            "metrics": _pick(record["metrics"], (
                "turns callbacks sends retries tools reused gaps repair_turns execution_ns callback_ns model_ns "
                "sdk_ns backoff_ns usage_packets input_tokens output_tokens reasoning_tokens cache_packets "
                "cached_tokens cache_input_tokens cache_ratio"
            )),
            "models": models,
            "tools": [_pick(t, "number turn name gap reused start_ns end_ns outcome") for t in record["tools"]],
            "calls": [
                _pick(c, "number operation tool_number responded start_ns end_ns outcome") for c in record["calls"]
            ],
            "backoffs": [_pick(b, "turn retry_index start_ns end_ns outcome") for b in record["backoffs"]],
        })
    return result


def _jsonl(summary: dict) -> bytes:
    """同修订的首问和续查各占一行，执行后有重核时仅在末尾汇总一次。"""
    rows = _executions(summary)
    if reviews := summary.get("reviews"):
        totals = {
            key: _pick(reviews[key], "count elapsed_ns") for key in ("snapshot", "evidence") if key in reviews
        }
        rows.append({"kind": "reviews", **totals})
    return b"".join((json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode() for row in rows)


def _authorized(
    workspace: PropertyWorkspace, subject: str, run_id: str, revision: str, project: Callable[[dict], object],
) -> object | None:
    """只接受交互宿主。旧提议协议缺少传输与执行区间，即使有排查权也无法还原。"""
    try:
        if type(workspace) is not PropertyWorkspace or workspace._interactive is None:
            return None
        return workspace._store.diagnostics(subject, run_id, revision, project=project)
    except Exception:
        # 封存索引本身损坏时也不得暴露异常原文。
        return None


def read_jsonl(workspace: PropertyWorkspace, subject: str, run_id: str, input_revision: str) -> bytes | None:
    """核准同一输入修订后一次性交付 JSONL 字节。拒绝或原件缺损时返回 None，不写文件。"""
    data = _authorized(workspace, subject, run_id, input_revision, _jsonl)
    return data if type(data) is bytes else None


def trace_reads(
    workspace: PropertyWorkspace, subject: str, run_id: str, input_revision: str, *, tracer: Tracer,
) -> bool:
    """授权复核通过后才调用独立 Tracer。输出中断可能已交付部分 span，返回 False 且不重试，取消继续传播。"""
    if tracer is None:
        return False
    records = _authorized(workspace, subject, run_id, input_revision, _executions)
    if type(records) is not list or not records:
        return False
    try:
        from ontology_agent.adapters.telemetry.reads import _emit

        _emit(tracer, records)
        return True
    except Exception:
        return False
