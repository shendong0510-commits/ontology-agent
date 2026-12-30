"""多条读法需要选择时的受权资料、模型可见语义和服务端核对记录。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .quantities import QuantityTarget
    from .reading import Scope, Target


@dataclass(frozen=True)
class DefinitionRef:
    """直接依赖声明的种类、稳定引用和内容版本。内容版本可以早于本次发布。"""

    kind: str
    ref: str
    version: str


@dataclass(frozen=True)
class Definition:
    """接入方提供的获准说明。只接收必要的 requires，相关线索不作依赖。"""

    version: str
    scope: Scope
    description: str
    source: str
    requires: tuple[DefinitionRef, ...]


@dataclass(frozen=True)
class SelectionExample:
    """示例可整组省略。只有本次视图明确批准的文本可发给选择器。"""

    revision: str
    scope: Scope
    text: str
    approved: bool


@dataclass(frozen=True)
class SelectionMaterials:
    """起点对应已绑定目标和各读法的稳定引用。缺少声明与确认为空须区分。"""

    scope: Scope
    target: Target | QuantityTarget
    target_requires: tuple[DefinitionRef, ...] | None
    option_requires: Mapping[str, tuple[DefinitionRef, ...]]
    # 按种类和稳定引用查找，保留同一项的多份声明供核对冲突。
    definitions: Mapping[tuple[str, str], tuple[Definition, ...]]
    examples: tuple[SelectionExample, ...] = ()


@dataclass(frozen=True)
class LocalDefinition:
    """只向模型标明直接使用方及依赖的局部序号。共享规则只需给出一份说明。"""

    description: str
    for_target: bool
    for_choices: tuple[str, ...]
    requires: tuple[int, ...]


@dataclass(frozen=True)
class InputMeasurement:
    """运行端按同一视图、同一单位核算完整请求，输入上界含消息包装和候选声明。"""

    revision: str
    unit: str
    input_upper_bound: int
    available_input: int
    window: int
    reserved_output: int


@dataclass(frozen=True)
class SelectionRecord:
    """供运行端按版本复核选择依据，未发送时也能核对已验证的定义和出处。"""

    revision: str
    prompt_version: str
    result: Literal["ready", "trimmed", "incomplete", "stale", "budget_unknown", "over_budget"]
    checked: tuple[tuple[DefinitionRef, str], ...] = ()
    # 第一项对应完整输入，只有整组删例才有第二项。没有同版计量时保留空位。
    measurements: tuple[InputMeasurement | None, ...] = ()
