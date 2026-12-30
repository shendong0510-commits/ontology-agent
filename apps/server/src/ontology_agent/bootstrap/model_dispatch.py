"""按工作台实际报文逐包核权。探索和纠正绑定此前各包与选择，外发与禁网回放只选其一。"""

from asyncio import CancelledError
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from inspect import isawaitable, iscoroutine, iscoroutinefunction
import json
from time import perf_counter

from ontology_agent.adapters.models import ModelAttempt, ResponsesMentions
from ontology_agent.adapters.models.protocol import (
    BOUNDED_VERSIONS, CONCISE_VERSIONS, CONTEXT_WINDOW, DISCOVERY_VERSIONS, EXPANSION_FEEDBACK, FINISH_FEEDBACK,
    MAX_OUTPUT_TOKENS, MEASURE_VERSIONS, MIN_OUTPUT_TOKENS, V6, V7, V38,
    CandidateLimits, Usage, discovery_failure, discovery_round_limit, expansion_pairs, request_body, valid_discovery_reply,
)
from ontology_agent.application.discovery_goals import DiscoveryGoals
from ontology_agent.application.discovery_protocol import DiscoveryInput, choice_bytes, prior_origin
from ontology_agent.application.event_delivery import DeliveryAccess
from ontology_agent.application.first_lookup import FirstLookup
from ontology_agent.application.grounding import InitialTask
from ontology_agent.application.measure_goals import MeasureGoals
from ontology_agent.application.mention_proposals import MentionGrant
from ontology_agent.application.path_goals import PathGoals
from ontology_agent.application.workspace_progress import observing
from ontology_agent.ports.mentions import MentionInput, ModelBudgetExceeded


@dataclass(frozen=True, slots=True, repr=False)
class ModelRequest:
    """仅交受信核权方。body 是完整 UTF-8 请求体，任务归属、发布和部署不拼进模型输入。"""

    access: DeliveryAccess
    revision: str
    deployment: str
    release: str
    zone: str
    prompt_version: str
    body: bytes
    # 补表独立编号。两个选择有时会得到同一张表，回放还须核对当时实际点选的入口和顺序。
    round_number: int = 1
    previous_body: bytes | None = None
    expansion: tuple[tuple[int, str], ...] = ()
    # 原始目录不会传给适配器。另留本轮已准许的入口，供恢复时与严格声明交叉核对。
    expansion_options: tuple[str, ...] = ()
    # 第十四版起每个后续包携带本地出处。历史仅交独立放行器，绝不拼进下一轮 input。
    feedback: str | None = None
    history: tuple[tuple[bytes, bytes], ...] = ()
    origin: bytes = b""
    catalog_fingerprint: bytes = b""
    # 仅本地保留完整资格。逐路声明无法反推出所有可对齐的组合，回放按当前目录重建后逐包比对。
    comparison_pairs: tuple[str, ...] | None = None
    match_outputs: tuple[int, ...] | None = None
    quantity_pairs: tuple[str, ...] | None = None

    @property
    def scope(self) -> tuple:
        """同一次访问的不可变核准条件。轮次、提议与临时表逐包核对。"""
        return (
            self.access, self.revision, self.deployment, self.release, self.zone,
            self.prompt_version, self.catalog_fingerprint,
        )

    def matches(self, original: ModelRequest) -> bool:
        """独立演练允许会话号、任务号不同。用户、两种修订、授权范围和请求字节均须相同。"""
        if (
            type(original) is not ModelRequest or type(original.body) is not bytes
            or type(original.previous_body) is not type(self.previous_body) or type(original.round_number) is not int
            or type(original.expansion) is not tuple or any(type(n) is not int for n, _ in original.expansion)
            or original.match_outputs is not None and (
                type(original.match_outputs) is not tuple or any(type(n) is not int for n in original.match_outputs)
            )
            or original.quantity_pairs is not None and (
                type(original.quantity_pairs) is not tuple or any(type(p) is not str for p in original.quantity_pairs)
            )
            or type(original.origin) is not bytes or type(original.catalog_fingerprint) is not bytes
            or type(original.history) is not tuple or any(
                type(pair) is not tuple or len(pair) != 2 or any(type(b) is not bytes for b in pair)
                for pair in original.history
            )
        ):
            return False
        owner = self.access.owner
        prior = replace(original.access.owner, session_id=owner.session_id, run_id=owner.run_id)
        return self == replace(original, access=replace(original.access, owner=prior))


