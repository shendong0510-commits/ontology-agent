"""已授权的对象定位输入。服务端分别提供匹配依据、检索范围和可复核的候选事实。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .event_window import EventPlantScope, EventReviewCutoff
    from .grounding import Mention
    from .link_basis import LinkBasis
    from .reading import Scope
    from .temporal import TimeSpec


@dataclass(frozen=True)
class EntityRule:
    """受信定义与条件的出处。required 是必须逐项核实的角色，末段简称还须声明业务日来源。"""

    object_type: str
    by: Literal["name", "code", "alias", "segment", "conditions", "lookup", "range_segment", "attributes"]
    source: str
    required: tuple[str, ...] = ()
    separator: str | None = None
    day_field: str | None = None


@dataclass(frozen=True, repr=False)
class RowMatch:
    """本次查找的逐行命中。标题和编码仅保留实际回显，不能当作未回显的别名。"""

    key: str | int
    by: Literal["name", "code", "alias"]
    page: int
    title: str
    code: str | None
    constraints: tuple[tuple[str, str | int], ...]


@dataclass(frozen=True, repr=False)
class RangeMatch:
    """范围查询的实际键、页号和选列原值。日期和条件的文本投影不替代回显。"""

    key: str | int
    page: int
    properties: Mapping[str, str | int | None]


@dataclass(frozen=True)
class EntityCandidate:
    """value 仅放实际匹配值。平台别名可能无原值，此时必须有整组核准依据。"""

    ref: str
    object_type: str
    source: str = field(compare=False)
    attributes: Mapping[str, str] = field(default_factory=dict)
    value: str | None = field(default=None, repr=False)
    match: RowMatch | RangeMatch | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RangeCandidate(EntityCandidate):
    """平台范围行必须随整组使用。即使副本被清空 match，也不能降为旧样例。"""

    match: RangeMatch = field(kw_only=True, repr=False)
    basis: RangeBasis | None = field(default=None, kw_only=True, repr=False)


@dataclass(frozen=True, repr=False)
class MeasuredValue:
    """获准核对的数值与单位。单位来自同一行的指定列或受信声明中的固定单位。"""

    amount: Decimal
    unit: str
    unit_source: str
    unit_field: str | None
    fixed_unit: str | None


@dataclass(frozen=True, repr=False)
class RangeBasis:
    """运行端签发的范围依据。简称按日查找，按属性查找时单独保存本地比对许可。"""

    task_id: str
    revision: str
    as_of: str
    identifier: str | None
    conditions: tuple[tuple[str, str, str | int, str], ...]
    plants: tuple[str, ...]
    partition_source: str | None
    request_ids: tuple[str, ...]
    zone: str | None = None
    time: TimeSpec | None = None
    local_source: str | None = None
    review_cutoff: EventReviewCutoff | None = None
    plant_scope: EventPlantScope | None = None
    scope_link: LinkBasis | None = None


@dataclass(frozen=True, repr=False)
class LookupEvidence:
    """运行端从同一查找冻结的依据。保留原候选元组，防止拆出部分行或跨查询拼接。"""

    question: str
    word: Mention | None
    by: Literal["name", "code"] | None
    scope: Scope
    receipt: str
    rule: EntityRule
    constraints: Mapping[str, str | int | MeasuredValue]
    candidates: tuple[EntityCandidate, ...]
    basis: RangeBasis | None = None


@dataclass(frozen=True)
class EntityLookup:
    """一组同类型检索结果。constraints 是服务端核实的条件值，source 指向本次读取依据。"""

    rule: EntityRule
    scope: Scope
    source: str
    kind: Literal["exact", "range", "similar", "no_index"]
    coverage: Literal["complete", "partial", "unknown"]
    candidates: tuple[EntityCandidate, ...]
    text: str = ""
    constraints: Mapping[str, str | int | MeasuredValue] = field(default_factory=dict)
    evidence: LookupEvidence | None = field(default=None, repr=False)
