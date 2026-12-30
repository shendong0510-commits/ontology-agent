"""在可信应用存储与只读交付之间传递事件底稿。原件保留在服务端，当前读权每次重新核实。"""

from collections.abc import Callable
from typing import Literal, TypedDict

from pydantic import TypeAdapter

from ontology_agent.adapters.platform import CatalogRef, LookupPage, ObjectResult, QueryPage
from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import EventClaim, EventPlantScope, EventReviewCutoff
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.link_basis import LinkBasis
from ontology_agent.domain.reading import ReadRequest, Scope
from ontology_agent.domain.temporal import TimeSpec

from .event_delivery import (
    CurrentAccess, DeliveryAccess, DeliveryOwner, EventDelivery, EventOriginal, KeyKind, SourceCheck, SourceReview, _Entry,
)
from .event_record_validation import check_original
from .first_lookup import Prerequisite
from .range_delivery import RangeOriginal
from .record_format import DATA_ERRORS, decode, local_id, seal


class _Read(TypedDict):
    """只存完整读取。按两种专用页解析，不能用 ObjectPage 接受丢失查找或缺键语义的页。"""

    stop: None
    requests: int
    request_ids: tuple[str, ...]
    stopped_page: None
    retryable: None
    receipt: str
    pages: tuple[LookupPage, ...] | tuple[QueryPage, ...]


class _Original(TypedDict):
    claim: EventClaim
    word: Mention
    by: Literal["name", "code"] | None
    constraints: tuple[Prerequisite, ...]
    prerequisite_kinds: tuple[KeyKind, ...]
    key_kinds: tuple[KeyKind, KeyKind]
    definitions: tuple[CatalogRef, ...]
    lookup: _Read
    linked: _Read
    range_lookup: RangeOriginal | None


class _Registered(TypedDict):
    claim_id: str
    original: _Original
    refs: tuple[str, str, str]
    requirements: tuple[tuple[tuple[str, str], ...], ...]


class _Record(TypedDict):
    version: Literal[1]
    owner: DeliveryOwner
    authorization: str
    end_reason: Literal["delivered", "insufficient_evidence", "budget_exhausted"]
    goal_id: str
    entries: list[_Registered]


# 仅补全领域类型中为避开循环依赖而延后声明的注解，输入不能指定类或模块。
_FORMAT = TypeAdapter(_Record)
_FORMAT.rebuild(_types_namespace={
    "Scope": Scope, "ReadRequest": ReadRequest, "TimeSpec": TimeSpec, "LinkBasis": LinkBasis,
    "EventReviewCutoff": EventReviewCutoff, "EventPlantScope": EventPlantScope,
})
_INVALID = "事件底稿无效"


def _encode(entry: _Entry, claim_id: str) -> _Registered:
    original = entry.original
    return {
        "claim_id": claim_id, "refs": entry.refs,
        "requirements": tuple(tuple(sorted(group)) for group in entry.requirements),
        "original": {**vars(original), "lookup": vars(original.lookup), "linked": vars(original.linked)},
    }


def _decode(
    record: dict | str, owner: DeliveryOwner, authorization: str, end_reason: str,
) -> tuple[str, dict[str, _Entry]]:
    """先识别存储损坏，再按原件独立核对权限及归属。摘要无法证明来源或授予展示权。"""
    data = decode(record, _FORMAT)
    if (
        not same_record(data["owner"], owner) or not local_id(owner.run_id) or not local_id(owner.session_id)
        or not all(value.strip() for value in vars(owner).values())
        or not same_record(data["authorization"], authorization) or not authorization.strip()
        or not same_record(data["end_reason"], end_reason) or not local_id(data["goal_id"])
        or bool(data["entries"]) != (end_reason == "delivered")
    ):
        raise ValueError
    ids = {data["goal_id"]}
    entries = {}
    for saved in data["entries"]:
        claim_id, refs = saved["claim_id"], saved["refs"]
        for value in (claim_id, *refs):
            if not local_id(value) or value in ids:
                raise ValueError
            ids.add(value)
        original = saved["original"]
        lookup, linked = ObjectResult(**original["lookup"]), ObjectResult(**original["linked"])
        # 第一版事件底稿只接收无缺项组，不能在空的去重结果下夹带逐页缺项原件。
        if any(
            type(page) is QueryPage and page.gap_report is not None
            for read in (lookup, linked) for page in read.pages
        ):
            raise ValueError
        restored = EventOriginal(**{**original, "lookup": lookup, "linked": linked})
        required = check_original(restored, owner, authorization)
        if saved["requirements"] != tuple(tuple(sorted(group)) for group in required):
            raise ValueError
        entries[claim_id] = _Entry(restored, required, refs)
    return data["goal_id"], entries


def export_event_record(
    delivery: EventDelivery, *, owner: DeliveryOwner, authorization: str, end_reason: str,
) -> dict:
    """导出前核对原执行授权，不取展示结果。授权 I/O 故障向上传递，底稿矛盾抛出 ValueError。"""
    if type(delivery) is not EventDelivery or not same_record(delivery._owner, owner):
        raise ValueError(_INVALID)
    # 发布时授权服务不可达须交给运行端处理，不能沿用展示入口把 I/O 故障归为不可见。
    access = delivery._current()
    if (
        type(access) is not DeliveryAccess or not same_record(access.owner, owner)
        or not same_record(access.authorization, authorization) or type(access.revision) is not str
        or not access.revision.strip()
    ):
        raise ValueError(_INVALID)
    try:
        data = _Record(
            version=1, owner=owner, authorization=authorization, end_reason=end_reason, goal_id=delivery.goal_id,
            entries=[_encode(entry, key) for key, entry in delivery._entries.items()],
        )
        body = _FORMAT.dump_python(data, mode="json", warnings="error")
        record = seal(body)
        # 保留与实际登记逐字段的对照。序列化若把子类、键类型或原始时区写丢，禁止发布。
        _, entries = _decode(record, owner, authorization, end_reason)
        if not same_record(delivery._entries, entries):
            raise ValueError
    except DATA_ERRORS:
        raise ValueError(_INVALID) from None
    return record


class _HistoricalDelivery(EventDelivery):
    """只读登记没有原图和签发权，保留原编号，禁止追加或重入登记。"""

    def __init__(self, owner, goal_id, entries, current, review):
        self._owner, self._goal_id, self._entries = owner, goal_id, entries
        self._current, self._review = current, review

    def register(self, run) -> None:
        return None


def restore_event_record(
    record: dict | str, *, owner: DeliveryOwner, authorization: str, end_reason: str, current: CurrentAccess,
    review: Callable[[SourceCheck], SourceReview | None],
) -> EventDelivery:
    """按独立的归属和终态核实应用库的 JSON 对象或文本。不符时抛出 ValueError，恢复后仍逐次核权。"""
    try:
        if not callable(current) or not callable(review):
            raise ValueError
        goal_id, entries = _decode(record, owner, authorization, end_reason)
    except DATA_ERRORS:
        raise ValueError(_INVALID) from None
    return _HistoricalDelivery(owner, goal_id, entries, current, review)
