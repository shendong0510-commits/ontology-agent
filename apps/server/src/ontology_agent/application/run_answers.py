"""受理当前一题的唯一补答。查证原键只核任务权限，采用新答复还要恢复并核准整题。"""

from dataclasses import dataclass
from typing import Protocol

from .clarification import chosen_id
from .run_creation import RunConflict, RunPrincipal, RunRequest, StoredRun
from .run_reads import ReadUnavailable


class AnswerStore(Protocol):
    """每次查询都一起读取原键和当前任务，不能用旧快照拼接刚提交的命令。"""

    def lookup(
        self, principal: RunPrincipal, run_id: str, question_id: str, key: str,
    ) -> tuple[StoredRun, dict | None] | None:
        """只在原主体下查证。未使用过该键时第二项为空。"""
        ...

    def receive(
        self, expected: StoredRun, question_id: str, key: str, answer: dict,
    ) -> tuple[StoredRun, dict | None] | None:
        """在锁内复核原题。返回最新任务及该键最终保存的参数，异键竞争失败时参数为空。"""
        ...


class InvalidChoice(Exception):
    """答复未选中唯一选项，或没有给出有效的新原话。"""


class QuestionConflict(Exception):
    """原题已推进，或其他命令已先收到答复。刷新任务才能判断当前是否还有待答项。"""


@dataclass(frozen=True, repr=False)
class AnswerRequest:
    """先确认操作和任务许可，随后才解析正文。提交后重新检查当前可见性。"""

    bound: RunRequest
    run: StoredRun
    question_id: str
    key: str
    original: dict | None

    @classmethod
    def open(cls, bound: RunRequest, run_id: str, question_id: str, key: str) -> AnswerRequest | None:
        store = bound.service.answers
        if store is None or bound.principal.can_answer is not True:
            return None
        try:
            found = store.lookup(bound.principal, run_id, question_id, key)
            if found is None or found[0].access.owner.run_id != run_id or bound._reference(found[0]) is None:
                return None
            return cls(bound, found[0], question_id, key, found[1])
        except OSError as exc:
            raise ReadUnavailable from exc

    def submit(self, answer: dict) -> dict | None:
        """先按完整原文和版本查重。只有新键要核对题号、版本以及临时选项。"""
        run, original = self.run, self.original
        try:
            if not self.bound._visible(run):
                return None
            if original is None:
                if run.status != "waiting_input":
                    raise QuestionConflict
                snapshot = self.bound._waiting(run)
                if snapshot is None:
                    return None
                pending = snapshot["pending"]
                if pending["questionId"] != self.question_id or run.version != answer["expectedVersion"]:
                    raise QuestionConflict
                # 只允许已登记的改写题接收完整新原话。选择题的文字仍须唯一命中原标签。
                if run.restatement is not None:
                    valid = run.restatement.accepts(answer) is not None
                else:
                    valid = chosen_id(answer, ((c["choiceId"], c["label"]) for c in pending["choices"])) is not None
                if not valid:
                    raise InvalidChoice
                found = self.bound.service.answers.receive(run, self.question_id, self.key, answer)
                if found is None or found[0].access.owner != run.access.owner:
                    return None
                run, original = found
            ref = self.bound._reference(run)
            if ref is None:
                return None
            if original is None:
                raise QuestionConflict
            if original != answer:
                raise RunConflict
            return ref
        except OSError as exc:
            raise ReadUnavailable from exc
