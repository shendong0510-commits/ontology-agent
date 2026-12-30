"""定义单目标只读图的进度字段，业务事实仍由运行服务提供。"""

from typing import Literal, TypedDict


class Progress(TypedDict, total=False):
    """图中只传进度、视图版本和局部引用。恢复时重新从服务获取问题与可用证据。"""

    status: Literal["read", "continue", "clarify", "limited", "answered", "stale"]
    revision: str
    choice: str | None
    # 只记录本组应有的读法引用，防止接续时运行方同时漏掉旧尝试及其观察。
    expected_attempts: frozenset[str]
