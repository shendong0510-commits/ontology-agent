"""在同一任务视图和独占的只读访问上核实定义。平台原件及请求依据留在运行端。"""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from secrets import token_urlsafe
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ontology_agent.adapters.platform import (
    CatalogRef, DefinitionDetail, DefinitionResult, ReadAccess, get_definitions,
    list_definitions, search_definitions,
)
from ontology_agent.agent import grounding
from ontology_agent.domain.grounding import DefinitionInput, DefinitionOption, Mention, TermHit
from ontology_agent.domain.reading import GroundingInput, GroundingStop, Scope, View
from ontology_agent.domain.selection import DefinitionRef
from ontology_agent.domain.temporal import ClockProposal, TimeField, TimeSpec

if TYPE_CHECKING:
    from .mention_proposals import MentionResult
    from .semantic_roles import EventBatch, SemanticBinding


type _TypePair = tuple[CatalogRef, CatalogRef]


@dataclass(frozen=True, repr=False)
class _LinkRows:
    """保留同一类型对的停用线索。可用关系若只有反向，仍不能判定本方向确实无边。"""

    items: list[tuple[CatalogRef, dict | None]]
    inactive: bool = False


@dataclass(frozen=True, repr=False)
class InitialTask:
    """受信运行端持有的本轮输入。更正或换授权时换原件，首读前没有业务清单。"""

    task_id: str
    revision: str
    question: str
    authorization: str
    access: ReadAccess
    reads_left: int
    release: str | None = None
    zone: str | None = None


@dataclass(frozen=True, repr=False)
class Candidate:
    """原引用和详情请求可在本次访问内继续核对。搜索命中另有相应页的请求标识。"""

    ref: CatalogRef
    matches: tuple[TermHit, ...]
    detail_source: str
    search_source: str | None


@dataclass(frozen=True)
class LocatedDefinitions:
    """只有 bound 代表已确定的定义。由指名规则核实的终点可能没有对应的原话类别词。"""

    reason: str
    mention: Mention | None = field(repr=False)
    candidates: tuple[Candidate, ...] = field(default=(), repr=False)
    choice_source: str | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class LinkCandidate:
    """从起点查询时使用 api_name。链接和两端保留本轮原引用，便于查回详情。"""

    start: CatalogRef
    target: CatalogRef
    link: CatalogRef
    direction: str
    api_name: str
    detail_source: str


@dataclass(frozen=True)
class LocatedLinks:
    """bound 仅表示已核实一步读法，不能证明实例之间存在关联。"""

    reason: str
    candidates: tuple[LinkCandidate, ...] = field(default=(), repr=False)
    mention: Mention | None = field(default=None, repr=False)
    choice_source: str | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class TimePurpose:
    """运行端核准的本轮用途和全部允许属性。首读前绑定任务原件，已有清单时绑定视图范围。"""

    revision: str
    scope: Scope | InitialTask
    access: ReadAccess
    owner: CatalogRef
    fields: tuple[CatalogRef, ...]
    purpose: str
    source: str


@dataclass(frozen=True)
class LocatedTime:
    """bound 仅核准属性和时区。用途与完整定义留在运行端，原文钟点由读图核实。"""

    session: DefinitionSession = field(repr=False)
    reason: str
    purpose: TimePurpose | None = field(default=None, repr=False)
    spec: TimeSpec | None = field(default=None, repr=False)

    @property
    def view(self) -> View | None:
        """交给 ReadRun 前再核权。后续派发与版本推进由运行端按当前视图终核。"""
        view = self.session.current()
        if not isinstance(view, View):
            return None
        if self.session.check(view):
            data = GroundingStop("stale")
        elif self.spec is not None and isinstance(view.grounding, GroundingInput):
            data = replace(view.grounding, time=self.spec)
        else:
            # 不能用 time=None 表示核实失败，否则会无条件查询或采用预绑定结果。
            data = GroundingStop("ambiguous" if self.reason == "ambiguous" else "unverified")
        return replace(view, grounding=data)