@dataclass(frozen=True, slots=True, repr=False)
class ModelReceipt:
    """仅供受信端按任务和输入修订核对本轮。回放或未发送时无实际模型用量。"""

    run_id: str
    revision: str
    prompt_version: str
    round_number: int
    mode: str
    sent: bool
    reason: str
    # 受信回放的计时源故障时仍通知结果，未知时长不能写成零。
    elapsed_ms: int | None
    usage: Usage | None


@dataclass(frozen=True, repr=False)
class RecordedProposal:
    """由受信回放库提供原请求和原始提议。不能用新请求替换原件的核准依据。"""

    request: ModelRequest
    proposal: dict


@dataclass(frozen=True, repr=False)
class _Packet:
    """从已核准的字节恢复适配器所需字段，不重新读取可能变化的提示或声明。"""

    question: str
    instruction: str
    schema: dict
    prompt_version: str
    expansion_options: tuple[str, ...]
    round_number: int
    feedback: str | None
    origin: bytes
    catalog_fingerprint: bytes
    comparison_pairs: tuple[str, ...] | None = None
    match_outputs: tuple[int, ...] | None = None
    quantity_pairs: tuple[str, ...] | None = None

    @classmethod
    def from_request(cls, request: ModelRequest) -> _Packet:
        """从放行器保存的本地记录复原，拒绝替换任一历史选择或调换整包。"""
        if request.prompt_version in BOUNDED_VERSIONS:
            origin, expansion, last = b"", (), None
            if type(request.history) is not tuple or len(request.history) != request.round_number - 1:
                raise ValueError("invalid_history")
            for number, (body, raw) in enumerate(request.history, 1):
                wire, choice = json.loads(body), json.loads(raw)
                if type(body) is not bytes or type(raw) is not bytes or type(choice) is not dict or raw != choice_bytes(choice):
                    raise ValueError("invalid_history")
                prior = cls(
                    wire["input"], wire["instructions"], wire["text"]["format"]["schema"],
                    request.prompt_version, (), number, None, origin, request.catalog_fingerprint,
                )
                expansion = expansion_pairs(choice.get("expand", []), prompt_version=request.prompt_version)
                origin, last = prior_origin(prior, choice), body
            if (origin, expansion, last) != (request.origin, request.expansion, request.previous_body):
                raise ValueError("invalid_history")
        body = json.loads(request.body)
        return cls(
            body["input"], body["instructions"], body["text"]["format"]["schema"],
            request.prompt_version, request.expansion_options, request.round_number, request.feedback,
            request.origin, request.catalog_fingerprint, request.comparison_pairs, request.match_outputs,
            request.quantity_pairs,
        )

    def checked_schema(self) -> dict:
        return self.schema


