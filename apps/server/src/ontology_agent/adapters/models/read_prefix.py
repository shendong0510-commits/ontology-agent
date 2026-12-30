"""按实际派发的轮次重建只读请求。每包自含已核材料，补查只在原消息后追加增量。"""

import json
from asyncio import CancelledError
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .read_tools import ReadPacket, ReadView


def compact_json(data: object, *, sort_keys: bool = False) -> str:
    """视图签发和用户消息共用紧凑编码，保留中文并拒绝非有限数。"""
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=sort_keys)


def _checked(view: ReadView) -> dict:
    """逐轮重验签发内容。重复编号会使按编号合并时丢掉前一项。"""
    catalog = view.checked()
    entries = catalog["entries"]
    if type(catalog["partial"]) is not bool or len({e["id"] for e in entries}) != len(entries):
        raise ValueError("invalid_catalog")
    return catalog


def _changes(before: dict, after: dict) -> dict | None:
    """新项可插在同属主的旧项之间。去掉新项和新补的说明后，必须还原上一轮公开内容。"""
    known = {e["id"]: e for e in before["entries"]}
    prior, added = [], []
    for item in after["entries"]:
        old = known.get(item["id"])
        if old is None:
            added.append(item)
        elif "note" in item and "note" not in old:
            added.append(item)
            prior.append({k: v for k, v in item.items() if k != "note"})
        else:
            prior.append(item)
    # 比较 JSON，避免把 True 与 1 视作同一个已核值。对象键序无关，编号的相对顺序须保持。
    if compact_json(prior, sort_keys=True) != compact_json(before["entries"], sort_keys=True):
        raise ValueError("invalid_catalog")
    if added or before["partial"] != after["partial"]:
        return dict(entries=added, partial=after["partial"])
    return None


def _corrections(batch: list[dict], repairs: dict, sent: set) -> str:
    """只按已核错误选择固定指令。分解参数有专门提示，不重复附上同一行的通用提示。"""
    hints = []
    for row in batch:
        key = row.get("gap")
        if row.get("op") == "breakdown" and row.get("param") in {"right", "other"}:
            key = ("breakdown", row["param"])
        if key in repairs and key not in sent:
            hints.append(repairs[key])
            sent.add(key)
    return "".join(hints)


def build_input(
    packet: ReadPacket, feedback: list[dict], instruction: str, repairs: dict, *,
    verify: Callable[[dict, ReadView], None], on_repair: Callable[[], None] | None = None,
) -> list[dict]:
    """按历史累计条数分批。调用方逐行核对当时可见的引用，维护此前已签发的上游号。"""
    if type(packet.history) is not tuple:
        raise ValueError("invalid_history")
    messages = [dict(role="developer", content=instruction)]
    sent, start, previous = set(), 0, None
    for index, frame in enumerate((*packet.history, (len(feedback), packet.catalog))):
        if type(frame) is not tuple or len(frame) != 2:
            raise ValueError("invalid_history")
        end, view = frame
        if type(end) is not int or not start <= end <= len(feedback) or type(view) is not type(packet.catalog):
            raise ValueError("invalid_history")
        catalog = _checked(view)
        batch = feedback[start:end]
        # 后来补看的字段不能倒填给早先的回执，重发同一批也不能重复签发引用。
        for row in batch:
            verify(row, view)
        data = dict(feedback=batch)
        if previous is None:
            messages.append(dict(role="user", content=compact_json(packet.initial_input(catalog))))
        elif update := _changes(previous, catalog):
            data["catalogUpdate"] = update
        if batch or "catalogUpdate" in data:
            messages.append(dict(role="user", content=compact_json(data)))
        if index < len(packet.history) or not packet.final:
            if hint := _corrections(batch, repairs, sent):
                messages.append(dict(role="developer", content=hint))
                # 重建旧消息不会产生新的纠错信号，末轮的收尾指令也不算。
                if index == len(packet.history) and on_repair is not None:
                    with suppress(Exception, CancelledError):
                        on_repair()
        start, previous = end, catalog

    # 阶段提示只附在本次请求末尾，收尾时不再要求模型查询。
    if packet.final:
        messages.append(dict(role="developer", content="本轮取证已结束，仅从已有结果交付或澄清。"))
    elif packet.last_read:
        messages.append(dict(role="developer", content="这是最后一轮取证。优先同批补齐直接回答所需的计算和判断，下一轮只能交付或澄清。"))
    return messages
