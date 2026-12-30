"""按当前授权读取只读任务。查看待答项和已登记的结论都不推进任务版本。"""

from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass

from .clarification import Clarification, CurrentQuestion, QuestionGrant
from .event_delivery import CurrentAccess, DeliveryAccess, DeliveryOwner, EventDelivery


@dataclass(frozen=True, repr=False)
class RunRecord:
    """存储方一次取回的任务元数据与该任务的事件登记。"""

    owner: DeliveryOwner
    version: int
    last_event_id: int
    end_reason: str
    delivery: EventDelivery
    _: KW_ONLY
    status: str = "ended"
    read_only: bool = True
    confirmed_window: bool = False


@dataclass(frozen=True, repr=False)
class WaitingRun:
    """存储方按本次请求提供待答登记和实时展示许可。独立目标有登记时才传 delivery。"""

    owner: DeliveryOwner
    version: int
    last_event_id: int
    goal_id: str
    pending: Clarification
    current: CurrentQuestion
    _: KW_ONLY
    delivery: EventDelivery | None = None
    status: str = "waiting_input"
    read_only: bool = True


type FindRun = Callable[[DeliveryAccess, str], RunRecord | WaitingRun | None]


class ReadUnavailable(Exception):
    """入口的身份或任务服务明确不可用，调用方可以稍后重新认证并读取。"""


@dataclass(frozen=True, repr=False)
class RunReads:
    """接入方提供受控凭据解析和任务查询。前者在授权变化时必须更新代次。"""

    authenticate: Callable[[str], DeliveryAccess | None]
    find: FindRun

    def bind(self, token: str) -> ReadRequest | None:
        """凭据仅在本次请求内使用。后续复核发现换人、换范围或换代时整次拒绝。"""
        try:
            initial = self.authenticate(token)
        except OSError as exc:
            raise ReadUnavailable from exc
        if initial is None:
            return None

        def current() -> DeliveryAccess | None:
            access = self.authenticate(token)
            return access if access == initial else None

        return ReadRequest(initial, current, self.find)


@dataclass(frozen=True, repr=False)
class ReadRequest:
    """仅供已认证的单次读取使用，两次查看之间不能复用。"""

    access: DeliveryAccess
    current: CurrentAccess
    find: FindRun

    def _question(self, record: WaitingRun) -> dict | None:
        """整题由原登记按输入修订和可见标签复核，展示许可不能代替请求凭据。"""
        if type(record.pending) is not Clarification or type(record.version) is not int:
            return None

        def display() -> QuestionGrant | None:
            grant = record.current()
            if grant is not None and grant.access == self.access and grant.version == record.version:
                return grant
            return None

        try:
            if self.current() != self.access:
                return None
            question = record.pending.question(current=display)
            # 最后一次核对标签期间也可能撤权或补答。旧问题不能搭配新版本返回。
            if question is None or self.current() != self.access or record.pending.version != record.version:
                return None
            return question
        except OSError:
            return None

    def read(self, run_id: str, claim_id: str | None = None) -> dict | None:
        """任务归属与凭据须一致，交付层再按实际登记核对。不可见与不存在都返回 None。"""
        if self.access.owner.run_id != run_id:
            return None
        try:
            record = self.find(self.access, run_id)
        except OSError as exc:
            raise ReadUnavailable from exc
        if record is None or record.owner != self.access.owner or record.read_only is not True:
            return None
        waiting = isinstance(record, WaitingRun)
        if record.status != ("waiting_input" if waiting else "ended"):
            return None
        if claim_id is not None:
            # 独立结论只依赖本次业务读权，题目失效不应让它一起消失。
            if record.delivery is None:
                return None
            detail = record.delivery.evidence(run_id, claim_id, current=self.current)
            if detail is not None and detail["claimId"] != claim_id:
                raise ValueError("详情与请求的结论不一致")
            return detail

        projection = {"goals": [], "claims": []}
        if record.delivery is not None:
            projection = record.delivery.snapshot(
                run_id, current=self.current, confirmed_window=not waiting and record.confirmed_window,
            )
            if projection is None:
                return None
            if projection.keys() != {"goals", "claims"}:
                raise ValueError("快照投影包含意外字段或缺少必要字段")
        elif not waiting:
            return None

        if waiting:
            # 复核独立证据的过程中也可能已换题，最后再取当前问题。
            question = self._question(record)
            if question is None or any(g["goalId"] == record.goal_id for g in projection["goals"]):
                return None
            goal = {"goalId": record.goal_id, "kind": "fact", "coverage": "unknown"}
            projection = {**projection, "goals": [goal, *projection["goals"]], "pending": question}
        else:
            projection = {**projection, "endReason": record.end_reason}
        return {
            "sessionId": record.owner.session_id, "runId": record.owner.run_id,
            "version": record.version, "lastEventId": record.last_event_id,
            "readOnly": record.read_only, "status": record.status,
            **projection,
        }
