"""单次原词提议的出域契约。运行端负责授权与扣次，模型端口只接触获准的问题和结构。"""

from typing import Protocol


class MentionInput(Protocol):
    """应用层提供原话与固定提示。使用独立的已核声明，协议转换不能改写原件。"""

    @property
    def question(self) -> str: ...

    @property
    def instruction(self) -> str: ...

    @property
    def prompt_version(self) -> str: ...

    def checked_schema(self) -> dict:
        """指令或原词声明无效时拒绝本次派发。"""
        ...


class ModelBudgetExceeded(Exception):
    """同步预留未通过。调用方不扣本次提议次数。"""
