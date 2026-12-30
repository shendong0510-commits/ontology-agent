"""沿已授权 MCP 会话逐页发现工具，清单完整后才开放受信读操作。"""

from asyncio import CancelledError
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NamedTuple

from mcp import ClientSession
from mcp_types import PaginatedRequestParams

from .contracts import Artifact, Contract, verified_contract
from .diagnostics import SdkTimer, SdkTrace

if TYPE_CHECKING:
    from .details import DefinitionDetail
    from .measure import MeasureItem
    from .rule import RuleResult

# 按定义版本读取的工具只在响应元数据中声明当前发布。
_MEASURE_TOOLS = ("get_measure_v3", "get_measure_v2", "get_measure")
_VERSIONED_TOOLS = {"get_rule", *_MEASURE_TOOLS}
_DIRECTORY_TOOLS = {"list_definitions", "get_definitions", "search_definitions"} | _VERSIONED_TOOLS
_OBJECT_TOOLS = {"lookup_objects", "query_objects"}
_DATA_TOOLS = _OBJECT_TOOLS | {"call_function"}
_SUPPORTED = _DIRECTORY_TOOLS | _DATA_TOOLS
type Stop = Literal["budget", "protocol", "invalid_cursor", "invalidated"]

# 由运行端在打开独占访问前绑定。一次上层读取可能在 SDK 内发起多次分页请求。
read_time_left: ContextVar[Callable[[], float] | None] = ContextVar("read_time_left", default=None)


class CatalogRef(NamedTuple):
    """本次读取核准的不可变引用。即使三个值相同，其他连接或旧目录的引用也不能复用。"""

    kind: str
    ref: str
    version: str

    @property
    def key(self) -> tuple[str, str]:
        return self.kind, self.ref


@dataclass
class _Directory:
    """将核实过的详情和数据清单绑定到目录，重列即废弃本组依据。"""

    release: int
    time_zone: str | None
    identity: object = field(default_factory=object, init=False, repr=False)
    refs: dict[tuple[str, str], CatalogRef] = field(default_factory=dict, repr=False)
    # 口径核对只认完整目录原有的声明。后续搜索和详情补入的引用不能扩大这份范围。
    listed: dict[CatalogRef, dict] = field(default_factory=dict, repr=False)
    measures: dict[CatalogRef, dict | None] = field(default_factory=dict, repr=False)
    issued_measures: dict[int, MeasureItem] = field(default_factory=dict, repr=False)
    # 一个版本只留一份核对底稿。重复读取时，各次交付的原件仍须按身份核实。
    definitions: dict[CatalogRef, DefinitionDetail] = field(default_factory=dict, repr=False)
    issued: dict[int, DefinitionDetail] = field(default_factory=dict, repr=False)
    rules: dict[int, tuple[RuleResult, dict]] = field(default_factory=dict, repr=False)
    data_snapshot: str | None = field(default=None, repr=False)
    receipts: set[str] = field(default_factory=set, repr=False)
    # 行动起草专用。重列目录后必须重新查阅，不能沿用上个访问下的候选范围。
    actions: dict[CatalogRef, dict] = field(default_factory=dict, repr=False)
    reading: bool = False


