"""装配可启动的服务。只公开已实现的路由，避免把设计稿当作上线能力。"""

from typing import TYPE_CHECKING, Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from ontology_agent.application.action_session import ControlledActions
    from ontology_agent.application.run_creation import RunCreation
    from ontology_agent.application.run_reads import RunReads
    from ontology_agent.application.workspace_sessions import WorkspaceSessions


class Health(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ok"]


def create_app(
    *, reads: RunReads | None = None, creation: RunCreation | None = None, actions: ControlledActions | None = None,
) -> FastAPI:
    """默认只检查进程存活。两个受控入口的身份边界不同，不共用同一路径。"""
    return _create_app(reads=reads, creation=creation, actions=actions)


def _create_app(
    *, reads: RunReads | None = None, creation: RunCreation | None = None, actions: ControlledActions | None = None,
    sessions: WorkspaceSessions | None = None,
) -> FastAPI:
    """只有同源宿主在完成身份、应用条件和内存登记核对后才装配会话。"""
    if reads is not None and creation is not None:
        raise ValueError("首问受理和预绑定任务读取需分别装配")
    if actions is not None and creation is None:
        raise ValueError("行动入口必须绑定同一首问服务")
    service = FastAPI(
        title="Ontology Agent API",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        # 受控路径不能借自动跳转在 Location 中回显未核准的编号和查询。
        redirect_slashes=reads is None and creation is None,
    )

    @service.get("/api/v1/health", operation_id="getServiceHealth")
    async def health() -> Health:
        """只报告进程存活，依赖是否可用需要单独核对。"""
        return Health(status="ok")

    if reads is not None or creation is not None:
        from .reads import install_errors

        install_errors(service)
    if reads is not None:
        from .reads import mount_reads

        mount_reads(service, reads)
    if creation is not None:
        from .run_creation import mount_creation

        mount_creation(service, creation, sessions=sessions)
        if actions is not None:
            from .actions import mount_actions

            mount_actions(service, creation, actions)
    return service


app = create_app()
