"""显式装配工作台的短期只读访问、模型授权与回放。导入本包不会连接任何服务。"""

from .connected_workspace import WorkspacePolicy, create_connected_workspace
from .model_dispatch import ModelDispatch, ModelRequest, RecordedProposal

__all__ = [
    "ModelDispatch", "ModelRequest", "RecordedProposal", "WorkspacePolicy", "create_connected_workspace",
]
