"""沿本次定义定位发起第一次对象查找。完整页组经运行端复核后才能交接给只读图。"""

import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from secrets import token_urlsafe
from types import MappingProxyType
from typing import Literal
from unicodedata import normalize

from ontology_agent.adapters.platform import (
    CatalogRef, LookupPage, ObjectResult, ObjectType, lookup_objects, query_objects,
)
from ontology_agent.agent.grounding import valid_mention
from ontology_agent.domain.entities import EntityCandidate, EntityLookup, EntityRule, LookupEvidence, RowMatch
from ontology_agent.domain.event_window import EventPlantScope, EventReviewCutoff
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.reading import GroundingInput, GroundingStop, Scope, View

from .grounding import DefinitionSession, InitialTask, LocatedDefinitions
from .range_lookup import AttributeSpec, RangeInput, RangeSpec, freeze_range, prepare_range
from .read_diagnostics import ReadDiagnostics, observe_stage, read_group
from .scoped_event import scoped_link


@dataclass(frozen=True, repr=False)
class Prerequisite:
    """运行端逐项核准的查找前提。owner 必须是本次核实的具体类型引用。"""

    role: str
    owner: CatalogRef
    key: str | int
    source: str


@dataclass(frozen=True, repr=False)
class LookupInput:
    """原话位置、定义及前提与实际发出的查找保持对应，供运行端追查逐行命中。"""

    task: InitialTask
    target: LocatedDefinitions
    object_type: ObjectType
    word: Mention
    by: Literal["name", "code"] | None
    constraints: tuple[Prerequisite, ...]


def _whole_term(question: str, word: Mention) -> bool:
    """核对给定位置，不能在别处另找同词，也不能从连续编号或分段编码中截取一段。"""
    if not valid_mention(question, word):
        return False
    left = "" if word.text[0].isspace() else normalize("NFKC", question[:word.start])
    right = "" if word.text[-1].isspace() else normalize("NFKC", question[word.start + len(word.text):])
    return not (re.search(r"[a-zA-Z\d][-._/]?$", left) or re.match(r"[-._/]?[a-zA-Z\d]", right))


def _freeze_lookup(query: LookupInput, result: ObjectResult, *, integer: bool) -> EntityLookup:
    """在交给运行端复核覆盖前冻结完整查找。仅保留用于定位的逐行依据。"""
    first = result.pages[0]
    scope = Scope(query.task.authorization, str(first.release), first.data_snapshot)
    conditions = MappingProxyType({c.role: c.key for c in query.constraints})
    rule = EntityRule(query.object_type.name, "lookup", query.target.candidates[0].detail_source, tuple(conditions))
    kind = "exact"
    if first.status == "no_index":
        kind = "no_index"
    elif first.items and first.items[0]["match"] == "similar":
        kind = "similar"
    if kind != "exact":
        return EntityLookup(rule, scope, result.receipt, kind, "complete", (), query.word.text, conditions)

    # PA05 已按声明核过键类型和回显。只有整数声明允许将十进制文本还原成整数。
    rows = []
    for page in result.pages:
        for row in page.items:
            key = int(row["key"]) if integer else row["key"]
            hit = RowMatch(
                key, row["match"], page.page, row["title"], row.get("code"), tuple(row.get("constraints", {}).items()),
            )
            value = {"name": hit.title, "code": hit.code}.get(hit.by)
            rows.append(EntityCandidate(
                token_urlsafe(12), rule.object_type, page.request_id, MappingProxyType({}), value, hit,
            ))
    candidates = tuple(rows)
    proof = LookupEvidence(
        query.task.question, query.word, query.by, scope, result.receipt, rule, conditions, candidates,
    )
    return EntityLookup(rule, scope, result.receipt, kind, "complete", candidates, query.word.text, conditions, proof)


