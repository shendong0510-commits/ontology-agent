"""只读图所需的窄接口。调用方负责把实例绑定到一次任务，不提供写本体的入口。"""

from typing import Protocol, runtime_checkable

from ontology_agent.domain.event_window import EventClaim
from ontology_agent.domain.property_reads import PropertyInput, PropertyRequest, PropertyView
from ontology_agent.domain.quantities import QuantityClaim
from ontology_agent.domain.reading import Claim, ModelInput, ReadRequest, View
from ontology_agent.domain.selection import InputMeasurement, SelectionRecord


class _ReadTask(Protocol):
    """同步与异步入口共用授权视图和结论登记。"""

    def current(self) -> View:
        """返回当前受权目录、已绑定读法及本组记录。重入沿用账上余额，更正目标后隔离旧组。"""
        ...

    def record_claim(self, revision: str, claim: Claim | EventClaim | QuantityClaim) -> bool:
        """当前版本和读权仍有效时登记结论。返回假表示需要重新核对，不能交付旧值。"""
        ...


@runtime_checkable
class SelectionRun(Protocol):
    """需要选路的任务提供本地计量和登记。异步直读无需装配这两个端口。"""

    def measure_input(self, revision: str, request: ModelInput | PropertyInput) -> InputMeasurement | None:
        """按选择器的最终格式在本地核算指令、消息包装、声明和数据，统一用 tokens。

        不外发、不扣额。上界无法保证时返回 None，模型、包装或预算变化须换版本。
        """
        ...

    def record_context(self, record: SelectionRecord) -> bool:
        """仅在原版本下保存选择依据，不扣读额。版本或授权失效时拒绝登记并返回假。"""
        ...


class ReadRun(_ReadTask, SelectionRun, Protocol):
    """同步任务可在多条合格读法间选路。"""

    def dispatch(self, request: ReadRequest) -> bool:
        """终核权限、版本及预绑定请求，按读法去重扣减额度。登记尝试、观察与独立回执并推进版本后才返回真。"""
        ...


class AsyncReadRun(_ReadTask, Protocol):
    """异步任务按次派发已绑定的读法。多选时还要实现 SelectionRun。"""

    async def adispatch(self, request: ReadRequest) -> bool:
        """等待平台前终核授权、版本、绑定与余额，去重记账。已登记的中止也返回真，由图判断停点。"""
        ...


class PropertyRun(SelectionRun, Protocol):
    """单图取证端口。逐键任务每次派发后按原目标独立核验并登记，可保留部分结果。"""

    def current(self) -> PropertyView: ...

    async def adispatch(self, request: PropertyRequest) -> bool: ...


@runtime_checkable
class Selector(Protocol):
    def choose(self, revision: str, request: ModelInput) -> str | None:
        """服务端按 revision 终核出域和预算，按核算时的格式发送原请求。返回当次别名或不选。"""
        ...


@runtime_checkable
class AsyncSelector(Protocol):
    """异步选择只接收已计量和登记的输入。版本供服务端复核，模型只见 request。"""

    async def achoose(self, revision: str, request: ModelInput | PropertyInput) -> str | None:
        """发出前终核出域许可和累计预算，返回时登记实际用量并复核授权，取消须向上传递。

        只提议当轮一个别名或放弃。图重新绑定后才可能派发，选择器无权读取或重试。
        """
        ...
