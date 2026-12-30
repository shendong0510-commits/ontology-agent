"""行动会话的服务端准入与短事务。普通工作台不构造委托，不向浏览器返回授权信息。"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform.actions import (
    ActionConnection, ActionFailure, ActionIdentity, open_action_read_access,
)
from ontology_agent.domain.selection import DefinitionRef

from .action_drafts import ActionModel, DraftFailure, open_action_sets
from .action_reads import ActionSets
from .event_delivery import DeliveryAccess, DeliveryOwner
from .published_event import EventIntent
from .run_creation import RunRequest

if TYPE_CHECKING:
    from ontology_agent.adapters.postgres.action_ledger import ActionLedger
    from .workspace_progress import Diagnose


class ActionError(Exception):
    """仅固定错误分类可以通过运行边界。不可见资源统一隐藏存在性。"""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def require(ok: object, code: str = "conflict"):
    if not ok:
        raise ActionError(code)


def public_ref() -> str:
    """随机引用只用于定位。读取和命令仍须独立验证所属任务和成员。"""
    return token_urlsafe(18)


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ActionGrant:
    """部署方按本人、当前会话与授权代次独立发放。允许查看、准备新写与查原意图分开核对。"""

    release: int
    zone: str
    intent: EventIntent
    actions: frozenset[DefinitionRef]
    can_write: bool = False
    can_check: bool = False

    def __post_init__(self):
        if (
            type(self.release) is not int or self.release <= 0 or type(self.zone) is not str or not self.zone.strip()
            or type(self.intent) is not EventIntent or self.intent.error()
            or type(self.actions) is not frozenset or not self.actions
            or not all(type(r) is DefinitionRef and r.kind == "actionType" for r in self.actions)
            or type(self.can_write) is not bool or type(self.can_check) is not bool
        ):
            raise ValueError("行动授权不完整")


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ControlledActions:
    """显式装配的行动端。当前授权回调不得用旧委托冒充当前成员，也不能从自然语言决定开关。"""

    ledger: ActionLedger
    connection: ActionConnection
    authorize: Callable[[DeliveryAccess], ActionGrant | None]
    model: Callable[[DeliveryAccess, str], ActionModel | None] | None = None
    diagnose: Diagnose | None = None
    lease_seconds: int = 90
    max_requests: int = 128
    reads_left: int = 40

    def __post_init__(self):
        if (
            type(self.connection) is not ActionConnection or not callable(self.authorize)
            or not callable(getattr(self.ledger, "transaction", None))
            or self.model is not None and not callable(self.model)
            or self.diagnose is not None and not callable(self.diagnose)
            or not all(type(n) is int and n > 0 for n in (self.lease_seconds, self.max_requests, self.reads_left))
        ):
            raise ValueError("受控行动服务装配不完整")

    def bind(self, request: RunRequest) -> ActionSession:
        """不留存 HTTP 凭据。命令、后台查证与查看都从宿主重新绑定本人。"""
        p = request.principal
        require(p.can_read is True and request.current() is True, "forbidden")
        return ActionSession(self, request, ActionIdentity(*p.subject, p.authorization, p.revision))


@dataclass(frozen=True, slots=True, repr=False)
class ActionSession:
    """只在单次请求、派发或查证内使用。离开事务后才能调用平台与图。"""

    runtime: ControlledActions
    request: RunRequest
    identity: ActionIdentity

    def access(self, state: dict) -> DeliveryAccess:
        ref = state["ref"]
        owner = DeliveryOwner(*self.request.principal.subject, ref["sessionId"], ref["runId"])
        return DeliveryAccess(owner, self.identity.authorization, self.identity.revision)

    def grant(self, state: dict, *, write=False, check=False) -> ActionGrant:
        """任务内容、已核事实和原话按当前成员与原范围检查。处于停写时仍能单独查询。"""
        request = self.request
        require(request.current() is True and request.principal.can_read is True, "not_found")
        grant = self.runtime.authorize(self.access(state))
        require(type(grant) is ActionGrant, "not_found")
        if "context" in state:
            scope = request.service.scope
            allowed = scope and scope.expected(request.principal, dict(state["context"]))
            require(allowed and allowed.same_terms(grant.intent), "not_found")
        if write:
            require(request.principal.can_create is True and grant.can_write and grant.can_check, "forbidden")
        if check:
            require(grant.can_check, "forbidden")
        require(request.current() is True, "not_found")
        return grant

    async def transaction(self, apply):
        """新命令和查看必须在事务入口仍持当前凭据，派发前另查原同意与行动授权。"""
        def authorized(tx):
            require(self.request.current() is True, "forbidden")
            return apply(tx)

        return await self.settle(authorized)

    async def settle(self, apply):
        """按绑定时的原身份落回包或收回未用资格。失权后也必须记账，不据此发起新请求或回显。"""
        from ontology_agent.adapters.postgres.action_ledger import LedgerError

        def short():
            try:
                with self.runtime.ledger.transaction(self.identity) as tx:
                    result = apply(tx)
                return result
            except LedgerError as exc:
                raise ActionError(exc.code) from None

        return await asyncio.to_thread(short)

    @asynccontextmanager
    async def opened(self, state: dict, grant: ActionGrant) -> AsyncIterator[ActionSets]:
        """每轮新领 agent_read，依据本次授权核实同清单范围。永不回退到写用途。"""
        def current():
            return self.grant(state) == grant

        require(current(), "not_found")
        try:
            async with open_action_read_access(
                self.runtime.connection, self.identity, max_requests=self.runtime.max_requests,
            ) as sdk:
                sets = await open_action_sets(
                    sdk, self.access(state), state["question"], service=self.request.service,
                    principal=self.request.principal, context=state["context"], intent=grant.intent,
                    release=grant.release, zone=grant.zone, authorize=lambda _: grant.actions,
                    current=current, version=state["ref"]["version"], reads_left=self.runtime.reads_left,
                )
                yield sets
                sets.guard()
            require(current(), "not_found")
        except (ActionFailure, DraftFailure) as exc:
            if exc.code in ("forbidden", "not_authorized", "not_found", "parent_unavailable"):
                raise ActionError("not_found") from None
            if exc.code in ("invalid_selection", "invalid_value", "missing_origin", "missing_title", "invalid_object"):
                raise ActionError("invalid_request") from None
            if exc.code in ("stale", "stale_candidate", "stale_definition", "parent_changed", "changed", "conflict"):
                raise ActionError("conflict") from None
            raise ActionError("unavailable") from None
