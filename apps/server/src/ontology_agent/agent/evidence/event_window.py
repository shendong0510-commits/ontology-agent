"""在一条有出处的关联记录上核对窗口端点与实际时刻。证据不足时不给事件状态。"""

from typing import get_args

from ontology_agent.domain.event_window import (
    EventClaim, EventGap, EventObservation, EventStatus, EventTarget, event_instant,
)
from ontology_agent.domain.reading import ReadOption, View


def _present(value: str | None) -> bool:
    return isinstance(value, str) and bool(value.strip())


def assess_event(
    view: View, target: EventTarget, option: ReadOption | None, *, pending_revision: str | None,
) -> tuple[EventClaim | None, EventStatus]:
    """option 来自当前目录的唯一合格读法。重入时重新核对原请求，不能把旧回执认作新派发。"""
    source = view.observation
    if (
        target.scope != view.scope or target.task_id != view.task_id
        or (source is not None and source.scope != view.scope)
    ):
        return None, "stale"
    if view.previous:
        return None, "invalid"
    if source is None:
        attempted = view.attempted or view.event_request is not None or pending_revision is not None
        return None, "invalid" if attempted else "missing"
    if not isinstance(source, EventObservation) or option is None or view.event_request is None:
        return None, "invalid"
    # 重建图后没有上个节点的版本，仍须把回包核回运行端单独保存的原始派发。
    request = view.event_request
    if (
        source.request != request or not target.matches(source.request.target) or not target.matches(request.target)
        or request.option_ref != option.ref or not _present(request.revision) or request.revision == view.revision
        or request.operation != option.operation or request.signature != option.signature
        or request.grain != option.grain or view.attempted != {option.ref}
        or (pending_revision is not None and request.revision != pending_revision)
    ):
        return None, "invalid"
    if source.coverage != "complete":
        # 只发送约定的内部分类。未取得首份回执的失败仍可保留真实停点。
        return None, source.coverage if source.coverage in get_args(EventGap) else "invalid"
    if (
        not _present(source.receipt) or source.receipt == target.sources[1] or not _present(source.data_version)
        or not source.request_ids or not all(_present(ref) for ref in source.request_ids)
        or len(set(source.request_ids)) != len(source.request_ids) or target.sources[2] in source.request_ids
    ):
        return None, "invalid"
    if len(source.rows) != 1:
        return None, "multiple_records" if source.rows else "no_record"
    row = source.rows[0]
    link, rule = target.link, target.rule
    if (
        type(row.page) is not int or not 1 <= row.page <= len(source.request_ids)
        or row.request_id != source.request_ids[row.page - 1] or row.receipt != source.receipt
        or row.object_type != link.target_type or type(row.origin) is not type(target.key) or row.origin != target.key
        or (type(row.key) is not int and not _present(row.key))
    ):
        return None, "invalid"
    fields = dict(row.properties)
    if len(row.properties) != 3 or fields.keys() != {link.start, link.end, link.actual}:
        return None, "missing_column"

    start, end = event_instant(fields[link.start]), event_instant(fields[link.end])
    observed = event_instant(target.as_of)
    if start is None or end is None or observed is None:
        return None, "invalid_time"
    if start > end or (start == end and not (rule.include_start and rule.include_end)):
        return None, "invalid_window"

    # 明确为空才能报告未见。事后读到的未来值也不足以还原观察时刻的空值。
    unseen = fields[link.actual] is None
    if unseen and not rule.null_means_unseen:
        return None, "unknown_null"
    instant = observed if unseen else event_instant(fields[link.actual])
    if instant is None:
        return None, "invalid_time"
    if instant > observed:
        return None, "unconfirmed_as_of"
    past_end = instant > end or (instant == end and not rule.include_end)
    if unseen:
        # 尚未过截止也可能是尚未开始，不能据此断言已经在窗内。
        status = "unseen_past_end" if past_end else "unseen_not_past_end"
    elif instant < start or (instant == start and not rule.include_start):
        status = "early"
    else:
        status = "late" if past_end else "in_window"
    return EventClaim(status, source), "verified"
