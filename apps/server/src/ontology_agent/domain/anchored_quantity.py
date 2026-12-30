"""已核验主体下的一组数量事实。业务主键、上级键和前后时刻都由本次口径决定。"""

from dataclasses import dataclass
from decimal import Decimal

from .quantities import AtOrBefore, Equals, QuantityRow


@dataclass(frozen=True)
class Positive:
    """只用于已核实的非负量值，排除其中的零。"""

    field: str


@dataclass(frozen=True)
class Ordered:
    """同笔实际时刻按绝对时间比较，允许相等。空值能否作为排除依据须由声明批准。"""

    before: str
    after: str
    null_means_unseen: bool = False


@dataclass(frozen=True)
class OneOf:
    """按受信口径逐项比对明细或上级的完整文本。空值不能作为排除理由。"""

    field: str
    values: tuple[str, ...]


type ParentCondition = Equals | OneOf
type Condition = ParentCondition | AtOrBefore | Ordered | Positive


@dataclass(frozen=True, repr=False)
class LineDecision:
    """保留明细原行、对应上级原行及逐项判定。未通过的事实不能在核对重复行前删去。"""

    row: QuantityRow
    parent: QuantityRow | None
    checks: tuple[tuple[Condition, bool], ...]
    parent_checks: tuple[tuple[ParentCondition, bool], ...]

    @property
    def included(self) -> bool:
        return all(passed for _, passed in (*self.checks, *self.parent_checks))


@dataclass(frozen=True, repr=False)
class Calculation:
    """每项独立交付，None 表示尚无依据。差额为基准减合计，可为负。"""

    total: Decimal | None = None
    unit: str | None = None
    baseline: Decimal | None = None
    baseline_unit: str | None = None
    difference: Decimal | None = None
    decisions: tuple[LineDecision, ...] = ()
    gaps: tuple[str, ...] = ()
    # 按声明次序保留各附加列的全名。某一项缺证时仍能交付其余小计。
    deductions: tuple[tuple[str, Decimal | None], ...] = ()
    balance: Decimal | None = None
