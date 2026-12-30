"""保存一步关联的实际出发端与核准出处，供事件和明细核对请求及重入。"""

from dataclasses import dataclass
from typing import Literal

from .grounding import Mention
from .selection import DefinitionRef


@dataclass(frozen=True, repr=False)
class LinkBasis:
    """按值保留本次两端和关系的版本。原话限定和补答各有出处，唯一关系可两者皆无。"""

    start: DefinitionRef
    target: DefinitionRef
    link: DefinitionRef
    direction: Literal["forward", "reverse"]
    api_name: str
    detail_source: str
    mention: Mention | None
    choice_source: str | None
