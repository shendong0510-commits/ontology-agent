"""在单进程宿主中按本人当前许可组织只读历史。这里只关联登记，交互式读取另行复核指定父任务。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .run_creation import FirstQuestion, RunConflict, RunRequest, StoredRun, question_stage
from .run_reads import ReadUnavailable
from .workspace_scope import InvalidScope, ScopeGrant

if TYPE_CHECKING:
    from .property_workspace import _Store


WINDOW = 30
TITLE_LIMIT = 80


class WorkspaceDenied(Exception):
    """宿主原来核准的身份或应用范围不再有效，不能回显列表或工作台配置。"""


@dataclass(frozen=True, repr=False)
class WorkspaceCommand:
    """用户原话和会话引用分开登记。后者只供服务端定位，不能拼入问题。"""

    question: FirstQuestion
    session_id: str | None
    parent_run_id: str | None
    profile_id: str | None = None


def _title(texts: tuple[str, str | None]) -> str:
    """改写以已受理的新问法为准，折叠空白和控制符后按字符限长。"""
    text = texts[1] or texts[0]
    line = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(line.split())[:TITLE_LIMIT].rstrip()


@dataclass(frozen=True, repr=False)
class WorkspaceSessions:
    """启动时固定公开范围。所有外部核权都在登记锁外完成，不能在列表中触发业务复核。"""

    store: _Store
    context: dict[str, str]
    grant: ScopeGrant | None
    ontology_label: str | None

    def _current(self, bound: RunRequest) -> bool:
        scope = self.store.scope
        try:
            return (
                bound.service.store is self.store and bound.principal.can_read is True
                and (scope is None or scope.expected(bound.principal, self.context) == self.grant)
                and bound.current()
            )
        except OSError as exc:
            raise ReadUnavailable from exc

    def _parent(self, bound: RunRequest, session_id: str, run_id: str) -> StoredRun | None:
        """核对指定的那一轮。最近一轮不能代替父任务，展示原话的许可也不授予续问资格。"""
        parent = self.store.find(bound.principal, run_id)
        if (
            parent is not None and parent.delivered_to(bound.principal, session_id, run_id, self.context)
            and bound._reference(parent) is not None
        ):
            return parent
        return None

    def _receipt(self, bound: RunRequest, run: StoredRun, command: WorkspaceCommand) -> dict:
        """先按原登记复核读权，再比较完整命令。原键不受会话忙或新传父引用有效性的影响。"""
        session_id = run.access.owner.session_id if run.parent_run_id else None
        if run.parent_run_id and self._parent(bound, session_id, run.parent_run_id) is None:
            raise InvalidScope
        ref = bound._reference(run)
        if ref is None or run.original is None:
            raise InvalidScope
        profiles = self.store.profiles
        if profiles and not profiles.permits(bound.principal, run.profile):
            raise InvalidScope
        if WorkspaceCommand(run.original, session_id, run.parent_run_id, run.requested_profile_id) != command:
            raise RunConflict
        return ref

    def submit(self, bound: RunRequest, key: str, command: WorkspaceCommand) -> dict:
        """重发查原键，新命令按当前条件、父任务和会话在途状态重新登记。"""
        principal = bound.principal
        if principal.can_create is not True or not self._current(bound):
            raise InvalidScope
        prior = self.store.by_key(principal, key)
        if prior is not None:
            return self._receipt(bound, prior, command)
        if command.question.context != self.context or (command.parent_run_id is None) != (command.session_id is None):
            raise InvalidScope
        parent = None
        if command.parent_run_id is not None:
            parent = self._parent(bound, command.session_id, command.parent_run_id)
            if parent is None or not bound._visible(parent):
                raise InvalidScope
        if not self._current(bound):
            raise InvalidScope
        run = self.store.register(principal, key, command.question, self.grant, parent, command.profile_id)
        return self._receipt(bound, run, command)

    def metadata(self, bound: RunRequest, run: StoredRun) -> dict:
        """子任务独立可见。父任务失权时连同父引用一起隐藏，不影响本轮重新取得的事实。"""
        fields = {}
        if run.parent_run_id and self._parent(bound, run.access.owner.session_id, run.parent_run_id):
            fields["parentRunId"] = run.parent_run_id
        profiles = self.store.profiles
        if profiles and profiles.permits(bound.principal, run.profile):
            fields["profile"] = run.profile.public()
        return fields

    def _items(self, bound: RunRequest, rows, *, sessions: bool) -> list[dict]:
        """先核权再取窗口。标题与引用分别复核，不借上一轮的标题填补本轮缺失的文字。"""
        selected, seen = [], set()
        for run, created in rows:
            sid = run.access.owner.session_id
            if (sessions and sid in seen) or question_stage(run.status, run.version, run.last_event_id) is None:
                continue
            ref = bound._reference(run)
            if ref is None:
                continue
            if sessions:
                item = {"sessionId": sid, "latestRunId": ref["runId"], "updatedAt": created.isoformat()}
            else:
                item = {**ref, "readOnly": True, **self.metadata(bound, run)}
            texts = bound._questions(run) if bound.service.questions else None
            selected.append((run, item, texts))
            seen.add(sid)
            if len(selected) == WINDOW:
                break

        items = []
        for run, item, texts in selected:
            if texts and bound._questions(run) == texts and (title := _title(texts)):
                item["title"] = title
            if not sessions:
                current = self.metadata(bound, run)
                for key in ("parentRunId", "profile"):
                    if key in item and item[key] != current.get(key):
                        del item[key]
            if bound._visible(run):
                items.append(item)
        return items

    def listing(self, bound: RunRequest, session_id: str | None = None) -> dict | None:
        """返回前核对同一批登记。补答或新问题在核权时到达，按新位置重取一次。"""
        if not self._current(bound):
            raise WorkspaceDenied
        rows = self.store.recent(bound.principal, session_id)
        for _ in range(2):
            items = self._items(bound, rows, sessions=session_id is None)
            workspace = {}
            if session_id is None:
                if self.ontology_label:
                    workspace["ontologyLabel"] = self.ontology_label
                if self.store.profiles:
                    workspace.update(self.store.profiles.menu(bound.principal))
            if not self._current(bound):
                raise WorkspaceDenied
            latest = self.store.recent(bound.principal, session_id)
            if len(rows) == len(latest) and all(a[0] is b[0] for a, b in zip(rows, latest)):
                if session_id is not None:
                    return {"items": items} if items else None
                result = {"items": items}
                if workspace:
                    result["workspace"] = workspace
                return result
            rows = latest
        raise ReadUnavailable