class FirstLookup(DefinitionSession):
    """受权运行端为一次初始输入独占此会话。交接后由 ReadRun 管理最新视图和额度。"""

    _query: LookupInput | RangeInput | None = None
    _scoped_query: RangeInput | None = None
    _result: ObjectResult | None = None
    _matches: EntityLookup | None = None
    _grounding: GroundingInput | GroundingStop | None = None
    _handed: bool = False
    _diagnostics: ReadDiagnostics | None = None
    range_gaps: tuple[tuple[str, str], ...] = ()

    @property
    def query(self) -> LookupInput | RangeInput | None:
        return self._query

    @property
    def result(self) -> ObjectResult | None:
        """提供页组或失败位置的副本，防止外部修改嵌套字段后再批准覆盖。"""
        return deepcopy(self._result)

    def _ready(self, target: LocatedDefinitions) -> str | None:
        """名称和范围查找共用一次首读资格。未交接的旧清单也不能重新认领。"""
        if not isinstance(self.view, InitialTask) or not self.owns(target) or self._query is not None:
            return "stale"
        if self._semantic and target is not self._semantic.start:
            return "stale"
        if self.access.data_snapshot is not None:
            return "stale"
        if target.reason != "bound" or target.candidates[0].ref.kind != "objectType":
            return "unresolved_type"
        return None

    def _record(self, result: ObjectResult) -> str | None:
        """失败只保留停止位置，执行期间失效的完整页组也不得签发。"""
        if not result.stop and not self.owns(self._query.target):
            return "stale"
        self._result = deepcopy(result)
        return result.stop

    @observe_stage("lookup")
    async def lookup(
        self, target: LocatedDefinitions, word: Mention, *, max_pages: int, max_rows: int,
        constraints: tuple[Prerequisite, ...] = (), by: Literal["name", "code"] | None = None,
        page_size: int | None = None,
    ) -> str:
        """先核实类型与前提，合并补取主键，再按原词查找。exact 只表示有精确行。"""
        if stop := self._ready(target):
            return stop
        if not _whole_term(self.view.question, word):
            return "invalid_mention"

        owner = target.candidates[0].ref
        required = self.details[owner].definition.get("lookupRequires", ())
        constraints = tuple(constraints)
        if len(constraints) != len(required) or {c.role for c in constraints} != {item["role"] for item in required}:
            return "invalid_prerequisite"
        for c in constraints:
            detail = self.details.get(c.owner)
            if not isinstance(c.source, str) or not c.source.strip():
                return "invalid_prerequisite"
            if not detail or detail.ref is not c.owner or c.owner.kind != "objectType":
                return "invalid_prerequisite"

        # 主键属性可能仅在 related 中出现，按类型给出的完整标识从本次可见目录补取。
        properties = {ref.ref: ref for ref in self.directory.refs if ref.kind == "property"}
        keys = {}
        for ref in (owner, *(c.owner for c in constraints)):
            name = self.details[ref].definition.get("primaryKey", {}).get("property")
            if name not in properties:
                return "missing_key"
            keys[ref] = properties[name]
        if stop := await self.verify(tuple(keys.values())):
            return stop
        if stop := self._ready(target):
            return stop
        types = {ref: ObjectType(self.details[ref], self.details[pk]) for ref, pk in keys.items()}
        # PA05 核实原件、角色对应、键类型、回显和翻页回执。不能把重试变成另一组首读。
        self._query = LookupInput(self.view, target, types[owner], word, by, constraints)
        # 与适配器在发送前核实的是同一份声明，等待期间不可从可变详情重新解释键。
        integer = types[owner].primary_key.definition.get("baseType") == "integer"
        result = await read_group(self, "lookup", lookup_objects(
            self.access, types[owner], word.text, by=by,
            constraints={c.role: (types[c.owner], c.key) for c in constraints},
            max_pages=max_pages, max_rows=max_rows, page_size=page_size,
        ))
        if stop := self._record(result):
            return stop
        self._matches = _freeze_lookup(self._query, result, integer=integer)
        if self._matches.kind == "exact" and not self._matches.candidates:
            return "no_match"
        return self._matches.kind

    @observe_stage("lookup")
    async def range_lookup(
        self, target: LocatedDefinitions, word: Mention | None, spec: RangeSpec | AttributeSpec, *,
        max_pages: int, max_rows: int, page_size: int | None = None,
        review_cutoff: EventReviewCutoff | None = None, plant_scope: EventPlantScope | None = None,
        preflight: Callable[[RangeInput], Awaitable[str | None]] | None = None,
    ) -> str:
        """按属性定位时不传编号。事件任务可在派发前补核定义，读全后仍要核对每页覆盖。"""
        if stop := self._ready(target):
            return stop
        # 回看和单厂限定都须由事件计划与本次范围共同核准。属性定位不取得这两项许可。
        if (
            review_cutoff != (spec.review_cutoff if isinstance(spec, RangeSpec) else None)
            or plant_scope != (spec.plant_scope if isinstance(spec, RangeSpec) else None)
        ):
            return "invalid_range"
        query = await prepare_range(self, target, word, spec)
        if isinstance(query, str):
            return query
        if stop := self._ready(target):
            return stop
        # 这里仍只有范围声明。核对失败不得登记首读尝试，等候详情后还要重核本次派发资格。
        if preflight is not None and (stop := await preflight(query) or self._ready(target)):
            return stop
        self._query = query
        if plant_scope is not None:
            self._scoped_query = query
        result = await read_group(self, "lookup", query_objects(
            self.access, query.object_type, select=query.select, where=query.where,
            max_pages=max_pages, max_rows=max_rows, page_size=page_size,
        ))
        if stop := self._record(result):
            return stop
        self._matches, self.range_gaps = freeze_range(query, result)
        return "range"

    def owns_plant_scope(self, scope: EventPlantScope | None) -> bool:
        """首读的整套声明、任务和关系只能沿本次原件交接，不能撤下限定再改走普通路径。"""
        query = self._scoped_query
        if query is None:
            return scope is None
        return (
            self._query is query and query.task is self.view and scope is not None and scope == query.plant_scope
            and query.scope_link is not None and query.scope_link == scoped_link(self, query.target)
        )

    def _take_lookup(
        self, covers: Callable[[LookupInput, LookupPage], bool] | None,
        review_cutoff: EventReviewCutoff | None = None, plant_scope: EventPlantScope | None = None,
    ) -> EntityLookup | None:
        """各类判断共用一次交接。逐页核准可能改变授权，返回前再核对原任务和清单。"""
        lookup = self._matches
        if self._handed or lookup is None:
            return None
        self._handed = True
        basis = lookup.evidence.basis if lookup.evidence else None
        if (
            self._query.task is not self.view or not self.owns(self._query.target)
            or lookup.scope.snapshot != self.access.data_snapshot
            # 只有事件交接能带入回看许可，拒绝计数、精确或属性读取借用已放行的陈旧页。
            or review_cutoff != (self._query.review_cutoff if isinstance(self._query, RangeInput) else None)
            or basis is not None and basis.review_cutoff != review_cutoff
            or not self.owns_plant_scope(plant_scope)
            or basis is not None and basis.plant_scope != plant_scope
        ):
            return None
        if isinstance(self._query, LookupInput) and covers is not None:
            if not all(covers(self._query, deepcopy(page)) is True for page in self._result.pages):
                lookup = replace(lookup, coverage="unknown", candidates=(), evidence=None)
        if not self.owns(self._query.target) or lookup.scope.snapshot != self.access.data_snapshot:
            return None
        return lookup

    def handoff_exact(self, *, covers: Callable[[LookupInput, LookupPage], bool]) -> EntityLookup | None:
        """交给需要起点证据的调用方。精确命中仍须消歧，覆盖不明时不交出候选。"""
        if not isinstance(self._query, LookupInput) or not callable(covers):
            return None
        lookup = self._take_lookup(covers)
        return lookup if lookup is not None and lookup.kind == "exact" else None

    def handoff_range(
        self, *, as_of: str, review_cutoff: EventReviewCutoff | None = None, plant_scope: EventPlantScope | None = None,
    ) -> EntityLookup | None:
        """关联事件仅承接按日期和编号核准的范围，不能误用按属性查找的证据。"""
        if not isinstance(self._query, RangeInput) or not isinstance(self._query.spec, RangeSpec):
            return None
        lookup = self._take_lookup(None, review_cutoff, plant_scope)
        return lookup if self._query.spec.as_of == as_of else None

    def handoff_attributes(self, *, as_of: str) -> EntityLookup | None:
        """关联明细只承接原观察时点的属性首读，与计数及事件共用一次交接资格。"""
        if not isinstance(self._query, RangeInput) or not isinstance(self._query.spec, AttributeSpec):
            return None
        lookup = self._take_lookup(None)
        return lookup if self._query.spec.as_of == as_of else None

    def handoff(
        self, *, metric: str = "", as_of: str = "", unit: str = "",
        covers: Callable[[LookupInput, LookupPage], bool] | None = None,
    ) -> View | None:
        """交给计数任务。范围查找只接受已核准的观察时点和覆盖。"""
        ready = all(isinstance(value, str) and value.strip() for value in (metric, as_of, unit))
        lookup = self._take_lookup(covers if ready else None)
        if lookup is None:
            return None
        task = self._query.task
        data = GroundingStop("unverified")
        if ready:
            if isinstance(self._query, RangeInput):
                if as_of != self._query.spec.as_of:
                    return None
                data = GroundingInput(lookup, metric, as_of, unit, time=self._query.time)
            elif covers is not None:
                data = GroundingInput(lookup, metric, as_of, unit)
        self._grounding = data
        return View(
            task.revision, lookup.scope, task.question, (), (), min(task.reads_left, self.access.remaining),
            grounding=data, catalog=self.access.catalog, task_id=task.task_id,
        )

    def checked(self, view: View) -> View:
        """由 ReadRun.current 在交接后调用。正常补选或记账可推进版本，不能换用另一组依据。"""
        if (
            self._grounding is None or view.grounding is not self._grounding
            or view.scope != self._matches.scope or view.question != self._query.task.question
            or view.task_id != self._query.task.task_id
            or self._semantic and not self.owns(self._query.target)
            or self.access.directory_id is not self._directory_id or self.access.stop
            or self.access.data_snapshot != view.scope.snapshot or str(self.access.release) != view.scope.release
        ):
            return replace(view, grounding=GroundingStop("stale"))
        return view