@dataclass(frozen=True, repr=False, kw_only=True)
class ModelDispatch:
    """部署独占的配置。allowed 可重复调用，reserve 原子预留一次，settle 只按适配器回执核账。"""

    deployment: str
    max_output_tokens: int
    allowed: Callable[[ModelRequest], bool]
    replay: Callable[[ModelRequest], RecordedProposal | None] | None = None
    reserve: Callable[[ModelRequest], object | None] | None = None
    settle: Callable[[object, ModelAttempt], bool | None] | None = None
    api_key: Callable[[], str] | None = None
    record: Callable[[ModelRequest, dict], None] | None = None
    timeout: float = 30
    prompt_version: str = V6
    allow_expand: bool = False
    observe: Callable[[ModelReceipt], None] | None = None

    def __post_init__(self) -> None:
        online = (self.reserve, self.settle, self.api_key)
        if (
            type(self.deployment) is not str or not self.deployment.strip() or not callable(self.allowed)
            or type(self.prompt_version) is not str or self.prompt_version not in MEASURE_VERSIONS
            or type(self.allow_expand) is not bool or self.allow_expand and self.prompt_version not in DISCOVERY_VERSIONS
            or self.observe is not None and not callable(self.observe)
            or type(self.max_output_tokens) is not int
            or not MIN_OUTPUT_TOKENS <= self.max_output_tokens <= MAX_OUTPUT_TOKENS
            or (self.replay is None and not all(map(callable, online)))
            or any(iscoroutinefunction(f) for f in (*online, self.allowed, self.replay, self.record, self.observe))
            or (self.record is not None and (not callable(self.record) or self.replay is not None))
            or (self.replay is not None and (not callable(self.replay) or any(f is not None for f in online)))
        ):
            raise ValueError("需要明确选择受信回放或完整的外发授权与台账")

    def _encode(self, packet: MentionInput) -> bytes:
        """复用适配器的版本、指令和声明核验，同一份输入应得到相同的完整 UTF-8 请求。"""
        body = request_body(packet, self.max_output_tokens, prompt_version=self.prompt_version)
        return json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()

    def preview(
        self, access: DeliveryAccess, task: InitialTask, packet: MentionInput, *,
        previous: ModelRequest | None = None, reply: dict | None = None,
    ) -> ModelRequest:
        """只构造待核准报文。后包须由本次目录和上一轮解包后的原始选择生成。"""
        sdk = task.access
        if (
            task.task_id != access.owner.run_id or task.authorization != access.authorization
            or sdk._application != access.owner.application or sdk._ontology != access.owner.ontology
            or sdk.stop or sdk.release is None or str(sdk.release) != task.release
            or not sdk.time_zone or sdk.time_zone != task.zone or not task.revision
            or json.loads(packet.question)["question"] != task.question
        ):
            raise PermissionError("提议未绑定本次访问")
        raw = self._encode(packet)
        request = ModelRequest(access, task.revision, self.deployment, task.release, task.zone, self.prompt_version, raw)
        if self.prompt_version in DISCOVERY_VERSIONS:
            if type(packet) is not DiscoveryInput or packet.can_expand and not self.allow_expand:
                raise PermissionError("当前配置未核准发现报文")
            request = replace(
                request, expansion_options=packet.expansion_options, comparison_pairs=packet.comparison_pairs,
                match_outputs=packet.match_outputs, quantity_pairs=packet.quantity_pairs,
            )
            if self.prompt_version in BOUNDED_VERSIONS:
                return self._bounded_request(request, packet, previous, reply)
            if packet.round_number == 2:
                if (
                    not self.allow_expand or type(previous) is not ModelRequest
                    or previous != replace(request, body=previous.body, expansion_options=previous.expansion_options)
                    or type(reply) is not dict or "expand" not in reply
                ):
                    raise PermissionError("补表未绑定本次首包与选择")
                first = _Packet.from_request(previous)
                prior = json.loads(first.question)
                if (
                    prior["question"] != task.question or previous.body != self._encode(first)
                    or not valid_discovery_reply(
                        reply, max_mentions=packet.max_mentions,
                        candidates=CandidateLimits(packet.max_candidates, len(prior["names"])),
                        can_expand="anyOf" in first.schema["properties"]["choice"], prompt_version=self.prompt_version,
                        question=first.question, expansion_options=first.expansion_options,
                        comparison_pairs=first.comparison_pairs, match_outputs=first.match_outputs,
                        quantity_pairs=first.quantity_pairs,
                    )
                ):
                    raise PermissionError("补看选择不在首包许可内")
                return replace(
                    request, round_number=2, previous_body=previous.body,
                    expansion=expansion_pairs(reply["expand"], prompt_version=self.prompt_version),
                )
        if previous is not None or reply is not None:
            raise PermissionError("首包不得继承其他提议")
        return request

    def _bounded_request(
        self, request: ModelRequest, packet: DiscoveryInput, previous: ModelRequest | None, reply: dict | None,
    ) -> ModelRequest:
        """上一轮的操作或合法提议才可触发当前包。即使选项导向相同名称，也不能替换触发原件。"""
        number = packet.round_number
        if type(packet.catalog_fingerprint) is not bytes or len(packet.catalog_fingerprint) != 32:
            raise PermissionError("发现请求缺少目录依据")
        request = replace(request, catalog_fingerprint=packet.catalog_fingerprint)
        if number == 1:
            if previous is not None or reply is not None or packet.origin != b"":
                raise PermissionError("首包不得继承其他提议")
            return request
        if (
            not self.allow_expand or type(previous) is not ModelRequest or type(reply) is not dict
            or type(previous.round_number) is not int or previous.round_number != number - 1
            or previous.scope != request.scope
        ):
            raise PermissionError("探索轮次或访问范围不一致")
        prior = _Packet.from_request(previous)
        if self.prompt_version == V38 and (
            request.body == previous.body or any(request.body == body for body, _ in previous.history)
        ):
            # 轮次和来源摘要只留在本地。即使它们变了，模型收到同一份报文也没有新的选择依据。
            raise PermissionError("同一任务已请求过这份提议")
        refs = prior.schema["$defs"]["_Fragment"]["properties"]["candidates"]
        expanding = "expand" in reply
        if (
            previous.body != self._encode(prior)
            or json.loads(prior.question)["question"] != json.loads(packet.question)["question"]
            or not valid_discovery_reply(
                reply, max_mentions=packet.max_mentions,
                candidates=CandidateLimits(refs["maxItems"], refs["items"]["maximum"]),
                can_expand=bool(prior.expansion_options), prompt_version=request.prompt_version, question=prior.question,
                # 触发补包的原始选择受上一包声明约束，换表后不能借用本包恢复的多选额度。
                expansion_options=prior.expansion_options, feedback=prior.feedback,
                comparison_pairs=prior.comparison_pairs, match_outputs=prior.match_outputs,
                quantity_pairs=prior.quantity_pairs,
            )
            # 第十八版起，关闭补看后只允许就本表已提交的目标纠错，不重开探索或补问缺项。
            or previous.feedback in FINISH_FEEDBACK and (
                request.prompt_version not in CONCISE_VERSIONS or packet.can_expand
                or packet.feedback == "missing" or not reply.get("goals")
            )
            or expanding != (packet.feedback in (None, *EXPANSION_FEEDBACK))
            or packet.feedback in FINISH_FEEDBACK and packet.operations == ("unknown",)
            or packet.feedback is not None and (
                packet.question != prior.question or packet.comparison_pairs != prior.comparison_pairs
                or packet.match_outputs != prior.match_outputs or packet.quantity_pairs != prior.quantity_pairs
            )
            or type(packet.origin) is not bytes or packet.origin != prior_origin(prior, reply)
        ):
            raise PermissionError("探索请求未绑定上次选择")
        return replace(
            request, round_number=number, previous_body=previous.body,
            expansion=expansion_pairs(reply["expand"], prompt_version=request.prompt_version) if expanding else (),
            history=(*previous.history, (previous.body, choice_bytes(reply))),
            feedback=packet.feedback, origin=packet.origin,
        )

    def bind(
        self, access: DeliveryAccess, session: FirstLookup, grant: MentionGrant, *, max_names: int, max_bytes: int,
    ) -> MeasureGoals | PathGoals | DiscoveryGoals:
        """每次访问单独保留本轮资格。待答时不保存绑定对象，改问获得新修订和受限余量。"""
        visit = _Proposal(self, access, session, grant, grant.task)
        options = dict(
            task=grant.task, model=visit.propose, allowed=visit.permits, max_names=max_names, max_bytes=max_bytes,
        )
        if self.prompt_version in DISCOVERY_VERSIONS:
            return DiscoveryGoals(**options, allow_expand=self.allow_expand, prompt_version=self.prompt_version)
        return (PathGoals if self.prompt_version == V7 else MeasureGoals)(**options)

    def _observe(
        self, access: DeliveryAccess, revision: str, number: int, reason: str, *,
        attempt: ModelAttempt | None = None, elapsed_ms: int | None = 0,
    ) -> None:
        """仅在发生派发、回放或明确拒绝时通知受信端。诊断失败不能改动账目或吞掉传输取消。"""
        active = observing(access)
        if self.observe is None and active is None:
            return
        receipt = ModelReceipt(
            access.owner.run_id, revision, self.prompt_version, number, "replay" if self.replay is not None else "send",
            attempt.sent if attempt else False, reason, attempt.elapsed_ms if attempt and attempt.sent else elapsed_ms,
            attempt.usage if attempt else None,
        )
        if active is not None:
            try:
                active.observed(
                    revision, self.prompt_version, number, receipt.mode, receipt.sent, reason, receipt.elapsed_ms,
                    attempt.actual_model if attempt else None,
                )
            except (Exception, CancelledError):
                active.failed = True
        if self.observe is None:
            return
        try:
            result = self.observe(receipt)
            if iscoroutine(result):
                result.close()
        except (Exception, CancelledError):
            pass

    def _send(self, request: ModelRequest, current: Callable[[], bool]) -> Awaitable[dict]:
        """同步预留后立即构造单次适配器。返回协程前拒绝不扣任务次数，结算不明不重试。"""
        def report(reason: str, attempt: ModelAttempt | None = None) -> None:
            self._observe(request.access, request.revision, request.round_number, reason, attempt=attempt)

        try:
            ticket = self.reserve(request)
            if isawaitable(ticket):
                if iscoroutine(ticket):
                    ticket.close()
                raise RuntimeError("工作台需要同步预留")
        except (Exception, CancelledError) as error:
            report("cancelled" if isinstance(error, CancelledError) else "reservation_unknown")
            raise
        if ticket is None or ticket is False:
            report("model_budget")
            raise ModelBudgetExceeded
        adapter = None

        def settle(reason: str | None = None) -> bool:
            # 结算异常不能覆盖传输取消。台账端保留未结预留，另凭原票据核对。
            attempt = adapter.attempt if adapter else ModelAttempt(reason="not_started", prompt_version=request.prompt_version)
            try:
                result = self.settle(ticket, attempt)
                if iscoroutine(result):
                    result.close()
                settled = result is None or result is True
            except Exception:
                settled = False
            outcome = reason or attempt.reason
            report(outcome if settled or outcome == "cancelled" else "settlement_unknown", attempt)
            return settled

        try:
            packet = _Packet.from_request(request)
            adapter = ResponsesMentions(
                api_key=self.api_key(), input_budget=CONTEXT_WINDOW, output_budget=self.max_output_tokens,
                max_output_tokens=self.max_output_tokens, timeout=self.timeout, prompt_version=request.prompt_version,
            )
            if not current():
                raise PermissionError("本次提议许可已失效")
            pending = adapter(packet)
        except (Exception, CancelledError) as error:
            reason = "not_authorized" if isinstance(error, PermissionError) else None
            settle("cancelled" if isinstance(error, CancelledError) else reason)
            raise

        async def send() -> dict:
            try:
                result = await pending
            except (Exception, CancelledError):
                settle()
                raise
            if not settle():
                raise RuntimeError("模型用量结算状态不明")
            # 只记录已通过适配器协议核验的原提议。记录方不得改写本次结果，重放仍要从头核准。
            if self.record is not None and current():
                try:
                    self.record(deepcopy(request), deepcopy(result))
                except Exception:
                    pass
            return result

        return send()