class DefinitionSession:
    """只服务当前授权视图。换视图或重列目录后须重建，不与其他任务共用访问。"""

    def __init__(
        self, access: ReadAccess, current: Callable[[], View | InitialTask], *, max_bytes: int,
        max_candidates: int, max_definitions: int, allow_trial: bool = False,
    ):
        self._access = access
        self.current = current
        self.view = current()
        self.max_bytes = max_bytes
        self.max_candidates = max_candidates
        self.max_definitions = max_definitions
        self.allow_trial = allow_trial
        self.directory: DefinitionResult | None = None
        # 连接失效可能盖住原始错误。只保留本次目录或详情调用的停因与重试提示，供补答执行器判断。
        self.definition_failure: tuple[str, bool | None] | None = None
        self.details: dict[CatalogRef, DefinitionDetail] = {}
        self._issued: list[LocatedDefinitions] = []
        self._links: list[LocatedLinks] = []
        self._directory_id = access.directory_id
        self._proposal_started = False
        self._proposal: tuple[MentionResult | EventBatch, tuple[str, ...], Callable[[], str | None]] | None = None
        self._semantic: SemanticBinding | None = None

    @property
    def access(self) -> ReadAccess:
        """一次定位只能使用最初的访问。换连接时创建新任务视图与定位会话。"""
        return self._access

    def check(self, now: View | InitialTask | None = None) -> str | None:
        """同目录的详情与业务读取不使定位失效。重列、作废、任务变化时重新开始。"""
        if now is None:
            now = self.current()
        if self.access.stop:
            return self.access.stop
        if self.access.directory_id is not self._directory_id:
            return "stale"
        if isinstance(self.view, InitialTask):
            # 不得用重列目录清掉旧清单后再冒充首读。首次有效数据页之后仍由本任务核对交接。
            if now is not self.view or now.access is not self.access:
                return "stale"
            if type(now.reads_left) is not int or now.reads_left < 0:
                return "stale"
            if self.directory is None and self.access.data_snapshot is not None:
                return "stale"
            if self.directory and now.zone is not None and now.zone != self.access.time_zone:
                return "stale"
            release = now.release
            required = (now.task_id, now.revision, now.authorization, now.question)
        else:
            if not isinstance(now, View) or (
                now.revision != self.view.revision or now.scope != self.view.scope or now.question != self.view.question
            ):
                return "stale"
            if self.access.data_snapshot is not None and now.scope.snapshot != self.access.data_snapshot:
                return "stale"
            release = now.scope.release
            required = (now.revision, now.scope.access, release, now.scope.snapshot)
        if not all(isinstance(value, str) and value.strip() for value in required):
            return "stale"
        if self.directory and release is not None and str(self.access.release) != release:
            return "stale"
        return None

    async def open(self) -> str | None:
        """完整目录和过大摘要都能建立本次发布。后者只能用搜索结果发起详情请求。"""
        if stop := self.check():
            return stop
        if self.directory is None:
            result = await list_definitions(self.access, max_bytes=self.max_bytes)
            if result.stop not in (None, "too_large"):
                self.definition_failure = result.stop, result.retryable
                return result.stop
            self._directory_id = self.access.directory_id
            self.directory = result
        return self.check()

    async def verify(self, refs: tuple[CatalogRef, ...]) -> str | None:
        """取齐起点与 requires。按本轮累计的不同定义限额核对，related 只作一跳线索。"""
        if stop := self.check():
            return stop
        if not self.directory or not refs:
            return "unavailable"
        # CatalogRef 的值相同不表示来自本次访问。新起点由适配器核实，缓存命中也须核实身份。
        if any(ref in self.details and self.details[ref].ref is not ref for ref in refs):
            return "stale"
        if len(self.details.keys() | set(refs)) > self.max_definitions:
            return "limit"
        pending = tuple(ref for ref in refs if ref not in self.details)
        if not pending:
            return None
        result = await get_definitions(self.access, pending, max_definitions=self.max_definitions)
        if result.stop:
            self.definition_failure = result.stop, result.retryable
            return result.stop
        if stop := self.check():
            return stop
        found = {item.ref: item for item in result.items}
        if len(self.details.keys() | found.keys()) > self.max_definitions:
            return "limit"
        for ref, item in found.items():
            if not grounding.usable(item.definition.get("status"), self.allow_trial):
                return "inactive"
            previous = self.details.get(ref)
            if previous and (previous.definition != item.definition or previous.requires != item.requires):
                return "stale"
        self.details.update(found)
        return None

    def owns(self, result: LocatedDefinitions) -> bool:
        """仅本视图签发的结果可继续消歧或交给下游。"""
        binding = self._semantic
        if binding and (result is binding.start or result is binding.target):
            return result is not None and binding.check() is None
        return self.check() is None and any(item is result for item in self._issued)

    def owns_binding(self, result: SemanticBinding) -> bool:
        """澄清或签发前核对整组原件，复制、跨访问或撤权后的提议均无效。"""
        return result is not None and result is self._semantic and result.check() is None

    def owns_link(self, result: LocatedLinks, start: LocatedDefinitions, target: LocatedDefinitions) -> bool:
        """核对同次签发的三个原件。即使两端类型相同，出发角色也不能对调。"""
        binding = self._semantic
        return (
            binding is not None and result is not None and result is binding.link
            and start is binding.start and target is binding.target and binding.check() is None
            and self.check_outgoing(result.candidates[0]) is None
        )

    def check_outgoing(self, candidate: LinkCandidate) -> str | None:
        """平台出站只传起点和端名。按平台的小写键排除跨终点及自关联的同名端。"""
        if stop := self.check():
            return stop
        if not self.directory or self.directory.stop:
            return "incomplete"
        found = False
        for ref, row in zip(self.directory.refs, self.directory.items, strict=True):
            if ref.kind != "linkType" or not grounding.usable(row.get("status"), self.allow_trial):
                continue
            for side, other, direction in (("from", "to", "forward"), ("to", "from", "reverse")):
                if row.get(side) and row[side] != candidate.start.ref:
                    continue
                allowed = row.get("queryable")
                if not allowed or not set(allowed) <= {"forward", "reverse"}:
                    return "incomplete"
                if direction not in allowed:
                    continue
                if not row.get(side) or not row.get(other):
                    return "incomplete"
                ends = grounding.link_ends(dict(row, queryable=[direction]), row[side], row[other], None)
                if not ends:
                    return "incomplete"
                api = ends[0][1]
                if api.lower() != candidate.api_name.lower():
                    continue
                if (
                    ref is not candidate.link or api != candidate.api_name
                    or direction != candidate.direction or row[other] != candidate.target.ref
                ):
                    return "conflict"
                found = True
        return None if found else "incomplete"

    def choose(self, result: LocatedDefinitions, ref: CatalogRef, *, source: str) -> LocatedDefinitions:
        """受信运行端复核用户的明确选择。模型提议不调用本入口，失效时禁止代选。"""
        # 已核角色不再通过普通消歧重签，避免剥离本次用途与许可。
        if self.check() or not any(item is result for item in self._issued):
            return LocatedDefinitions("stale", result.mention)
        candidate = next((item for item in result.candidates if item.ref is ref), None)
        if not candidate or not source.strip() or self.directory.stop:
            return LocatedDefinitions("invalid_choice", result.mention)
        chosen = LocatedDefinitions("bound", result.mention, (candidate,), source)
        self._issued.append(chosen)
        return chosen

    async def locate(
        self, mention: Mention, *, kinds: tuple[str, ...],
        approved: Mapping[DefinitionRef, tuple[str, str]] | None = None,
        propose: Callable[[DefinitionInput], Awaitable[tuple[str, ...]]] | None = None,
    ) -> LocatedDefinitions:
        """只有受信片段的定位结果可以签发，供后续消歧或查询使用。"""
        result = await self._retrieve(mention, kinds=kinds, approved=approved, propose=propose)
        if result.candidates:
            self._issued.append(result)
        return result

    async def _retrieve(
        self, mention: Mention, *, kinds: tuple[str, ...],
        approved: Mapping[DefinitionRef, tuple[str, str]] | None = None,
        propose: Callable[[DefinitionInput], Awaitable[tuple[str, ...]]] | None = None,
    ) -> LocatedDefinitions:
        """只检索和核实定义。只有运行端另行核准的名称与说明能进入选项提议输入。"""
        if not grounding.valid_mention(self.view.question, mention) or not kinds:
            return LocatedDefinitions("invalid_mention", mention)
        if len(mention.terms) > 20:
            return LocatedDefinitions("limit", mention)
        if stop := await self.open():
            return LocatedDefinitions(stop, mention)

        complete = self.directory.stop is None
        sources = {}
        if complete:
            rows = (
                (ref, row["name"], row["status"], grounding.match_terms(mention, row))
                for ref, row in zip(self.directory.refs, self.directory.items, strict=True)
                if ref.kind in kinds
            )
        else:
            search = await search_definitions(
                self.access, mention.terms, kinds=kinds, max_hits=self.max_candidates,
            )
            if stop := search.stop or self.check():
                return LocatedDefinitions(stop, mention)
            sources = {hit.ref: hit.request_id for hit in search.items}
            rows = (
                (hit.ref, hit.name, hit.status, tuple(TermHit(*match) for match in hit.matches))
                for hit in search.items
            )

        candidates = {}
        headers = {}
        options = []
        shown = {}
        inactive = False
        for ref, name, status, hits in rows:
            if not grounding.usable(status, self.allow_trial):
                inactive |= bool(hits)
                continue
            headers[ref] = (name, status)
            if hits:
                candidates[ref] = hits
            if approved and propose and (summary := approved.get(DefinitionRef(*ref))):
                token = token_urlsafe(12)
                options.append(DefinitionOption(token, ref.kind, *summary))
                shown[token] = ref
        if max(len(candidates), len(options)) > self.max_candidates:
            return LocatedDefinitions("limit", mention)
        if options:
            packet = DefinitionInput(self.view.question, mention.text, tuple(options))
            proposed = await propose(packet)
            if stop := self.check():
                return LocatedDefinitions(stop, mention)
            if not isinstance(proposed, tuple) or any(
                not isinstance(token, str) or token not in shown for token in proposed
            ):
                return LocatedDefinitions("invalid_proposal", mention)
            # 提议只可补充解释。即使只提到一个同名项，其他合法匹配也须保留。
            for token in proposed:
                candidates.setdefault(shown[token], ())
        if not candidates:
            return LocatedDefinitions("inactive" if inactive else "no_match", mention)
        if len(candidates) > self.max_candidates:
            return LocatedDefinitions("limit", mention)
        if stop := await self.verify(tuple(candidates)):
            return LocatedDefinitions(stop, mention)

        # 同版详情必须仍支持起点的名称、状态和命中途径，不能把回包错位变成唯一解释。
        for ref, hits in candidates.items():
            row = self.details[ref].definition
            if (row.get("name"), row["status"]) != headers[ref]:
                return LocatedDefinitions("stale", mention)
            if not set(hits).issubset(grounding.match_terms(mention, row)):
                return LocatedDefinitions("stale", mention)

        items = tuple(
            Candidate(ref, hits, self.details[ref].request_id, sources.get(ref))
            for ref, hits in candidates.items()
        )
        reason = grounding.interpretation(tuple(candidates.values()), complete=complete)
        return LocatedDefinitions(reason, mention, items)

    async def link(
        self, start: LocatedDefinitions, target: LocatedDefinitions, *, mention: Mention | None = None,
    ) -> LocatedLinks:
        """在当前访问上补取连接两类型的链接及必要依赖。大目录只能沿一跳线索给出候选。"""
        if not self.owns(start) or not self.owns(target):
            return LocatedLinks("stale")
        if mention is not None and not grounding.valid_mention(self.view.question, mention):
            return LocatedLinks("invalid_mention")
        complete = self.directory.stop is None
        for result in (start, target):
            if len(result.candidates) != 1 or complete and result.reason != "bound":
                return LocatedLinks("unresolved_type")
            if result.candidates[0].ref.kind != "objectType":
                return LocatedLinks("invalid_type")
        pair = start.candidates[0].ref, target.candidates[0].ref
        groups = await self._prepare_links((pair,))
        if isinstance(groups, str):
            return LocatedLinks(groups)
        result = self._link(pair, groups[pair], mention)
        if result.candidates:
            self._links.append(result)
        return result

    def _link_rows(self, head: CatalogRef, tail: CatalogRef) -> _LinkRows | str:
        """按类型对找齐竞争关系。大目录只有双方共有的一跳线索，没有目录行可供核对。"""
        if self.directory.stop:
            related = set(self.details[tail].related)
            rows = [
                (ref, None) for ref in self.details[head].related if ref.kind == "linkType" and ref in related
            ]
            return _LinkRows(rows) if rows else "incomplete"

        # related 和语义提议都可能遗漏竞争关系，完整目录须独立核对。
        rows = []
        inactive = False
        for ref, row in zip(self.directory.refs, self.directory.items, strict=True):
            if ref.kind != "linkType":
                continue
            connected = grounding.connects(row, head.ref, tail.ref)
            if connected is False:
                continue
            if not grounding.usable(row["status"], self.allow_trial):
                inactive = True
                continue
            if connected is None:
                return "incomplete"
            rows.append((ref, row))
        return _LinkRows(rows, inactive)

    async def _prepare_links(self, pairs: Iterable[_TypePair]) -> dict[_TypePair, _LinkRows] | str:
        """先逐对预检，再共用一次详情核验。端点仍由本轮关系的 requires 重新取回。"""
        groups = {}
        refs = {}
        for pair in dict.fromkeys(pairs):
            rows = self._link_rows(*pair)
            if isinstance(rows, str):
                return rows
            # 大目录的 related 可能重复。按原始线索数核对逐对限额，只对出站引用去重。
            if len(rows.items) > self.max_candidates:
                return "limit"
            refs.update(rows.items)
            groups[pair] = rows
        if refs and (stop := await self.verify(tuple(refs))):
            # 已有可用关系时，必要依赖被停用不能当作其中一对没有关系。
            return "incomplete" if stop == "inactive" else stop
        return groups

    def _link(self, pair: _TypePair, rows: _LinkRows, mention: Mention | None) -> LocatedLinks:
        """逐对核实已取回的关系与方向。无边的判据留给上游，不能用可达性代选类型。"""
        head, tail = pair
        complete = self.directory.stop is None
        candidates = []
        for ref, listed in rows.items:
            detail = self.details[ref]
            row = detail.definition
            if listed is not None and any(
                row.get(key) != listed.get(key) for key in ("status", "from", "to", "queryable", "ends")
            ):
                return LocatedLinks("stale")
            # 自关联只依赖一个类型。大目录的同侧线索还可能指向其他类型。
            if not grounding.connects(row, head.ref, tail.ref):
                continue
            if not {head, tail}.issubset(detail.requires):
                return LocatedLinks("incomplete")
            ends = grounding.link_ends(row, head.ref, tail.ref, mention)
            if ends is None:
                return LocatedLinks("incomplete")
            for direction, api in ends:
                candidates.append(LinkCandidate(head, tail, ref, direction, api, detail.request_id))
        if not candidates:
            if rows.inactive and (not rows.items or mention is None):
                return LocatedLinks("inactive")
            return LocatedLinks("no_match" if complete else "incomplete")
        if len(candidates) > self.max_candidates:
            return LocatedLinks("limit")
        reason = "bound" if len(candidates) == 1 else "ambiguous"
        return LocatedLinks(reason if complete else "candidates", tuple(candidates), mention)

    def choose_link(self, result: LocatedLinks, candidate: LinkCandidate, *, source: str) -> LocatedLinks:
        """受信运行端核对明确选择。原候选失效、跨会话或只有局部目录时不改选其他端。"""
        if self.check() or not any(item is result for item in self._links):
            return LocatedLinks("stale")
        if self.directory.stop or not source.strip() or not any(item is candidate for item in result.candidates):
            return LocatedLinks("invalid_choice")
        chosen = LocatedLinks("bound", (candidate,), result.mention, source)
        self._links.append(chosen)
        return chosen

    async def time(
        self, target: LocatedDefinitions, purpose: TimePurpose | None, proposal: ClockProposal | None = None,
        *, task_zone: str | None = None,
    ) -> LocatedTime:
        """核实完整用途后才映射到类型内属性。目录时区不明时禁止借用内存样例的默认值。"""
        if not self.owns(target):
            return LocatedTime(self, "stale")
        if target.reason != "bound":
            return LocatedTime(self, "unresolved_type")
        owner = target.candidates[0].ref
        if owner.kind != "objectType":
            return LocatedTime(self, "invalid_type")
        if isinstance(self.view, View):
            data = self.view.grounding
            if (
                not isinstance(data, GroundingInput) or data.lookup.rule.object_type != owner.ref
                or data.lookup.scope != self.view.scope
            ):
                return LocatedTime(self, "invalid_type")
        if (
            not purpose or not isinstance(purpose.fields, tuple) or not purpose.fields
            or not all(isinstance(value, str) and value.strip() for value in (purpose.purpose, purpose.source))
        ):
            return LocatedTime(self, "invalid_purpose")
        same_scope = purpose.scope is self.view if isinstance(self.view, InitialTask) else purpose.scope == self.view.scope
        if (
            purpose.revision != self.view.revision or not same_scope
            or purpose.access is not self.access or purpose.owner is not owner
        ):
            return LocatedTime(self, "stale")
        result = await self.time_field(owner, purpose.fields, purpose.source, task_zone)
        if isinstance(result, str):
            return LocatedTime(self, result, purpose if result == "ambiguous" else None)
        field, zone = result
        if proposal is None or proposal.attribute != field.attribute:
            return LocatedTime(self, "invalid_proposal")
        return LocatedTime(self, "bound", purpose, TimeSpec((field,), proposal, zone.key))

    def directory_zone(self, task_zone: str | None) -> ZoneInfo | None:
        """目录已打开后，核对本次发布的时区和任务约束。不能用机器时区补缺。"""
        zone = self.directory.time_zone
        if not zone or task_zone is not None and task_zone != zone:
            return None
        try:
            return ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            return None

    async def time_field(
        self, owner: CatalogRef, refs: tuple[CatalogRef, ...], source: str, task_zone: str | None,
    ) -> tuple[TimeField, ZoneInfo] | str:
        """按目录和详情核对本轮允许的全部时间属性，只有用途唯一才交给钟点或自然日计算。"""
        local = self.directory_zone(task_zone)
        if local is None:
            return "invalid_zone"

        # 逐项比对本次目录和详情。只取标识的末段会把另一类型的同名属性用到当前对象。
        if len(refs) > self.max_candidates:
            return "limit"
        allowed = set(refs)
        rows = {
            ref: row for ref, row in zip(self.directory.refs, self.directory.items, strict=True)
            if ref in allowed and ref.kind == "property"
        }
        if not refs or len(rows) != len(refs):
            return "invalid_field"
        if any(not grounding.usable(row.get("status"), self.allow_trial) for row in rows.values()):
            return "inactive"
        if stop := await self.verify(refs):
            return stop
        for ref in refs:
            detail = self.details[ref]
            row = detail.definition
            if any(row.get(key) != rows[ref].get(key) for key in ("status", "objectType", "baseType", "filterable")):
                return "stale"
            prefix, _, name = ref.ref.partition(".")
            if (
                prefix != owner.ref or not name or "." in name or name.strip() != name
                or row.get("objectType") != owner.ref or owner not in detail.requires
                or row.get("baseType") != "timestamp" or row.get("filterable") is not True
            ):
                return "invalid_field"
        if len(refs) > 1:
            return "ambiguous"
        return TimeField(owner.ref, name, source), local
