"""按成员和用途分别取得独占连接。五项行动只向受信服务开放，回显与凭据不进入诊断。"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from mcp_types import Tool

from ._read import _valid, same_value
from .contracts import Artifact, verified_contract
from .discovery import _SUPPORTED, ReadAccess
from .transport import _open_access

# 平台 d7c87a8 双向规范签名。名称相同的旧校验制品不包含锁后时钟，不能由配置自行降级。
_SIGNATURES = {
    "describe_action": "218109f29b0076fbc18b8a6d42f295905586fa132314317ddaf7bb4541ec5a94",
    "list_action_candidates": "cfdf9c4e02cb637702d3ea5f0a793124f303baaadfe97c4a880d8bd7b6fdf897",
    "validate_action": "770c27be37e885316a2d2237b2ae7390a8a657396fbe54a0adbf6a1b297aec1c",
    "submit_action": "d02a1fb4cedbe3b61cf9204f738f9f0f6555e676567ee47296d973c6eb6979cf",
    "check_action": "948e2e9b36c44cbd4a2b8b24b862e98e7bb355e1f5020c085a5d69f88a55e1b6",
}
_READ = frozenset({"describe_action", "list_action_candidates"})
_WRITE = frozenset(_SIGNATURES) - _READ
type Purpose = Literal["agent_read", "submit"]


class ActionFailure(Exception):
    """只传播固定停因。调用方必须结合是否已取得派发资格决定需要查证还是可以改稿。"""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def require(ok: object, code: str = "contract") -> None:
    if not ok:
        raise ActionFailure(code)


def text(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def identifier(value: object) -> bool:
    """平台回执与请求号均使用规范 UUID，避免多种写法掩盖重复。"""
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


@dataclass(frozen=True, slots=True, repr=False)
class ActionIdentity:
    """运行端从当前成员与授权快照重建。令牌服务返回的身份必须与此次独立核定的身份相同。"""

    user: str
    application: str
    ontology: str
    authorization: str
    revision: str

    def __post_init__(self):
        require(all(map(text, (self.user, self.application, self.ontology, self.authorization, self.revision))),
                "forbidden")


@dataclass(frozen=True, slots=True, repr=False)
class ActionDelegation:
    """身份服务给出的短期委托及核准元数据。不能持久化、带入图或用浏览器输入构造。"""

    identity: ActionIdentity
    client: str
    purpose: Purpose
    scopes: frozenset[str]
    token: str


def _matches(access: ReadAccess, name: str) -> bool:
    contract = access._tools.get(name)
    return bool(contract and name in _SIGNATURES
                and contract.signature.endswith(":" + name + ":" + _SIGNATURES[name]))


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ActionConnection:
    """只保留部署配置和委托工厂。装配、普通查询或读取目录都不会取得提交凭据。"""

    url: str
    read_client: str
    submit_client: str
    version: str
    artifacts: Mapping[str, Artifact]
    delegate: Callable[[ActionIdentity, Purpose], Awaitable[ActionDelegation]]
    timeout: float = 20
    protocol: str = "2026-07-28"

    def __post_init__(self):
        require(all(map(text, (self.read_client, self.submit_client, self.version)))
                and self.read_client != self.submit_client and callable(self.delegate), "configuration")
        # 先固定本地制品。真正发现时还须按这次连接的实际签名逐项核对。
        try:
            artifacts = deepcopy(dict(self.artifacts))
            for name, signature in _SIGNATURES.items():
                data = artifacts[name]
                local = Tool(name=name, input_schema=data["input"], output_schema=data["output"])
                pair = verified_contract(local, self.version, data)
                require(pair and pair.signature == f"{self.version}:{name}:{signature}")
            object.__setattr__(self, "artifacts", artifacts)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise ActionFailure("contract") from None

    @asynccontextmanager
    async def _open(
        self, identity: ActionIdentity, operation: str | None, max_requests: int,
    ) -> AsyncIterator[ReadAccess]:
        """提交用途的验证、提交、查证各自新开一次连接。停写时可单独核对原意图。"""
        require(type(identity) is ActionIdentity, "forbidden")
        write = operation is not None
        require(not write or operation in _WRITE)
        purpose: Purpose = "submit" if write else "agent_read"
        client = self.submit_client if write else self.read_client
        scopes = {"platform:read", "platform:submit"} if write else {"platform:read"}
        try:
            delegated = await self.delegate(identity, purpose)
        except Exception:
            raise ActionFailure("unavailable") from None
        require(
            type(delegated) is ActionDelegation and delegated.identity == identity and delegated.client == client
            and delegated.purpose == purpose and delegated.scopes == scopes and text(delegated.token),
            "forbidden",
        )
        # 读连接即使列出只读版预检，也不能发出预检。出现真正的提交能力说明委托错配。
        async with _open_access(
            url=self.url, token=delegated.token, protocol=self.protocol,
            application=identity.application, ontology=identity.ontology, version=self.version,
            artifacts=self.artifacts, max_requests=max_requests, timeout=self.timeout,
            allowed=_WRITE if write else _READ.union(_SUPPORTED), once=operation,
            forbidden=frozenset() if write else frozenset({"submit_action", "check_action"}),
        ) as channel:
            access = channel.access
            if channel.http_stop in {"unauthenticated", "forbidden"}:
                raise ActionFailure("forbidden")
            require(access and not access.stop and not channel.http_stop, "unavailable")
            if operation == "check_action":
                require(_matches(access, operation))
            elif write:
                # 禁止在无法查证原意图的部署上开启新动作。
                require(all(_matches(access, tool) for tool in _WRITE))
            else:
                require(_matches(access, "describe_action"))
            yield access

    async def _single(self, identity: ActionIdentity, name: str, args: dict) -> dict:
        """仅供图外单项操作。无自动重试，不对 SDK 的超时或错误回包做乐观解释。"""
        async with self._open(identity, name, 8) as access:
            return await invoke(access, name, args)


@asynccontextmanager
async def open_action_read_access(
    connection: ActionConnection, identity: ActionIdentity, *, max_requests: int = 128,
) -> AsyncIterator[ReadAccess]:
    """只有通过服务端行动准入的任务可使用。复用原有查询器，网络层只允许读工具。"""
    async with connection._open(identity, None, max_requests) as access:
        yield access


async def invoke(access: ReadAccess, name: str, args: dict) -> dict:
    """核对实际发现的双向契约、请求号及逐值回显。回包中的 request 可能含凭据，立即丢弃。"""
    require(_matches(access, name) and not access.stop, "unavailable")
    contract = access._tools[name]
    arguments = deepcopy(args) | {"ontology": access._ontology}
    require(_valid(contract.input, arguments), "invalid_input")
    require(access._reserve(), "budget")
    try:
        result = await access._session.call_tool(name, arguments)
    except Exception:
        access.invalidate()
        raise ActionFailure("unavailable") from None
    meta = result.meta or {}
    body = result.structured_content
    rid, release = meta.get("requestId"), meta.get("release")
    require(not access.stop and result.result_type == "complete" and identifier(rid)
            and type(release) is int and release >= 0 and type(body) is dict
            and _valid(contract.output, body) and result.is_error == ("code" in body))
    if result.is_error:
        code = body["code"]
        require(body["requestId"] == rid and body["type"] == f"urn:ontology:error:{code}")
        if code == "confirmation_invalid":
            # 通用 Problem 允许扩展字段。只有平台明确的单一拒绝能解除未决占用，
            # 混入操作结果、重试提示或其他分支的回包必须按不明处理。
            require(name == "submit_action" and body["status"] == 409 and body["retryable"] is False
                    and body.keys() == {"type", "code", "title", "status", "retryable", "requestId", "detail"})
            raise ActionFailure("confirmation_invalid")
        if code in ("forbidden", "not_found", "unauthenticated", "invalid_input", "snapshot_expired",
                    "data_not_ready", "state_conflict", "data_unavailable"):
            raise ActionFailure(code)
        raise ActionFailure("rejected")
    require(same_value(body.get("request"), arguments))
    if name == "check_action" and body.get("status") == "unknown":
        require(body.keys() == {"status", "checkedAt", "request"})
    else:
        require(body.get("application") == access._application and body.get("release") == release)
    if "release" in arguments:
        require(arguments["release"] == release)
    return deepcopy({k: v for k, v in body.items() if k != "request"})
