"""受信任务的明细合计契约。只表达终点对象主键对应完整业务行、资格均在该行的口径。"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from .link_basis import LinkBasis
from .temporal import TimeCondition

if TYPE_CHECKING:
    from .reading import ReadRequest, Scope


@dataclass(frozen=True)
class Equals:
    """同一行的文本或布尔值必须与指定值同类型且相等。"""

    field: str
    value: str | bool


@dataclass(frozen=True)
class AtOrBefore:
    """实际发生时刻不得晚于观察时点。显式空值的解释由口径批准。"""

    field: str
    null_means_unseen: bool


@dataclass(frozen=True)
class QuantityRule:
    """终点主键是去重键，量值、单位和资格均用该类型内的局部属性名。"""

    source: str
    version: str
    grain: str
    object_type: str
    key: str
    key_type: Literal["string", "integer"]
    amount: str
    unit: str
    conditions: tuple[Equals | AtOrBefore, ...]

    @property
    def columns(self) -> tuple[tuple[str, str], ...]:
        """完整条件按且组合。主键在对象行上单独返回，不混入选列。"""
        fields = [(self.amount, "decimal"), (self.unit, "string")]
        for term in self.conditions:
            kind = "timestamp" if isinstance(term, AtOrBefore) else "boolean" if type(term.value) is bool else "string"
            fields.append((term.field, kind))
        return tuple(fields)


@dataclass(frozen=True)
class QuantityOutput:
    """从读法声明独立核实返回类型与列。只返回合格行时无法与前序排除的记录核对。"""

    object_type: str
    key: str
    key_type: Literal["string", "integer"]
    columns: tuple[tuple[str, str], ...]
    unfiltered: bool


@dataclass(frozen=True, repr=False)
class QuantityTarget:
    """起点、指标和口径均属于本次任务。sources 保留定位依据、首读回执和选中页请求。"""

    task_id: str
    scope: Scope
    ref: str
    object_type: str
    key: str | int
    sources: tuple[str, str, str]
    lookup_page: int
    lookup_version: str
    metric: str
    as_of: str
    unit: str
    empty_means_zero: bool
    rule: QuantityRule
    condition: TimeCondition | None = None
    # 相同起点与规则可对应不同明细关系，重入和补查均须核对该依据。
    link_basis: LinkBasis | None = None

    def matches(self, other: object) -> bool:
        """比较实际派发与重入的目标。布尔与整数不能互换，业务时刻相等也不能替换原词和出处。"""
        if not isinstance(other, QuantityTarget) or self != other:
            return False
        return (
            type(self.key) is type(other.key) and type(other.lookup_page) is int
            and type(other.empty_means_zero) is bool
            and all(
                type(term.value) in (str, bool) if isinstance(term, Equals) else type(term.null_means_unseen) is bool
                for term in other.rule.conditions
            )
            and (self.condition is None or (
                type(other.condition.start) is int and self.condition.start == other.condition.start
                and self.condition.text == other.condition.text and self.condition.source == other.condition.source
            ))
        )


@dataclass(frozen=True, repr=False)
class QuantityRow:
    """留存实际属性值与所在页。键按声明还原类型，派发端保留相应的原始页组。"""

    origin: int | str
    key: int | str
    object_type: str
    properties: tuple[tuple[str, str | int | bool | None], ...]
    page: int
    request_id: str
    receipt: str


@dataclass(frozen=True, repr=False)
class QuantityObservation:
    """一次明细读取。尚未收到回执便中止时保留尝试，不声称读到了空集。"""

    request: ReadRequest
    scope: Scope
    coverage: Literal["complete", "partial", "unknown", "stale"]
    receipt: str | None = None
    request_ids: tuple[str, ...] = ()
    data_version: str | None = None
    rows: tuple[QuantityRow, ...] = ()

    @property
    def option_ref(self) -> str:
        return self.request.option_ref


@dataclass(frozen=True, repr=False)
class QuantityClaim:
    """仅以完整回执作证。decisions 按业务键保留未通过的条件列，空元组表示计入。"""

    value: Decimal
    observation: QuantityObservation
    decisions: tuple[tuple[str | int, tuple[str, ...]], ...]
    basis: Literal["current_records"] = "current_records"