@dataclass(repr=False)
class _Proposal:
    """一次独占访问的提议。核权可重复，实际调用只接受本轮已核准的同一报文，失败不重发。"""

    dispatch: ModelDispatch
    access: DeliveryAccess
    session: FirstLookup
    grant: MentionGrant
    task: InitialTask
    active: bool = True
    payload: str | None = None
    packets: list[DiscoveryInput] = field(default_factory=list)
    requests: list[ModelRequest] = field(default_factory=list)
    started: int = 0
    choice: dict | None = None
    source: DeliveryAccess | None = None

    def _approve(self, packet: DiscoveryInput) -> bool:
        """逐轮核对原件。登记下一包之前须已收到上一轮的真实选择。"""
        if type(packet) is not DiscoveryInput or type(packet.round_number) is not int:
            return False
        number = packet.round_number
        maximum = discovery_round_limit(self.dispatch.prompt_version)
        if number == len(self.packets) + 1:
            if (
                number > maximum or number > 1 and (self.choice is None or self.started != number - 1)
                or self.grant.calls_left < 1
                or packet.can_expand and self.grant.calls_left < 2
            ):
                return False
            request = self.dispatch.preview(
                self.access, self.task, packet, previous=self.requests[-1] if number > 1 else None, reply=self.choice,
            )
            self.packets.append(replace(packet))
            self.requests.append(request)
        if not 1 <= number <= len(self.packets) or self.packets[number - 1] != packet:
            return False
        # 每轮预留及发送前也重核全部前包，不能把之前的一次核准当成可转让的许可。
        return all(self.dispatch.allowed(r) is True for r in self.requests[:number])

    def permits(self, subject: InitialTask, part: str | DiscoveryInput) -> bool:
        """旧版先核小表再核派发字节。按需发现每次按完整报文核准，一次失效后不能重新取得资格。"""
        if not self.active:
            return False
        self.active = False
        try:
            if subject is not self.task or subject is not self.session.view or subject is not self.grant.task:
                return False
            if self.grant.allow_question is not True or self.session.check():
                return False
            if self.dispatch.prompt_version in DISCOVERY_VERSIONS:
                allowed = self._approve(part)
            else:
                if self.payload is None:
                    self.payload = part
                allowed = part == self.payload and (not self.requests or self.dispatch.allowed(self.requests[0]) is True)
            self.active = allowed and self.grant.allow_question is True and self.session.check() is None
            return self.active
        finally:
            if not self.active and (
                not self.started or self.choice is not None and getattr(part, "round_number", 0) > self.started
            ):
                self.dispatch._observe(self.access, self.task.revision, self.started + 1, "not_authorized")

    def propose(self, packet: MentionInput) -> Awaitable[dict]:
        """先同步核准、预留，交出待执行调用后由原名称端口扣次。确认不进入本端口。"""
        discovery = self.dispatch.prompt_version in DISCOVERY_VERSIONS
        if discovery:
            if self.started >= len(self.packets) or packet != self.packets[self.started]:
                raise PermissionError("提议轮次或报文未核准")
        elif self.started:
            raise ModelBudgetExceeded
        else:
            self.requests.append(self.dispatch.preview(self.access, self.task, packet))

        def current() -> bool:
            return self.permits(self.task, packet if discovery else packet.question)

        if not current():
            raise PermissionError("未获准使用本次提议")
        request = self.requests[self.started]
        self.started += 1
        self.choice = None
        pending = self._replay(request) if self.dispatch.replay is not None else self.dispatch._send(request, current)

        async def receive() -> dict:
            # 只有实际等待才记录，整包核权、预览和预留拒绝都不会进入这里。
            if active := observing(self.access):
                try:
                    active.propose(request.round_number, request.feedback)
                except (Exception, CancelledError):
                    active.failed = True
            result = await pending
            if discovery and type(result) is dict and (
                request.prompt_version in BOUNDED_VERSIONS or packet.can_expand and "expand" in result
            ):
                # 冻结适配器或回放交回的选择。上层核验用的字典不能回头改写后包的核准依据。
                self.choice = deepcopy(result)
            return result

        return receive()

    async def _replay(self, request: ModelRequest) -> dict:
        """回放可以来自另一次同权试验。各轮原件必须来自那次试验的同一会话和任务。"""
        try:
            started = perf_counter()
        except (Exception, CancelledError):
            started = None
        reason = "replay_error"
        try:
            record = self.dispatch.replay(request)
            if record is None:
                reason = "replay_missing"
                raise PermissionError("缺少原提议")
            if (
                type(record) is not RecordedProposal or not request.matches(record.request)
                or self.source is not None and record.request.access != self.source
            ):
                reason = "replay_mismatch"
                raise PermissionError("原提议与本次访问不匹配")
            self.source = record.request.access
            reply = deepcopy(record.proposal)
            reason = "replayed"
            if self.packets:
                packet = self.packets[-1]
                # 回放与在线解包只记录协议结果。原词及所求是否成立仍在应用端判断。
                reason = discovery_failure(
                    reply, max_mentions=packet.max_mentions,
                    candidates=CandidateLimits(packet.max_candidates, packet.count), can_expand=packet.can_expand,
                    prompt_version=packet.prompt_version, question=packet.question,
                    expansion_options=packet.expansion_options, feedback=packet.feedback,
                    comparison_pairs=packet.comparison_pairs, match_outputs=packet.match_outputs,
                    quantity_pairs=packet.quantity_pairs,
                ) or "replayed"
            return reply
        except CancelledError:
            reason = "cancelled"
            raise
        finally:
            # 时钟故障仅限排查侧。原件是否可用、是否取消均由上面实际的回放决定。
            try:
                elapsed = round((perf_counter() - started) * 1000) if started is not None else None
            except (Exception, CancelledError):
                elapsed = None
            self.dispatch._observe(
                self.access, self.task.revision, request.round_number, reason, elapsed_ms=elapsed,
            )
