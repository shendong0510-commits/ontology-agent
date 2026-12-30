"""核准原话条件的位置和提议用途。结果只在本次访问内取用，不查定义或签发读取资格。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ontology_agent.domain.grounding import Mention

from .grounding import DefinitionSession
from .mention_proposals import MentionGrant, MentionInput, _request_mentions


@dataclass(frozen=True)
class ValueMention:
    """角色仅是提议。原话位置从零计，end 为片段后的第一个字符位置。"""

    role: str
    mention: Mention = field(repr=False)

    @property
    def end(self) -> int:
        return self.mention.start + len(self.mention.text)


@dataclass(frozen=True)
class ValueMentions:
    """checked 只说明整批片段在原话中成立，不能证明条件齐全或角色含义正确。"""

    reason: str
    _items: tuple[ValueMention, ...] = field(default=(), repr=False)
    _check: Callable[[ValueMentions], bool] | None = field(default=None, repr=False)

    def current(self) -> tuple[ValueMention, ...] | None:
        """每次取用均复核原件、任务、访问及许可。失效后不提供任何片段。"""
        return self._items if self._check and self._check(self) else None


async def propose_value_mentions(
    session: DefinitionSession, grant: MentionGrant, model: Callable[[MentionInput], Awaitable[object]],
) -> ValueMentions:
    """用一次提议核对所有条件。返回按原话排列的整批片段，不占首读。"""
    result = await _request_mentions(session, grant, model, values=True)
    if isinstance(result, str):
        return ValueMentions(result)
    mentions, roles, check = result
    # 先将用途与对应原词配对再排序。允许紧邻，拒绝嵌套或共用同一字符。
    items = [ValueMention(role, word) for role, word in zip(roles, mentions, strict=True)]
    items.sort(key=lambda item: item.mention.start)
    end = 0
    for item in items:
        word = item.mention
        if word.start < end or word.text.strip() != word.text:
            return ValueMentions("invalid_mention")
        end = item.end
    issued = ValueMentions("checked", tuple(items), lambda batch: batch is issued and not check())
    return issued