class ReadAccess:
    """一次独占访问的连接、范围和额度。只能通过本次发现取得工具，不能装入旧目录。"""

    def __init__(self, session: ClientSession, *, ontology: str, application: str, max_requests: int):
        self._session = session
        self._ontology = ontology
        self._application = application
        self._tools: dict[str, Contract] = {}
        self._max_requests = max_requests
        self._requests = 0
        self._trace: SdkTrace | None = None
        self._directory: _Directory | None = None
        self.stop: Stop | None = None

    @property
    def catalog(self) -> tuple[tuple[str, str], ...]:
        """运行端可直接传给 View.catalog。仅凭签名不能证明已具备单项读取资格。"""
        return tuple((name, tool.signature) for name, tool in sorted(self._tools.items()))

    @property
    def measure_tool(self) -> str | None:
        """只按本次受信发现择一。缺项或调用失败不能改用另一版补查。"""
        return next((name for name in _MEASURE_TOOLS if name in self._tools), None)

    @property
    def requests(self) -> int:
        """已发起的逻辑请求数，包括中断或被拒的请求。"""
        return self._requests

    @property
    def remaining(self) -> int:
        """同一访问中各项读取共用余额。访问作废后不可再发出请求。"""
        if self.stop or type(self._max_requests) is not int:
            return 0
        return max(0, self._max_requests - self._requests)

    @property
    def release(self) -> int | None:
        return self._directory.release if self._directory else None

    @property
    def directory_id(self) -> object | None:
        """仅供同一进程核对目录身份。重列同版也换标识，作废后无标识。"""
        return self._directory.identity if self._directory else None

    @property
    def time_zone(self) -> str | None:
        return self._directory.time_zone if self._directory else None

    @property
    def data_snapshot(self) -> str | None:
        """首个有效数据页绑定的清单。仅供受权运行端核实，不能由外部指定。"""
        return self._directory.data_snapshot if self._directory else None

    def _reserve(self) -> bool:
        """每次交给 SDK 前扣一次，不能等到收到响应才扣。"""
        if not self.remaining or self._expired():
            return False
        self._requests += 1
        return True

    def _expired(self) -> bool:
        """每页派发前和回包后检查，失效后不再接受本次访问的任何依据。"""
        remaining = read_time_left.get()
        if remaining is None or remaining() > 0:
            return False
        self.invalidate()
        return True

    def invalidate(self) -> None:
        """运行方在授权或连接变化时作废能力，保留已用次数和先前的停因。"""
        self._tools.clear()
        self._directory = None
        self.stop = self.stop or "invalidated"


async def discover_tools(
    session: ClientSession, *, ontology: str, application: str,
    version: str, artifacts: Mapping[str, Artifact], max_requests: int,
    trace: SdkTrace | None = None,
) -> ReadAccess:
    """只接收已初始化、关闭默认结果校验的独占只读会话。可在首个请求前绑定独占记录。"""
    return await _discover(
        session, ontology=ontology, application=application, version=version, artifacts=artifacts,
        max_requests=max_requests, trace=trace, allowed=_SUPPORTED,
    )


async def _discover(
    session: ClientSession, *, ontology: str, application: str, version: str, artifacts: Mapping[str, Artifact],
    max_requests: int, trace: SdkTrace | None, allowed: set[str] | frozenset[str],
    forbidden: frozenset[str] = frozenset(),
) -> ReadAccess:
    """按服务端用途核对独占连接。超出本次用途的工具不会进入可调用集合。"""
    access = ReadAccess(session, ontology=ontology, application=application, max_requests=max_requests)
    if type(trace) is SdkTrace:
        try:
            trace._bind(access)
        except (Exception, CancelledError):
            # 绑定是同步的可选操作，故障不能中断发现。SDK 等待中的取消照常传播。
            trace._failed = True
    seen: set[str] = set()
    cursors: set[str] = set()
    tools: dict[str, Contract] = {}
    params = None
    while access._reserve():
        timer = SdkTimer(access, "list_tools")
        try:
            try:
                with timer:
                    page = await session.list_tools(params=params)
            except Exception:
                # 低层会话可能同时抛出传输、协议和反序列化异常。诊断不回传异常正文。
                access.stop = "protocol"
                return access
            if access._expired():
                timer.outcome = "invalidated"
                return access
            if page.result_type != "complete":
                access.stop = "protocol"
                return access
            # 一项声明不可信只隔离该项。排查时仍要能看出本页存在契约冲突。
            outcome = "verified"
            for tool in page.tools:
                name = tool.name
                if name in forbidden:
                    access.stop = "protocol"
                    return access
                if name not in allowed:
                    continue
                # 不论第一次是否匹配，第二次同名都不能从中任选一份声明。
                if name in seen:
                    tools.pop(name, None)
                    outcome = "contract"
                    continue
                seen.add(name)
                if contract := verified_contract(tool, version, artifacts.get(name)):
                    tools[name] = contract
                else:
                    outcome = "contract"
            cursor = page.next_cursor
            if cursor is not None and (not cursor.strip() or cursor in cursors):
                access.stop = "invalid_cursor"
                timer.outcome = "invalid_cursor"
                return access
            timer.outcome = outcome
            if cursor is None:
                access._tools = tools
                return access
            cursors.add(cursor)
            params = PaginatedRequestParams(cursor=cursor)
        finally:
            timer.store()
    access.stop = access.stop or "budget"
    return access
