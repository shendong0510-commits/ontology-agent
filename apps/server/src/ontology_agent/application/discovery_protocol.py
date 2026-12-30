"""按本轮名称表声明可提议的目标和探索范围。输入保留原问，每一轮独立编号。"""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

from ontology_agent.adapters.models import available
from ontology_agent.adapters.models.protocol import (
    ACTION_VERSIONS, DISCOVERY_OPERATIONS, ELIGIBLE_VERSIONS, V8,
    CandidateLimits, discovery_instruction, discovery_schema,
)

from .visible_mentions import _VisibleInput


@dataclass(frozen=True, slots=True, repr=False)
class DiscoveryInput(_VisibleInput):
    """一次派发的完整输入。轮次、来源和目录摘要仅留在本地，声明只给出本轮允许的选项。"""

    round_number: int
    can_expand: bool
    # 版号属于每个不可变实例，纳入核权、复制和相等比较。旧装配缺省仍签发第八版。
    prompt_version: str = V8
    # 第十三版只在首包签发，第十四版每次重新核对有增量的入口。它们进入严格声明，不拼进原话。
    expansion_options: tuple[str, ...] = ()
    feedback: str | None = None
    origin: bytes = b""
    catalog_fingerprint: bytes = b""
    # 仅供本地重建本轮菜单。None 沿用旧版拓扑，空元组表示目录核实后没有可比较的路线对。
    comparison_pairs: tuple[str, ...] | None = None
    # 第三十四版从当前表核准的筛选输出。空元组关闭筛选，普通判断仍可选择全部布尔输出。
    match_outputs: tuple[int, ...] | None = None
    # 第三十五版起按完整目录核准的有序量对。旧协议用 None，空元组保留单项读取。
    quantity_pairs: tuple[str, ...] | None = None

    def menu(self, names: list[dict]) -> available.Menu:
        """还原本次签发的选择。正常提交和纠正都不能用未筛选的拓扑重新解释原件。"""
        return available.derive(
            names, version=self.prompt_version, can_expand=self.can_expand, comparison_pairs=self.comparison_pairs,
            match_outputs=self.match_outputs, quantity_pairs=self.quantity_pairs,
        )

    @property
    def operations(self) -> tuple[str, ...]:
        """第十二版起按本张表提供操作。上一轮的名称和方向不延续到补表。"""
        if self.prompt_version in ACTION_VERSIONS:
            return self.menu(json.loads(self.question)["names"]).operations
        return DISCOVERY_OPERATIONS

    @property
    def instruction(self) -> str:
        """模型只看到本轮允许的固定指令和缺口类别。"""
        return discovery_instruction(
            self.can_expand, prompt_version=self.prompt_version, feedback=self.feedback, question=self.question,
            schema=self.checked_schema() if self.prompt_version in ELIGIBLE_VERSIONS else None,
        )

    def checked_schema(self) -> dict:
        """按本次表内的真实编号和许可限制输出。字节上限包括原问和整张名称表。"""
        return discovery_schema(
            self.question, max_mentions=self.max_mentions, candidates=CandidateLimits(self.max_candidates, self.count),
            round_number=self.round_number, can_expand=self.can_expand, prompt_version=self.prompt_version,
            expansion_options=self.expansion_options, feedback=self.feedback, comparison_pairs=self.comparison_pairs,
            match_outputs=self.match_outputs, quantity_pairs=self.quantity_pairs,
        )


def choice_bytes(choice: dict) -> bytes:
    """固定字段次序，保留每项原词、编号和数组顺序，供本地预览与回放逐轮核对。"""
    return json.dumps(choice, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


class _Issued(Protocol):
    """目录预览和核准原件只共享这些本地指纹字段。"""

    prompt_version: str
    question: str
    round_number: int
    origin: bytes
    catalog_fingerprint: bytes

    @property
    def instruction(self) -> str: ...

    def checked_schema(self) -> dict: ...


def prior_origin(packet: _Issued, choice: dict) -> bytes:
    """一份补表可能由不同选择得到。把上次声明、目录与真实选择一同绑定，不能换用另一条历史。"""
    data = dict(
        version=packet.prompt_version, question=packet.question, instruction=packet.instruction,
        schema=packet.checked_schema(), number=packet.round_number, choice=choice,
    )
    return sha256(packet.catalog_fingerprint + packet.origin + choice_bytes(data)).digest()
