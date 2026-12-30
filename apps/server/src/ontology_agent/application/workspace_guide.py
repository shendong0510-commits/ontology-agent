"""首问只登记引导种类。每次查看重新取得当前目录，绝不从业务断言或模型文本构造引导。"""

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from .event_delivery import DeliveryAccess
from .event_result import EventQuestion
from .grounding import InitialTask
from .read_guide import GuideKind, guide_kind, prepare_guide
from .run_reads import ReadUnavailable
from .workspace_scope import ScopeGrant

if TYPE_CHECKING:
    from .property_workspace import PropertyVisit
    from .run_creation import RunCreation, StoredRun

# 登记时还没有连接。查看时同时核准正在使用的目录版本、时区和可见种类。
type GuidePolicy = Callable[[DeliveryAccess, EventQuestion, ScopeGrant | None, PropertyVisit | None], bool]


@dataclass(frozen=True, repr=False)
class GuideReport:
    """沿用已受理的时点和范围。没有目录名、业务来源或历史正文。"""

    access: DeliveryAccess
    kind: GuideKind
    as_of: str
    scope: ScopeGrant | None
    reason: ClassVar[str] = "delivered"


@dataclass(frozen=True, repr=False)
class GuideReview:
    """使用与原提问相同的宿主策略和短期只读访问，无权启动模型或派发业务查询。"""

    permitted: GuidePolicy
    visit: Callable[[DeliveryAccess, EventQuestion], AbstractAsyncContextManager[PropertyVisit]]

    def read(
        self, run: StoredRun, ref: dict, service: RunCreation, current: Callable[[], bool], label: str | None,
    ) -> dict | None:
        """仅接纳完整且独立的首问。旧授权失效或查看途中换权时撤下整段。"""
        report, original = run.guide, run.original
        if (
            original is None or type(report) is not GuideReport or type(report.kind) is not GuideKind
            or guide_kind(original.question) is not report.kind
            or original.context.get("asOf", report.as_of) != report.as_of
        ):
            raise ReadUnavailable
        question = EventQuestion(original.question, original.context.copy(), report.as_of)

        def allowed(visit: PropertyVisit | None = None) -> bool:
            return (
                current() and self.permitted(run.access, question, report.scope, visit) is True
                and question.context == original.context
            )

        async def render() -> str:
            if not allowed():
                raise PermissionError
            async with self.visit(run.access, question) as visit:
                session, grant = visit.session, visit.grant
                task, scope, access = session.view, report.scope, run.access

                def bound() -> bool:
                    # 目录读取和退出委托都可能让出控制。不能串用另一个任务或更宽的访问范围。
                    return (
                        allowed(visit) and session is visit.session and grant is visit.grant
                        and isinstance(task, InitialTask) and session.view is task and grant.task is task
                        and task.task_id == access.owner.run_id and task.authorization == access.authorization
                        and task.question == question.question and task.revision == "r1" and grant.allow_question is True
                        and task.access is session.access and task.access.data_snapshot is None
                        and task.access._application == access.owner.application
                        and task.access._ontology == access.owner.ontology
                        and (scope is None or (
                            scope.context == question.context and scope.same_terms(visit.intent)
                            and scope.terms.review_cutoff == visit.review_cutoff
                        ))
                    )

                if not bound():
                    raise PermissionError
                compose = await prepare_guide(report.kind, visit, access, service, scope, bound, label)
            if not bound():
                raise PermissionError
            # 异步退出也可能发生单项缩权，逐项核准后才填入名称。
            return compose()

        try:
            text = asyncio.run(render())
        except PermissionError:
            return None
        except (Exception, asyncio.CancelledError) as exc:
            raise ReadUnavailable from exc
        return {
            **ref, "endReason": report.reason, "readOnly": True, "goals": [], "claims": [],
            "guide": {"kind": report.kind.value, "text": text},
        }
