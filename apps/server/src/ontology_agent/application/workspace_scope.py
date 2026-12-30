"""由受信应用独立核准整组条件。原任务冻结范围、观察时点及依据，查看和执行沿用同一判据。"""

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .published_event import EventIntent, IntentTerms
from .run_reads import ReadUnavailable

if TYPE_CHECKING:
    from .run_creation import RunPrincipal


class InvalidScope(Exception):
    """首问缺少完整的条件依据，不能降级为只使用观察时点。"""


@dataclass(frozen=True, repr=False)
class SnapshotTime:
    """受信应用给出的时点用途。保存带版属性的值引用，不携带跨访问的目录签发权。"""

    field: str
    property: DefinitionRef


@dataclass(frozen=True, repr=False)
class ScopeGrant:
    """应用从独立来源核对名称、标识和各时点的用途后给出。来源和版本是业务依据，不是凭据。"""

    context: Mapping[str, str]
    terms: IntentTerms
    source: str
    version: str
    snapshots: tuple[SnapshotTime, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "context", MappingProxyType(dict(self.context)))
        if type(self.snapshots) is not tuple:
            raise ValueError("快照声明必须是不可变的用途清单")

    def valid_snapshots(self, fields: Mapping[str, str]) -> bool:
        """受理时只核格式、用途和先后。选到该类型时再用当次发布核实实际属性。"""
        observed = event_instant(self.terms.as_of)
        owners = set()
        for item in self.snapshots:
            if (
                type(item) is not SnapshotTime or type(item.field) is not str or item.field == "asOf"
                or fields.get(item.field) != "date-time" or type(item.property) is not DefinitionRef
                or item.property.kind != "property" or type(item.property.ref) is not str
            ):
                return False
            owner, _, column = item.property.ref.partition(".")
            stamp = event_instant(self.context.get(item.field))
            if (
                owner in owners or "." in column or not all(
                    type(s) is str and s and s == s.strip() and "\x00" not in s
                    for s in (owner, column, item.property.version)
                )
                or stamp is None or observed is None or stamp > observed
            ):
                return False
            owners.add(owner)
        return True

    def snapshot_for(self, owner: str) -> SnapshotTime | None:
        """只在整组声明已核准、目标已独立确定之后按所属类型取用。"""
        return next((s for s in self.snapshots if s.property.ref.partition(".")[0] == owner), None)

    def matches(self, intent: EventIntent | None) -> bool:
        """旧单时点入口没有核实独立快照的能力，不能只比较主时点就继续执行。"""
        return not self.snapshots and self.same_terms(intent)

    def same_terms(self, intent: EventIntent | None) -> bool:
        """支持逐源核对的入口先检查共同条件，选定实际读取的类型后再核对快照用途。"""
        return type(intent) is EventIntent and not intent.error() and intent.terms() == self.terms

    def ordinary(self, *owners: str) -> bool:
        """每个来源都已确定且均未声明独立快照，才可沿用原观察时点。"""
        return bool(owners) and all(name and self.snapshot_for(name) is None for name in owners)


@dataclass(frozen=True, repr=False)
class WorkspaceScope:
    """显式启用的完整条件声明。resolve 只接收受信主体，不能从请求体推导预期值。"""

    fields: Mapping[str, Literal["text", "date-time"]]
    resolve: Callable[[RunPrincipal], ScopeGrant | None]

    def __post_init__(self) -> None:
        fields = dict(self.fields)
        if len(fields) < 2 or fields.get("asOf") != "date-time" or any(
            type(k) is not str or not k.strip() or "\x00" in k or v not in ("text", "date-time")
            for k, v in fields.items()
        ):
            raise ValueError("工作台需要完整的条件声明和观察时点")
        object.__setattr__(self, "fields", MappingProxyType(fields))

    def expected(self, principal: RunPrincipal, context: dict[str, str]) -> ScopeGrant | None:
        """缺项、字段未获准或原值不符一律拒绝。依赖不可用单独报告，不能视为未启用。"""
        if context.keys() != self.fields.keys() or not self.fields.items() <= principal.context_fields.items():
            return None
        try:
            grant = self.resolve(principal)
        except Exception as exc:
            # 委托可能通过不同协议报告不可用。不能把核验故障解释成用户填错了条件。
            raise ReadUnavailable from exc
        if (
            type(grant) is not ScopeGrant or grant.context != context
            or not all(type(s) is str and s.strip() for s in (grant.source, grant.version))
            or type(grant.terms) is not IntentTerms or grant.terms.error()
            or grant.terms.as_of != context["asOf"] or not grant.valid_snapshots(self.fields)
        ):
            return None
        return grant

    def freeze(self, principal: RunPrincipal, context: dict[str, str]) -> ScopeGrant:
        """登记独立副本，应用随后替换条件或回看出处不能改写原任务。"""
        grant = self.expected(principal, context)
        if grant is None:
            raise InvalidScope
        return ScopeGrant(grant.context, deepcopy(grant.terms), grant.source, grant.version, deepcopy(grant.snapshots))
