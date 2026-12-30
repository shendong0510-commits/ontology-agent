"""在受信运行端交接建图前的待答事件。只恢复原问题和业务值，不恢复旧访问或许可。"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, TypeAdapter, WrapSerializer

from ontology_agent.adapters.platform.query import _value
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.grounding import bind_time
from ontology_agent.agent.grounding.ontology_retrieval import focus_overlaps, usable, valid_mention
from ontology_agent.domain.event_window import event_instant, valid_plant_scope, valid_review
from ontology_agent.domain.temporal import ClockProposal, TimeField, TimeSpec

from .clarification import QuestionGrant, _WaitingChoices
from .event_delivery import CurrentAccess, DeliveryAccess, SourceCheck, SourceReview
from .event_run import EventRun, _Conditions, _MAX_POSITION
from .published_event import IntentConditions
from .record_format import DATA_ERRORS, decode, local_id, seal
from .semantic_roles import Roles


@dataclass(frozen=True, repr=False)
class WaitingTask:
    """运行端从任务登记独立取得的预期值。revision 是原问修订，授权代次在 access 中。"""

    access: DeliveryAccess
    question: str
    revision: str
    goal_id: str
    version: int
    last_event_id: int


# 与 range_conditions 的纯值一一对应。只记录声明的字段及版本，不构造目录引用。
type _Ref = tuple[str, str, str]
type _Term = tuple[str, _Ref, str | int, str]
type _Range = tuple[
    _Ref, _Ref, str, str, tuple[str, ...], tuple[_Term, ...],
    tuple[tuple[str, ...], str] | None, tuple[str, str, str, int, str, str] | None,
]


def _ordered(choices, serialize):
    """跨进程时集合的迭代顺序会改变。只排序无序依据，保留原题、选项和已答顺序。"""
    data = serialize(choices)
    for value in data["values"]:
        for definition in value["definitions"]:
            definition[3].sort()
        for field in ("weak", "definitions", "overlaps", "opposite_ends"):
            value[field].sort(key=lambda row: json.dumps(row, sort_keys=True))
    return data


_Choices = Annotated[_WaitingChoices, WrapSerializer(_ordered, when_used="json")]


@dataclass(frozen=True, repr=False)
class _Waiting:
    """版本 1 保存预填计划和已核范围，保持原格式与原核验。"""

    version: Literal[1]
    task: WaitingTask
    roles: Roles
    conditions: _Conditions
    scope: _Range | None
    choices: _Choices


@dataclass(frozen=True, repr=False)
class _WaitingIntent:
    """版本 2 在解释唯一前没有字段计划或范围原件。只交接纯值条件与原有题链。"""

    version: Literal[2]
    task: WaitingTask
    roles: Roles
    conditions: IntentConditions
    choices: _Choices


# 只按版本选一次结构。错误版本不能通过省略字段、补空范围或尝试另一种解码来恢复。
_FORMAT = TypeAdapter(Annotated[_Waiting | _WaitingIntent, Field(discriminator="version")])
_INVALID = "待答事件底稿无效"


def _check_scope(saved: _Waiting) -> None:
    """按声明类型核对原值。目录身份、可筛选性和权限仍由答复时的新访问核验。"""
    plan = saved.conditions
    observed = event_instant(plan.as_of)
    window = plan.start, plan.end, plan.actual, plan.grain, plan.rule.source, plan.rule.version
    if (
        not observed or not valid_review(plan.review_cutoff, observed) or not valid_plant_scope(plan.plant_scope)
        or not all(s.strip() for s in window) or plan.ranged != (saved.scope is not None) or plan.ranged == plan.covered
    ):
        raise ValueError
    if saved.scope is None:
        if plan.review_cutoff or plan.plant_scope:
            raise ValueError
        return

    owner, identifier, separator, source, kinds, terms, partitions, clock = saved.scope
    fields = [identifier, *(field for _, field, _, _ in terms)]
    if (
        plan.by is not None or owner[0] != "objectType" or not all(s.strip() for s in (*owner, separator, source))
        or not terms or len(set(fields)) != len(fields) or len(kinds) != len(fields)
        or kinds[0] != "string" or kinds[1] not in ("date", "timestamp")
        or len({term[0] for term in terms}) != len(terms)
    ):
        raise ValueError
    for ref_kind, name, version in fields:
        parent, _, local = name.partition(".")
        if ref_kind != "property" or parent != owner[1] or not local.strip() or "." in local or not version.strip():
            raise ValueError
    if any(kind not in ("string", "integer") for kind in kinds[2:]):
        raise ValueError
    # 时间戳列在声明中同样保留业务日，首读才依据目录时区展开为两个端点。
    for kind, (role, _, value, origin) in zip(("date", *kinds[2:]), terms, strict=True):
        if not role.strip() or not origin.strip() or _value(kind, value) is None:
            raise ValueError
    if partitions:
        plants, origin = partitions
        if not plants or not origin.strip() or not all(s.strip() for s in plants):
            raise ValueError
    if scope := plan.plant_scope:
        if (
            not partitions or partitions[0] != (scope.plant,)
            or not any(key == scope.condition_role and value == scope.plant for key, _, value, _ in terms[1:])
        ):
            raise ValueError
    if clock:
        revision, purpose, source, start, text, attribute = clock
        zone = saved.choices.zone
        if (
            not zone or kinds[1] != "timestamp" or revision != saved.task.revision
            or not purpose.strip() or not source.strip() or attribute != terms[0][1][1].partition(".")[2]
        ):
            raise ValueError
        spec = TimeSpec((TimeField(owner[1], attribute, source),), ClockProposal(start, text, attribute), zone)
        bound = bind_time(saved.task.question, owner[1], plan.as_of, spec)
        if not bound.condition or bound.condition.value.date().isoformat() != terms[0][2]:
            raise ValueError


def _check_roles(saved: _Waiting | _WaitingIntent) -> None:
    """按原话复核三处定位。无边选项也须保有两端定义和当时核实的反向依据。"""
    roles, choices = saved.roles, saved.choices
    if (
        not roles.purpose.strip() or not roles.source.strip() or roles.departure is not None
        or not roles.start or not roles.target or roles.start.kind != "type" or roles.target.kind != "type"
    ):
        raise ValueError
    words = (roles.start.mention, saved.conditions.word, roles.target.mention)
    ordered = sorted(words, key=lambda word: word.start)
    if (
        any(w.expansions or not valid_mention(saved.task.question, w) for w in words)
        or any(a.start + len(a.text) > b.start for a, b in zip(ordered, ordered[1:]))
    ):
        raise ValueError

    pairs = {}
    definitions = {}
    for value in choices.values:
        if (
            not value.target or value.start.kind != "objectType" or value.target.kind != "objectType"
            or value.start_field or value.target_field or not value.weak <= {"start", "target"}
        ):
            raise ValueError
        refs = {value.start, value.target}
        if value.link:
            if (
                value.link.kind != "linkType" or value.direction not in ("forward", "reverse")
                or not value.api_name or not value.api_name.strip() or value.opposite_ends
            ):
                raise ValueError
            refs.add(value.link)
        elif any(s is not None for s in (value.direction, value.api_name, value.end_name)):
            raise ValueError
        for ref, direction, api, _ in value.opposite_ends:
            if ref.kind != "linkType" or direction not in ("forward", "reverse") or not api.strip():
                raise ValueError
            refs.add(ref)
        if len(refs) != len(value.definitions):
            raise ValueError
        for ref, name, status, aliases in value.definitions:
            declared = (ref.version, name, status, aliases)
            if (
                ref not in refs or not ref.ref.strip() or not ref.version.strip() or not name.strip()
                or not usable(status, choices.trial)
                or definitions.setdefault((ref.kind, ref.ref), declared) != declared
            ):
                raise ValueError
        if value.overlaps:
            _, name, _, aliases = definitions[value.target.kind, value.target.ref]
            hits = focus_overlaps(roles.target.mention, [(value.target, {"name": name, "aliases": aliases})])
            if "target" not in value.weak or isinstance(hits, str) or hits.get(value.target) != value.overlaps:
                raise ValueError
        # G20 对每一对类型必须保留可查关系或唯一的无边解释，二者不能同时成立。
        links = pairs.setdefault((value.start, value.target), set())
        edge = (value.link, value.direction) if value.link else None
        if edge in links or None in links or edge is None and links:
            raise ValueError
        links.add(edge)
    if len(pairs) != len({a for a, _ in pairs}) * len({b for _, b in pairs}):
        raise ValueError


def _decode(record: dict | str, expected: WaitingTask) -> _Waiting | _WaitingIntent:
    """先核实独立预期，再按原语义复核每次选择。不根据底稿推断任务或允许执行的身份。"""
    saved = decode(record, _FORMAT)
    task, choices = saved.task, saved.choices
    owner = task.access.owner
    if (
        not same_record(task, expected) or not all(map(local_id, (owner.run_id, owner.session_id, task.goal_id)))
        or not all(s.strip() for s in (
            *vars(owner).values(), task.access.authorization, task.access.revision, task.question, task.revision,
        ))
        or not 0 <= task.version < _MAX_POSITION or not 0 < task.last_event_id < _MAX_POSITION
        or choices.release < 0 or choices.zone is not None and not choices.zone.strip()
    ):
        raise ValueError
    if saved.version == 1:
        _check_scope(saved)
    else:
        # 原词提议只接受有有效时区的目录。即使显式指定了日期，也不能接手不可能签发的时区。
        terms = saved.conditions.terms
        if not choices.zone or terms.business_date(choices.zone) != saved.conditions.business_date:
            raise ValueError
        if not terms.today:
            ZoneInfo(choices.zone)
    _check_roles(saved)
    choices.check(task)
    return saved


def export_waiting_event(run: EventRun, *, expected: WaitingTask) -> dict:
    """在原任务的推进锁内导出待答。忙碌、已结束或归属不符抛出 ValueError，授权服务故障向上传递。"""
    try:
        if (
            type(run) is not EventRun or type(expected) is not WaitingTask
            or type(expected.access) is not DeliveryAccess
        ):
            raise ValueError
        with run._waiting(expected) as (roles, conditions, scope, choices):
            if type(conditions) is IntentConditions:
                if scope is not None:
                    raise ValueError
                saved = _WaitingIntent(2, expected, roles, conditions, choices)
            else:
                saved = _Waiting(1, expected, roles, conditions, scope, choices)
            record = seal(_FORMAT.dump_python(saved, mode="json", warnings="error"))
            if not same_record(saved, _decode(record, expected)):
                raise ValueError
            return record
    except DATA_ERRORS:
        raise ValueError(_INVALID) from None


def restore_waiting_event(
    record: dict | str, *, expected: WaitingTask, current: CurrentAccess,
    review: Callable[[SourceCheck], SourceReview | None], display: Callable[[int], QuestionGrant | None],
) -> EventRun:
    """在单个受信持有者内恢复当前一题。版本 2 接手时先核任务授权，查看与推进仍独立核权。"""
    try:
        if not all(map(callable, (current, review, display))):
            raise ValueError
        saved = _decode(record, expected)
        if saved.version == 2 and current() != saved.task.access:
            raise ValueError
        return EventRun._resume(saved, current=current, review=review, display=display)
    except DATA_ERRORS:
        raise ValueError(_INVALID) from None
