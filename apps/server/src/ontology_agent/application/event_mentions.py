"""从一次受信的一步关联提议核实三处原文。只把两个类别交给原有语义绑定和澄清流程。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ontology_agent.domain.grounding import Mention

from .grounding import DefinitionSession, InitialTask
from .mention_proposals import MentionGrant, MentionInput, _request_mentions
from .semantic_roles import EventBatch, Roles, SemanticBinding, SemanticGrant, TypeRole, bind_semantics


@dataclass(repr=False)
class EventPurpose:
    """运行端核准本次一步关联的用途与出处。撤权或更换用途会同时作废两端和关系。"""

    task: InitialTask
    purpose: str
    source: str
    allowed: bool

    def check(self, task: InitialTask, purpose: str, source: str) -> str | None:
        """用当前许可重核固定的任务、用途和出处。检查随签发原件一直生效到实际读取。"""
        if self.task is not task:
            return "stale"
        if not all(type(s) is str and s.strip() for s in (self.purpose, self.source)):
            return "invalid_purpose"
        if self.purpose != purpose or self.source != source:
            return "stale"
        return None if self.allowed is True else "not_authorized"


@dataclass(frozen=True)
class EventMentions:
    """实例词只提供原文位置。首读仍要核实编号、范围和时点，待答时不能派发。"""

    binding: SemanticBinding
    instance: Mention | None = field(default=None, repr=False)

    @property
    def reason(self) -> str:
        return self.binding.reason


async def propose_event_mentions(
    session: DefinitionSession, grant: MentionGrant, purpose: EventPurpose,
    model: Callable[[MentionInput], Awaitable[object]],
) -> EventMentions:
    """先核准用途再提议，整批位置有效后才在本次完整目录核定两端。"""
    use, source = (purpose.purpose, purpose.source) if isinstance(purpose, EventPurpose) else (None, None)

    def event_check() -> str | None:
        # 与原词检索共用本会话的一次机会。用途无效时也不能再换入口重试。
        if not isinstance(purpose, EventPurpose):
            return "invalid_purpose"
        return purpose.check(grant.task, use, source)

    result = await _request_mentions(session, grant, model, event_check=event_check)
    if isinstance(result, str):
        return EventMentions(SemanticBinding(result))
    mentions, labels, check = result
    words = dict(zip(labels, mentions, strict=True))
    if len(words) != 3:
        return EventMentions(SemanticBinding("invalid_proposal"))
    # 角色顺序与提问顺序都可变。相邻片段可以紧贴，同一字符不能同时充当两个角色。
    ordered = sorted(mentions, key=lambda m: m.start)
    if any(a.start + len(a.text) > b.start for a, b in zip(ordered, ordered[1:])):
        return EventMentions(SemanticBinding("invalid_mention"))

    roles = Roles(use, source, start=TypeRole(words["subject"]), target=TypeRole(words["focus"]))
    batch = EventBatch(words["instance"], roles)
    session._proposal = batch, ("objectType",), check
    binding = await bind_semantics(session, batch, SemanticGrant(grant.task, roles, True))
    return EventMentions(binding, batch.instance if binding.reason in ("bound", "clarify") else None)
