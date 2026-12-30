"""逐键属性取证的单轮视图。每项读法对应一个独立缺口，稳定引用与真实参数留在服务端。"""

from dataclasses import dataclass

from .selection import DefinitionRef, LocalDefinition


@dataclass(frozen=True, repr=False)
class PropertyOption:
    """应用核准了类别、主键和属性，证明原值仍须等平台回执。"""

    ref: str
    description: str
    definition: str
    checked: tuple[tuple[DefinitionRef, str], ...]


@dataclass(frozen=True, repr=False)
class PropertyInput:
    """只公开本轮备选、必要语义与已核状态。已读对象的原值不参与另一项的取证排序。"""

    prompt_version: str
    instruction: str
    question: str
    as_of: str
    choices: tuple[tuple[str, str], ...]
    definitions: tuple[LocalDefinition, ...]
    verified: tuple[str, ...]
    gaps: tuple[str, ...]
    reads_left: int
    requests_left: int


@dataclass(frozen=True)
class PropertyRequest:
    """按视图修订和签名交还一次引用。模型不能指定对象、筛选或投影。"""

    revision: str
    option_ref: str
    signature: str


@dataclass(frozen=True, repr=False)
class PropertyView:
    """一次任务的已核进展。首个有效数据页前没有清单，不能先编一个版本参与核验。"""

    revision: str
    question: str
    as_of: str
    snapshot: str | None
    signature: str | None
    reads_left: int
    requests_left: int
    attempted: frozenset[str]
    options: tuple[PropertyOption, ...]
    verified: tuple[str, ...]
    gaps: tuple[str, ...]
    stop: str | None

    def resolve(self, ref: str) -> PropertyRequest | None:
        """直接取证和选路后都只从当前尚未试过的合法集合中恢复。"""
        if self.stop or not self.signature or ref in self.attempted or not any(o.ref == ref for o in self.options):
            return None
        return PropertyRequest(self.revision, ref, self.signature)
