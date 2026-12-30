"""逐条核准受理后的首问。只有已确认派发并重新核权的持有人能进入一次受控回调。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .event_delivery import DeliveryAccess, DeliveryOwner
from .run_creation import FirstQuestion
from .run_reads import ReadUnavailable


@dataclass(frozen=True, repr=False)
class StartClaim:
    """只供运行端核对原许可和持有资格。授权方与执行方均不接收尝试代次和凭据。"""

    access: DeliveryAccess
    attempt: int
    holder: str
    # 取创建原任务的事务时刻。重领改变持有人和期限，不改变问题的观察基准。
    created_at: datetime | None = None


class StartStore(Protocol):
    """每次变更独立提交并释放连接。持有资格失效返回空或 False，提交不明须抛出异常。"""

    def claim(self) -> StartClaim | None:
        """最多取一项待办，只有尚未派发且过期的领取可以被替代。"""
        ...

    def dispatch(self, claim: StartClaim) -> bool:
        """仅领取到派发的那次转换能返回 True，已派发不可重放。"""
        ...

    def consume(self, claim: StartClaim) -> FirstQuestion | None:
        """复核仍在期限内并消费唯一启动资格，随后才可交出原始输入。"""
        ...

    def reject(self, claim: StartClaim, *, dispatched: bool) -> bool:
        """启动前明确失权，只能拒绝仍处于本次核权阶段的任务。"""
        ...

    def fail(self, claim: StartClaim) -> bool:
        """只登记当前持有人在回调中遇到的失败，不接收异常内容。"""
        ...


@dataclass(frozen=True, repr=False)
class StartAdmission:
    """两种显式入口共用单次启动资格。authorize 专查当前只读执行权，独立于查看许可。"""

    store: StartStore
    authorize: Callable[[DeliveryOwner], DeliveryAccess | None]

    def _approved(self, claim: StartClaim, *, dispatched: bool) -> bool:
        """明确撤权返回 None。临时不可核实保留当前状态，未派发可重领，已派发只能清理。"""
        try:
            current = self.authorize(claim.access.owner)
        except (OSError, ReadUnavailable):
            return False
        if current != claim.access:
            self.store.reject(claim, dispatched=dispatched)
            return False
        return True

    def _take(self) -> tuple[StartClaim, FirstQuestion] | None:
        """仅在确认派发并消费资格后交给执行方。任一提交结果不明都直接上报。"""
        claim = self.store.claim()
        if claim is None or not self._approved(claim, dispatched=False):
            return None
        if not self.store.dispatch(claim) or not self._approved(claim, dispatched=True):
            return None
        question = self.store.consume(claim)
        return (claim, question) if question is not None else None


@dataclass(frozen=True, repr=False)
class StartDispatch(StartAdmission):
    """只核对启动的受控入口。执行结果交接由单独装配的事件入口承担。"""

    execute: Callable[[DeliveryAccess, FirstQuestion], None]

    def step(self) -> bool:
        """只报告是否进入了回调。提交不明向上报告，不凭本地对象重试派发或回写。"""
        item = self._take()
        if item is None:
            return False
        claim, question = item
        try:
            # 此回调没有可复核的业务回执。正常返回也不发布结果，失联由过期处理裁决。
            self.execute(claim.access, question)
        except Exception:
            self.store.fail(claim)
        return True
