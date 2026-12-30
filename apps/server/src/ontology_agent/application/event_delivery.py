"""保存只读图登记的事件原件。快照和详情各自复核当前归属、字段与历史资料。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from secrets import token_urlsafe
from typing import Literal

from ontology_agent.adapters.platform import (
    CatalogRef, DefinitionDetail, LookupPage, ObjectPage, ObjectResult, ObjectType, QueryPage,
)
from ontology_agent.adapters.platform._objects import key_type, key_value
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.query import _link, _projection
from ontology_agent.agent.delivery import EventStatement, present_event, present_event_evidence, same_record
from ontology_agent.agent.delivery.answer_generation import _local_ref as local_id
from ontology_agent.domain.entities import RowMatch
from ontology_agent.domain.event_window import EventClaim, EventPlantScope, EventTarget, event_instant
from ontology_agent.domain.grounding import Mention

from .first_lookup import LookupInput, Prerequisite
from .linked_event import LinkedEventRun, _gap
from .range_delivery import RangeOriginal, capture_range
from .range_lookup import RangeInput


@dataclass(frozen=True, repr=False)
class DeliveryOwner:
    """由运行服务绑定的任务所有者。会话和用户身份不能从问题或详情参数推断。"""

    user: str
    application: str
    ontology: str
    session_id: str
    run_id: str


@dataclass(frozen=True, repr=False)
class DeliveryAccess:
    """每次授权变动均须更换 revision。authorization 指向运行端的授权范围。"""

    owner: DeliveryOwner
    authorization: str
    revision: str


type KeyKind = Literal["string", "integer"]


@dataclass(frozen=True, repr=False)
class EventOriginal:
    """原始查找条件和两组完整页。关联请求、起止键、范围与规则沿 claim.observation 查回。"""

    claim: EventClaim
    word: Mention
    by: str | None
    constraints: tuple[Prerequisite, ...]
    definitions: tuple[CatalogRef, ...]
    lookup: ObjectResult
    linked: ObjectResult
    key_kinds: tuple[KeyKind, KeyKind]
    range_lookup: RangeOriginal | None = None
    # 整数前提允许按十进制文本发出。原请求值和回显都不能代替主键的实际声明。
    prerequisite_kinds: tuple[KeyKind, ...] = ()

    def definition_groups(self) -> tuple[tuple[CatalogRef, ...], tuple[CatalogRef, ...]]:
        """末七项是关联的起点键、关系、终点类型和键、三列时间。首读的前提与选列数量可变。"""
        return self.definitions[:-7], self.definitions[-7:]


type Permissions = frozenset[tuple[str, str]]
type CurrentAccess = Callable[[], DeliveryAccess | None]


@dataclass(frozen=True, eq=False, repr=False)
class SourceCheck:
    """一次复核只认这一份请求。原件副本供受信核权方查证，不能进入对外 JSON。"""

    access: DeliveryAccess
    original: EventOriginal
    kind: Literal["lookup", "linked", "rule"]
    required: Permissions


@dataclass(frozen=True, repr=False)
class SourceReview:
    """受信复核方逐项提供当前可读范围、原件状态和可用的显示名。无权确认存在时返回 None。"""

    check: SourceCheck
    allowed: Permissions
    state: Literal["verified", "changed", "unavailable", "unverifiable"]
    label: str | None = None
    plant_scope: EventPlantScope | None = None
    row_plants: dict[str, tuple[str, ...]] | None = None

    def covers_event(self, target: EventTarget) -> bool:
        """单厂事件须另交当前实际行权。允许列表包含原厂，不能排除扩权后多出候选。"""
        scope = target.plant_scope
        if scope is None or self.check.kind == "rule":
            return True
        expected = {target.object_type: (scope.plant,)}
        if self.check.kind == "linked":
            expected[target.link.target_type] = (scope.plant,)
        return same_record(self.plant_scope, scope) and same_record(self.row_plants, expected)


@dataclass(frozen=True, repr=False)
class _Entry:
    original: EventOriginal
    requirements: tuple[Permissions, Permissions, Permissions]
    refs: tuple[str, str, str]


def _page_scope(page: ObjectPage, types: set[str], *, allow_bridge: bool) -> tuple[dict, dict] | None:
    """每个参与类型只能有一份行范围和水位。直查不能借用另一类型的全域覆盖。"""
    if (
        any(not isinstance(group, tuple) or not all(isinstance(item, dict) for item in group)
            for group in (page.row_scope, page.withheld, page.freshness, page.items, page.issues))
        or any(not isinstance(s.get("objectType"), str) or not s["objectType"].strip()
               for s in (*page.row_scope, *page.withheld, *page.freshness))
        or any(not isinstance(s.get("property"), str) or not s["property"].strip() for s in page.withheld)
    ):
        return None
    for s in page.row_scope:
        if s.get("rows") == "plants":
            plants = s.get("plants")
            if not isinstance(plants, list) or not plants or not all(isinstance(p, str) and p.strip() for p in plants):
                return None
        elif s.get("rows") != "all" or "plants" in s:
            return None
    rows = {s["objectType"]: s for s in page.row_scope}
    hidden = {(s["objectType"], s["property"]): s for s in page.withheld}
    extra = rows.keys() - types
    if (
        len(rows) != len(page.row_scope) or not types <= rows.keys() or len(extra) > 1 or (extra and not allow_bridge)
        or len(page.freshness) != len(rows) or rows.keys() != {s["objectType"] for s in page.freshness}
        or len(hidden) != len(page.withheld) or any(t not in rows for t, _ in hidden)
    ):
        return None
    return rows, hidden


def _valid_pages(
    result: ObjectResult | None, target: EventTarget, number: int, receipt: str, version: str,
    required: Permissions, *, kind: Literal["exact", "range", "linked"], allow_bridge: bool = False,
) -> bool:
    """各组独立核对回执、范围和水位。只有精确查找和单事件关联要求整组恰好一行。"""
    through = event_instant(target.as_of)
    if (
        (kind == "exact" and (target.review_cutoff is not None or target.plant_scope is not None))
        or not result or result.stop is not None or result.stopped_page is not None or result.retryable is not None
        or not isinstance(result.pages, tuple) or not result.pages or not isinstance(result.request_ids, tuple)
        or not receipt or result.receipt != receipt or not version or through is None
        or any(not isinstance(r, str) or not r.strip() for r in result.request_ids)
        or len(result.pages) != len(result.request_ids) or len(set(result.request_ids)) != len(result.pages)
        or type(number) is not int or not 1 <= number <= len(result.pages)
    ):
        return False
    end = target.link.target_type if kind == "linked" else None
    required_types = {owner for owner, _ in required}
    scope = None
    for i, page in enumerate(result.pages, 1):
        if (
            type(page) is not (LookupPage if kind == "exact" else QueryPage)
            or type(page.page) is not int or page.page != i or page.receipt != receipt
            or page.request_id != result.request_ids[i - 1] or page.data_version != version
            or type(page.release) is not int or str(page.release) != target.scope.release
            or page.data_snapshot != target.scope.snapshot
        ):
            return False
        current = _page_scope(page, required_types, allow_bridge=allow_bridge)
        if current is None or (scope is not None and not same_record(scope, current)):
            return False
        scope = current
        _, hidden = current
        if not required.isdisjoint(hidden) or _gap(
            page, through, target.object_type, end, review_cutoff=target.review_cutoff, plant_scope=target.plant_scope,
        ):
            return False
        if kind != "exact":
            if page.missing_keys != () or page.unlinked != ():
                return False
        # 最后一页仍标为部分覆盖时，就算原行和回执都在也不能证明查找完整。
        elif (
            page.status != "ok" or page.coverage != ("complete" if i == len(result.pages) else "partial")
            or not page.searched or any((target.object_type, f) in hidden for f in page.searched)
        ):
            return False
    return bool(result.pages[number - 1].items) and (
        kind == "range" or sum(len(page.items) for page in result.pages) == 1
    )


def _exact_matches(
    run: LinkedEventRun, target: EventTarget, query: LookupInput, lookup: ObjectResult,
) -> bool:
    """日期列也可以没有钟点。只允许真实精确查找走单行复核。"""
    origin, = lookup.pages[target.lookup_page - 1].items
    frozen = run._session._matches
    proof = frozen.evidence if frozen else None
    start_kind = query.object_type.primary_key.definition.get("baseType")
    hit = RowMatch(
        key_value(start_kind, origin.get("key")), origin.get("match"), target.lookup_page, origin.get("title"),
        origin.get("code"), tuple(origin.get("constraints", {}).items()),
    )
    return (
        run.range_basis is None and target.condition is None and proof is not None and proof.basis is None
        and frozen.kind == "exact" and proof.word == query.word and proof.by == query.by and proof.scope == target.scope
        and same_record(dict(proof.constraints), {item.role: item.key for item in query.constraints})
        and proof.receipt == lookup.receipt and len(proof.candidates) == 1 and proof.candidates[0].ref == target.ref
        and target.sources == (query.target.candidates[0].detail_source, lookup.receipt,
                               lookup.request_ids[target.lookup_page - 1])
        and origin.get("objectType") == target.object_type and same_record(hit.key, target.key)
        and same_record(proof.candidates[0].match, hit)
    )


def _linked_key_types(run: LinkedEventRun, claim: EventClaim, linked: ObjectResult) -> tuple[KeyKind, KeyKind] | None:
    """精确查找和范围查找共用同一关联。核回原起止对和选列后，保留两端的主键声明。"""
    observation = claim.observation
    target, step = observation.request.target, run._step
    origin, access = run._session.query.object_type, run._session.access
    if len(observation.rows) != 1:
        return None
    row, = observation.rows
    try:
        start_kind, end_kind = key_type(access, origin), key_type(access, step.target)
        cardinality = _link(access, origin, step)
        columns = _projection(access, step.target, run._columns)
    except ReadFailure:
        return None
    if target.plant_scope is not None and cardinality not in ("one-to-one", "one-to-many"):
        return None
    required = {(obj.name, obj.primary_key.ref.ref.partition(".")[2]) for obj in (origin, step.target)}
    required.update((step.target.name, field) for field in columns)
    if columns.keys() != dict(row.properties).keys() or not _linked_pages_match(
        claim, linked, frozenset(required), start_kind, end_kind, allow_bridge=cardinality == "many-to-many",
    ):
        return None
    return start_kind, end_kind


def _linked_pages_match(
    claim: EventClaim, linked: ObjectResult, required: Permissions, start_kind: str, end_kind: str, *, allow_bridge: bool,
) -> bool:
    """登记与恢复都要逐页核回观察的起止键及三列原值。键的解释由各自端点确定。"""
    observation = claim.observation
    target = observation.request.target
    row, = observation.rows
    if not _valid_pages(
        linked, target, row.page, observation.receipt, observation.data_version, required, kind="linked",
        allow_bridge=allow_bridge,
    ):
        return False
    page = linked.pages[row.page - 1]
    event, = page.items
    return (
        linked.request_ids == observation.request_ids
        and row.request_id == page.request_id and row.receipt == page.receipt
        and event.get("objectType") == row.object_type == target.link.target_type and same_record(row.origin, target.key)
        and same_record(key_value(start_kind, event.get("from")), row.origin)
        and same_record(key_value(end_kind, event.get("key")), row.key)
        and same_record(event.get("properties"), dict(row.properties))
    )


def _capture(run: LinkedEventRun, access: DeliveryAccess) -> _Entry | None:
    """只从登记所用的独占会话取两份原件，绝不接受另传的页、规则或来源清单。"""
    if not isinstance(run, LinkedEventRun):
        return None
    claim = run.claim
    session = run._session
    query = session.query
    if claim is None or not isinstance(query, (LookupInput, RangeInput)):
        return None
    view, lookup, linked = run.current(), session.result, run.result
    observation = claim.observation
    target = observation.request.target
    task, owner = query.task, access.owner
    origin, step, link = query.object_type, run._step, target.link
    if (
        task is not session.view or task.task_id != owner.run_id or target.task_id != owner.run_id
        or task.access._application != owner.application or task.access._ontology != owner.ontology
        or task.authorization != access.authorization or target.scope.access != access.authorization
        or view.grounding is not None or observation is not view.observation
        or observation.request is not view.event_request or task.revision != observation.request.revision
        or view.task_id != task.task_id or view.question != task.question
        or view.scope != target.scope or observation.scope != target.scope
        or len(view.candidates) != 1 or target is not view.candidates[0]
        or not session._handed or not lookup or not linked or lookup.receipt == linked.receipt
        or not isinstance(target.sources, tuple) or len(target.sources) != 3
        or (origin.name, step.link.ref.ref, step.direction, step.api_name, step.target.name)
        != (target.object_type, link.name, link.direction, link.api_name, link.target_type)
        or tuple(col.ref.ref for col in run._columns)
        != tuple(f"{link.target_type}.{name}" for name in (link.start, link.end, link.actual))
    ):
        return None
    key_kinds = _linked_key_types(run, claim, linked)
    if key_kinds is None:
        return None

    # 记录实际采用的定义版本，不复制访问连接。多对多关联的中间类型也影响唯一性。
    ranged = isinstance(query, RangeInput)
    if ranged and (not query.select or not all(isinstance(c, DefinitionDetail) for c in query.select)):
        return None
    fields = (origin.primary_key, *query.select) if ranged else (origin.primary_key,)
    required = frozenset((origin.name, col.ref.ref.partition(".")[2]) for col in fields)
    if not _valid_pages(
        lookup, target, target.lookup_page, target.sources[1], target.lookup_version, required,
        kind="range" if ranged else "exact",
    ) or not set(linked.request_ids).isdisjoint(lookup.request_ids):
        return None
    first = (origin.detail.ref, *(col.ref for col in fields))
    by, constraints, range_lookup = None, (), None
    if ranged:
        range_lookup = capture_range(run, query, lookup, target)
        if range_lookup is None:
            return None
    else:
        if not _exact_matches(run, target, query, lookup):
            return None
        by, constraints = query.by, query.constraints
    # 有查找前提时，核准范围还要覆盖前提的来源和用于限定查找的键。
    prerequisite_kinds = []
    for item in constraints:
        detail = session.details.get(item.owner)
        if detail is None:
            return None
        key = detail.definition.get("primaryKey", {}).get("property")
        key_ref = next((ref for ref in session.details if ref.key == ("property", key)), None)
        if key_ref is None:
            return None
        try:
            prerequisite_kinds.append(key_type(session.access, ObjectType(detail, session.details[key_ref])))
        except ReadFailure:
            return None
        first += (item.owner, key_ref)
    second = (origin.primary_key.ref, step.link.ref, step.target.detail.ref, step.target.primary_key.ref,
              *(column.ref for column in run._columns))
    original = EventOriginal(
        claim, query.word, by, constraints, first + second, lookup, linked, key_kinds, range_lookup, tuple(prerequisite_kinds),
    )
    return _Entry(original, _requirements(original), (token_urlsafe(16), token_urlsafe(16), token_urlsafe(16)))


def _requirements(original: EventOriginal) -> tuple[Permissions, Permissions, Permissions]:
    """从完整原件推导三组读权。恢复时不能采信存储中单独给出的权限清单。"""
    target = original.claim.observation.request.target
    lookup, linked = original.lookup, original.linked
    first, second = original.definition_groups()
    if original.range_lookup:
        lookup_fields = original.range_lookup.semantic_permissions()
    else:
        lookup_fields = {("search", name) for page in lookup.pages for name in page.searched}
        lookup_fields.update(("prerequisite", item.source) for item in original.constraints)
    lookup_fields.update(ref.key for ref in first)
    linked_fields = {ref.key for ref in second}
    if scope := target.plant_scope:
        # 范围来源版本参与两次读取。规则仍独立核准，三项引用都需要完整读权。
        permission = (f"event_plant:{scope.source}", scope.version)
        lookup_fields.add(permission)
        linked_fields.add(permission)
    linked_fields.update(("objectType", row["objectType"]) for page in linked.pages for row in page.row_scope)
    # 两次读取各自核权。没有命中行的页也参与唯一性判断，不能只核准选中行所在的页。
    lookup_fields.update(("page", request) for request in lookup.request_ids)
    linked_fields.update(("page", request) for request in linked.request_ids)
    return frozenset(lookup_fields), frozenset(linked_fields), frozenset({("rule", target.rule.source)})


def _coverage(result: ObjectResult) -> str:
    """取所有参与类型、所有页共同覆盖的水位。保留原始偏移，不冒充读取时间。"""
    return min((water["coveredThrough"] for page in result.pages for water in page.freshness), key=event_instant)


class EventDelivery:
    """服务端掌握同一事实目标下的各项登记。不可披露和不存在都返回 None，供接口统一处理为 404。"""

    def __init__(
        self, owner: DeliveryOwner, *, current: CurrentAccess,
        review: Callable[[SourceCheck], SourceReview | None],
    ):
        if not all(isinstance(s, str) and s.strip() for s in (
            owner.user, owner.application, owner.ontology, owner.session_id, owner.run_id,
        )):
            raise ValueError("任务归属不完整")
        self._owner, self._current, self._review = owner, current, review
        self._goal_id = token_urlsafe(16)
        self._entries: dict[str, _Entry] = {}

    @classmethod
    def _waiting_target(
        cls, owner: DeliveryOwner, goal_id: str, *, current: CurrentAccess,
        review: Callable[[SourceCheck], SourceReview | None],
    ) -> EventDelivery:
        """只供核实过的待答恢复。继承原目标号，断言仍须由原图和 register 首次登记。"""
        if cls is not EventDelivery or not local_id(goal_id):
            raise ValueError("待答目标无效")
        delivery = cls(owner, current=current, review=review)
        delivery._goal_id = goal_id
        return delivery

    @property
    def goal_id(self) -> str:
        """同一事实目标从登记前到展示共用一个编号。"""
        return self._goal_id

    def _access(self, run_id: str, current: CurrentAccess | None = None) -> DeliveryAccess | None:
        """按请求实时核权，仍与实际登记的归属比对。不能把本次身份写回共享登记。"""
        try:
            access = self._current() if current is None else current()
        except OSError:
            return None
        if (
            access is not None and access.owner == self._owner and run_id == self._owner.run_id
            and all(isinstance(s, str) and s.strip() for s in (access.authorization, access.revision))
        ):
            return access
        return None

    def register(self, run: LinkedEventRun) -> str | None:
        """图内登记生效后调用。保留独立的历史底稿，重入同一断言沿用局部编号。"""
        run_id = self._owner.run_id
        access = self._access(run_id)
        if access is None or (entry := _capture(run, access)) is None or self._access(run_id) != access:
            return None
        for claim_id, saved in self._entries.items():
            if saved.original.claim is entry.original.claim:
                return claim_id
        claim_id = token_urlsafe(16)
        self._entries[claim_id] = entry
        return claim_id

    def _check(self, access: DeliveryAccess, claim_id: str, entry: _Entry) -> tuple[EventStatement, str] | dict | None:
        """资料变化时也要继续检查其余读权。任何失权都优先于可披露的原件状态。"""
        target = entry.original.claim.observation.request.target
        lookup = entry.original.range_lookup
        if not same_record(target.plant_scope, lookup.basis.plant_scope if lookup else None):
            return None
        labels, changed = [], []
        for kind, required, ref in zip(("lookup", "linked", "rule"), entry.requirements, entry.refs, strict=True):
            check = SourceCheck(access, deepcopy(entry.original), kind, required)
            try:
                review = self._review(check)
            except OSError:
                # 此项读权未核实，连先前的变化状态也不能披露。其他独立项仍可继续核准。
                return None
            if (
                not isinstance(review, SourceReview) or review.check is not check
                or not same_record(entry.original, check.original)
                or not isinstance(review.allowed, frozenset) or not required <= review.allowed
                or not review.covers_event(target)
            ):
                return None
            if review.state in ("changed", "unavailable", "unverifiable"):
                changed.append({"ref": ref, "state": review.state})
            elif review.state == "verified" and isinstance(review.label, str) and review.label.strip():
                labels.append(review.label)
            else:
                return None
        if changed:
            return {"claimId": claim_id, "items": changed}
        subject, event, rule = labels
        return EventStatement(entry.original.claim, subject, event, claim_id, entry.refs), rule

    def snapshot(
        self, run_id: str, *, current: CurrentAccess | None = None, confirmed_window: bool = False,
    ) -> dict | None:
        """为 Run 只生成 goals 和 claims。受限内容合并到目标覆盖，避免泄露失权项的名称与数量。"""
        if (access := self._access(run_id, current)) is None:
            return None
        claims = []
        for claim_id, entry in self._entries.items():
            result = self._check(access, claim_id, entry)
            if isinstance(result, tuple):
                statement, _ = result
                fact = present_event(
                    entry.original.claim, goal_id=self._goal_id, approved=statement, confirmed_window=confirmed_window,
                )
                if fact.claim is not None:
                    claims.append(fact.claim)
        goal = {"goalId": self._goal_id, "kind": "fact", "coverage": "complete"}
        if not claims or len(claims) != len(self._entries):
            goal.update(coverage="partial" if claims else "unknown", gap="目前无法核实全部内容。")
        return {"goals": [goal], "claims": claims} if self._access(run_id, current) == access else None

    def evidence(self, run_id: str, claim_id: str, *, current: CurrentAccess | None = None) -> dict | None:
        """只按本任务分配的结论编号重查。不能凭上次快照或平台回执展开。"""
        access = self._access(run_id, current)
        if access is None or (entry := self._entries.get(claim_id)) is None:
            return None
        result = self._check(access, claim_id, entry)
        if isinstance(result, tuple):
            statement, rule = result
            basis = entry.original.range_lookup.basis if entry.original.range_lookup else None
            result = present_event_evidence(
                statement, rule, lookup_through=_coverage(entry.original.lookup),
                linked_through=_coverage(entry.original.linked),
                business_day=basis.conditions[0][2] if basis else None, zone=basis.zone if basis else None,
            )
        return result if self._access(run_id, current) == access else None
