"""受信部署逐项核准只读模型组合。公开标签、实际请求名与当前授权各有独立来源。"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from .run_creation import RunPrincipal
from .workspace_scope import InvalidScope


EFFORT_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceProfile:
    """同一 Responses 服务上的一项已核准组合。实际模型名只供服务端组包、校验和核账。"""

    profile_id: str
    model: str
    effort: str
    requested_model: str

    def __post_init__(self) -> None:
        if (
            not all(type(v) is str for v in (self.profile_id, self.model, self.effort, self.requested_model))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.profile_id)
            or not 1 <= len(self.model) <= 80 or self.model != self.model.strip() or not self.model.isprintable()
            or "://" in self.model or not re.fullmatch(EFFORT_PATTERN, self.effort)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", self.requested_model)
        ):
            raise ValueError("只读模型组合无效")

    def public(self) -> dict[str, str]:
        """列表和历史只展示已选的公开组合。是否发出、实际版本和用量另查本次传输记录。"""
        return {"profileId": self.profile_id, "model": self.model, "effort": self.effort}


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceProfiles:
    """启动时固定候选和唯一默认项。allow 在登记锁外复核当前主体对具体组合的许可。"""

    items: tuple[WorkspaceProfile, ...]
    default_profile_id: str
    allow: Callable[[RunPrincipal, WorkspaceProfile], bool]

    def __post_init__(self) -> None:
        if (
            type(self.items) is not tuple or not all(type(p) is WorkspaceProfile for p in self.items)
            or type(self.default_profile_id) is not str or not callable(self.allow)
            or self.default_profile_id not in {p.profile_id for p in self.items}
            or len({p.profile_id for p in self.items}) != len(self.items)
            or len({(p.model, p.effort) for p in self.items}) != len(self.items)
        ):
            raise ValueError("只读模型组合须唯一且包含默认项")

    def permits(self, principal: RunPrincipal, profile: WorkspaceProfile | None) -> bool:
        """只认可本次装配的原件。撤权或核权异常均不能借同名组合继续发包。"""
        try:
            return any(p is profile for p in self.items) and self.allow(principal, profile) is True
        except Exception:
            return False

    def bind(self, principal: RunPrincipal, profile_id: str | None) -> WorkspaceProfile:
        """仅省略标识时取默认项。明确选择失效后不能改选。"""
        wanted = self.default_profile_id if profile_id is None else profile_id
        profile = next((p for p in self.items if p.profile_id == wanted), None)
        if not self.permits(principal, profile):
            raise InvalidScope
        return profile

    def menu(self, principal: RunPrincipal) -> dict:
        """默认项失权时撤下整个选择器，保留会话列表，不能把其余组合提升为默认。"""
        allowed = [p for p in self.items if self.permits(principal, p)]
        if not any(p.profile_id == self.default_profile_id for p in allowed):
            return {}
        return {"profiles": [p.public() for p in allowed], "defaultProfileId": self.default_profile_id}
