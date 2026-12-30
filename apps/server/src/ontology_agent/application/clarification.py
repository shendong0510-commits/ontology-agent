"""把本次语义歧义登记为一个待答项。等待只留值，补答在新访问核全解释后逐项收窄。"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from ontology_agent.agent.delivery.answer_generation import _local_ref as local_id
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.selection import DefinitionRef

from .grounding import DefinitionSession, InitialTask
from .semantic_roles import EventBatch, SemanticBinding, SemanticGrant, SemanticValue, _evaluate, _issue

if TYPE_CHECKING:
    from .event_delivery import DeliveryAccess
    from .published_event import PublishedEvent
    from .semantic_roles import Roles
    from .waiting_event import WaitingTask


@dataclass(frozen=True, repr=False)
class ChoiceKey:
    """受信方据此核准标签。同一关系的两个出发方向不能共用选择。"""

    role: str
    ref: DefinitionRef
    direction: str | None = None
    api_name: str | None = None


@dataclass(frozen=True, repr=False)
class QuestionGrant:
    """运行端每次按当前授权提供展示内容。输入修订、授权代次与命令版本各自核对。"""

    access: DeliveryAccess
    revision: str
    version: int
    prompts: Mapping[str, str]
    labels: Mapping[ChoiceKey, str]


type CurrentQuestion = Callable[[], QuestionGrant | None]


def _key(value: SemanticValue, role: str) -> ChoiceKey:
    if role == "link":
        return ChoiceKey(role, value.link, value.direction, value.api_name)
    return ChoiceKey(role, getattr(value, role))


def _next(values: tuple[SemanticValue, ...], selected: tuple[ChoiceKey, ...]) -> tuple[ChoiceKey, ...]:
    """在已选条件内先区分起点，再看终点和关系。弱匹配即使只剩一项也须确认。"""
    for role in ("start", "start_field", "target", "target_field", "link"):
        if any(key.role == role for key in selected) or getattr(values[0], role) is None:
            continue
        keys = tuple(dict.fromkeys(_key(v, role) for v in values))
        if len(keys) > 1 or any(role in v.weak for v in values):
            return keys
    return ()


def chosen_id(answer: dict, choices: Iterable[tuple[str, str]]) -> str | None:
    """受理和重核共用唯一选择规则。编号按原值，文字按规范化后的完整标签。"""
    by_id = answer.keys() == {"expectedVersion", "choiceId"}
    if not by_id and answer.keys() != {"expectedVersion", "text"}:
        return None
    word = answer["choiceId" if by_id else "text"]
    if type(word) is not str or not word.strip():
        return None
    expected = word if by_id else normalized(word)
    matches = [token for token, label in choices if (token if by_id else normalized(label)) == expected]
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True, repr=False)
class _Question:
    """仅服务端保存临时编号和含义的映射。不得用新顺序重新解释旧选项。"""

    identity: str
    prompt: str
    choices: tuple[tuple[str, ChoiceKey, str], ...]

    def approved(self, grant: QuestionGrant) -> bool:
        return grant.prompts.get(self.choices[0][1].role) == self.prompt and all(
            grant.labels.get(key) == label for _, key, label in self.choices
        )

    def choose(self, answer: dict) -> tuple[str, ChoiceKey] | None:
        """编号只认本题原值，文字只认规范化后与获准标签全等的唯一项。"""
        selected = chosen_id(answer, ((token, label) for token, _, label in self.choices))
        for token, key, _ in self.choices:
            if token == selected:
                return token, key
        return None


def _question(keys: tuple[ChoiceKey, ...], grant: QuestionGrant) -> _Question | None:
    """整题必须获准且选项能区分。不能删掉缺标签的项，或拿内部名称代填。"""
    prompt = grant.prompts.get(keys[0].role)
    labels = [grant.labels.get(key) for key in keys]
    if not _distinct(prompt, labels):
        return None
    choices = tuple((token_urlsafe(16), key, label) for key, label in zip(keys, labels, strict=True))
    return _Question(token_urlsafe(16), prompt, choices)


def _distinct(prompt: str, labels: list[str]) -> bool:
    """保存的标签和新核准的标签都要能在文字补答时唯一区分。"""
    return all(type(s) is str and normalized(s) for s in (prompt, *labels)) and (
        len(set(map(normalized, labels))) == len(labels)
    )


@dataclass(frozen=True, repr=False)
class _WaitingChoices:
    """等待时保留完整解释和原题链。这里的文字仅供重核，不携带展示许可。"""

    release: int
    zone: str | None
    trial: bool
    values: tuple[SemanticValue, ...]
    answers: tuple[tuple[_Question, str, ChoiceKey], ...]
    item: _Question

    def check(self, task: WaitingTask) -> None:
        """用原解释逐题收窄。新目录的候选顺序可以不同，不能按新顺序解释旧选项号。"""
        if len(self.answers) > task.version or len(self.answers) >= task.last_event_id:
            raise ValueError
        ids = {task.goal_id}
        values, selected = self.values, ()
        for item, token, choice in (*self.answers, (self.item, None, None)):
            # 无可查关系的类型一旦选定就应结束，不能再出现下一题。
            if not any(v.link for v in values):
                raise ValueError
            keys = _next(values, selected)
            if (
                not keys or len(item.choices) != len(keys)
                or {key for _, key, _ in item.choices} != set(keys)
                or not _distinct(item.prompt, [label for _, _, label in item.choices])
            ):
                raise ValueError
            for identity in (item.identity, *(key for key, _, _ in item.choices)):
                if not local_id(identity) or identity in ids:
                    raise ValueError
                ids.add(identity)
            if token is not None:
                if item.choose({"expectedVersion": task.version, "choiceId": token}) != (token, choice):
                    raise ValueError
                selected = (*selected, choice)
                values = tuple(v for v in values if _key(v, choice.role) == choice)


def _matches(task: InitialTask, grant: QuestionGrant) -> bool:
    """受信归属必须落到实际访问的应用、本体和任务。"""
    owner = grant.access.owner
    return (
        isinstance(task, InitialTask) and task.task_id == owner.run_id and task.revision == grant.revision
        and task.authorization == grant.access.authorization
        and task.access._application == owner.application and task.access._ontology == owner.ontology
        and all(isinstance(s, str) and s.strip() for s in (owner.user, owner.session_id, grant.access.revision))
    )


class Clarification:
    """运行端在原任务内唯一保存的短期登记。每次查看或补答都须传入实时核权入口。"""

    def __init__(self, session: DefinitionSession, binding: SemanticBinding, grant: QuestionGrant):
        # 只能从原提议登记，不接收外部构造的题项。补答中的临时核定不能另起一题。
        if (
            not session._proposal or not session.owns_binding(binding) or binding.reason != "clarify"
            or type(grant.version) is not int or not 0 <= grant.version <= 9007199254740991
            or not _matches(session.view, grant)
        ):
            raise ValueError("待答依据无效")
        keys = _next(tuple(o.value for o in binding.options), ())
        if not keys or not (item := _question(keys, grant)) or not session.owns_binding(binding):
            raise ValueError("缺少完整可展示的题项")
        self._access = grant.access
        self._revision = grant.revision
        self._version = grant.version
        self._text = session.view.question
        self._roles = binding.roles
        # 只保留已核提议的模式。新访问按原模式重算，不能由补答方另选检索规则。
        self._event = isinstance(session._proposal[0], EventBatch)
        self._trial = session.allow_trial
        self._release = session.access.release
        self._zone = session.access.time_zone
        self._values = tuple(o.value for o in binding.options)
        self._item: _Question | None = item
        self._answers: tuple[tuple[_Question, str, ChoiceKey], ...] = ()
        self._busy = False
        session.access.invalidate()

    def _snapshot(self, task: WaitingTask, roles: Roles) -> _WaitingChoices:
        """只从同一任务当前仍可接续的事件提议导出，不把预标角色改成模型提议。"""
        if (
            self._busy or self._item is None or self._event is not True or self._access != task.access
            or self._revision != task.revision or self._text != task.question or self._version != task.version
            or self._roles != roles
        ):
            raise ValueError
        return _WaitingChoices(self._release, self._zone, self._trial, self._values, self._answers, self._item)

    @classmethod
    def _restore(cls, task: WaitingTask, roles: Roles, saved: _WaitingChoices) -> Clarification:
        """只装入已检查的等待值。下一次答复仍须在新访问中重新签发。"""
        pending = cls.__new__(cls)
        pending._access, pending._revision, pending._version = task.access, task.revision, task.version
        pending._text, pending._roles, pending._event = task.question, roles, True
        pending._trial, pending._release, pending._zone = saved.trial, saved.release, saved.zone
        pending._values, pending._answers, pending._item = saved.values, saved.answers, saved.item
        pending._busy = False
        return pending

    @property
    def version(self) -> int:
        """只在成功接收一题后推进一次，由运行端与任务快照一同登记。"""
        return self._version

    def _allowed(self, item: _Question, grant: QuestionGrant | None) -> bool:
        return (
            grant is not None and grant.access == self._access and grant.revision == self._revision
            and type(grant.version) is int and grant.version == self._version and item is self._item
            and item.approved(grant) and all(old.approved(grant) for old, _, _ in self._answers)
        )

    def question(self, *, current: CurrentQuestion) -> dict | None:
        """只读投影。刷新沿用已登记编号，交付前再核对本题和全部标签的展示许可。"""
        item = self._item
        if not item or not self._allowed(item, current()):
            return None
        result = {
            "questionId": item.identity, "prompt": item.prompt,
            "choices": [{"choiceId": token, "label": label} for token, _, label in item.choices],
        }
        return result if self._allowed(item, current()) else None

    async def answer(
        self, session: DefinitionSession, grant: SemanticGrant, question_id: str, answer: dict, *,
        current: CurrentQuestion, check_scope: Callable[[], bool] | None = None,
        check_use: Callable[[], str | None] | None = None, _published: PublishedEvent | None = None,
    ) -> SemanticBinding:
        """由运行端提供新访问及本次角色许可。临时失败或取消时，原题仍可换访问重核。

        若只剩无边解释，本题仍算受理，清题后以缺证据结束。签发后任务、角色与用途仍须有效。
        调用方在等待下一题时退出连接上下文。
        """
        item = self._item
        if self._busy or not item or current is None:
            return SemanticBinding("stale")

        def permission() -> str | None:
            # 末题消费后 current 会清空。用途与出处仍须在补取详情、实例查询和登记时实时核准。
            if check_use is not None and (stop := check_use()):
                return stop
            # 补答只沿用旧题原词。等待目录或详情时也不接受新访问塞入另一份提议。
            if _published is not None and session._proposal is not None:
                return "stale"
            if current is None:
                return None
            live = current()
            if not self._allowed(item, live) or grant.allowed is not True:
                return "not_authorized"
            # 列目录也会等待。不能让此时被替换的角色成为后续详情核对的新基线。
            if (
                not _matches(session.view, live) or session.view.question != self._text
                or session.view is not grant.task or grant.roles != self._roles or session.allow_trial is not self._trial
            ):
                return "stale"
            return None

        # 先核权再核答复，避免通过不同的拒绝原因猜出失权后的标签。
        if stop := permission():
            return SemanticBinding(stop)
        if session.access.directory_id is not None or item.identity != question_id:
            return SemanticBinding("stale")
        if (
            type(answer) is not dict or type(answer.get("expectedVersion")) is not int
            or answer["expectedVersion"] != self._version or self._version >= 9007199254740991
            or not (choice := item.choose(answer))
        ):
            return SemanticBinding("invalid_choice")

        # 首个等待点前独占本题。失败时不推进命令版本，也不把上一次核过的子集当成全集。
        self._busy = True
        try:
            if stop := await session.open() or permission():
                return SemanticBinding(stop)
            if session.access.release != self._release or session.access.time_zone != self._zone:
                return SemanticBinding("stale")
            # 选项与版本通过后才用新目录核对查找条件。失配时尚未消费答复，也不再补取关系详情。
            if check_scope is not None and check_scope() is not True:
                return SemanticBinding("stale")
            result = await _evaluate(session, grant, permission, event=self._event)
            if not result.options:
                return result
            if frozenset(o.value for o in result.options) != frozenset(self._values):
                return SemanticBinding("stale")

            answers = (*self._answers, (item, *choice))
            selected = tuple(key for _, _, key in answers)
            options = tuple(
                o for o in result.options if all(_key(o.value, key.role) == key for key in selected)
            )
            if not options:
                return SemanticBinding("stale")
            # 用户已选定的类型若没有可查路径，就不再让用户确认其他弱项或关系。
            blocked = all(o.missing_link for o in options)
            keys = () if blocked else _next(tuple(o.value for o in options), selected)
            if blocked or keys:
                following = None
                if keys:
                    approval = current()
                    if not self._allowed(item, approval) or not (following := _question(keys, approval)):
                        return SemanticBinding("not_authorized")
                if not session.owns_binding(result):
                    return SemanticBinding("stale")
                session.access.invalidate()
                self._item = following
                outcome = SemanticBinding("no_match" if blocked else "clarify")
            else:
                if len(options) != 1:
                    return SemanticBinding("incomplete")
                source = ",".join(f"{q.identity}/{token}" for q, token, _ in answers)
                outcome = _issue(session, result, options[0], source)
                if outcome.reason != "bound":
                    return outcome
                if _published is not None:
                    # 签发后仍保留旧题的核权与版本。只有明确的业务缺口或真实额度拒绝才能带停因消费。
                    stop = await _published.prepare(outcome)
                    if stop and not _published.consumes(stop):
                        return SemanticBinding(stop)
                    if denial := outcome.check():
                        return SemanticBinding(denial)
                    if not session.owns_binding(outcome):
                        return SemanticBinding("stale")
                    if stop:
                        outcome = SemanticBinding(stop)
                current = None
                self._item = None
            self._answers = answers
            self._version += 1
            return outcome
        finally:
            self._busy = False


def begin_clarification(
    session: DefinitionSession, binding: SemanticBinding, *, current: CurrentQuestion,
) -> Clarification | None:
    """仅用原提议的未决原件登记一次。登记后作废本次访问，连接由调用方退出上下文释放。"""
    grant = current()
    if grant is None:
        return None
    try:
        return Clarification(session, binding, grant)
    except ValueError:
        return None
