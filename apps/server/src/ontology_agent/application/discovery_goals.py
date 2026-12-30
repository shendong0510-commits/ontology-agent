"""在同一次授权访问内预览、签发和核实提议。第十四版起按当前实际选择继续查定义或本地纠错。"""

import json
from collections.abc import Callable
from dataclasses import astuple, dataclass, replace
from hashlib import sha256

from ontology_agent.adapters.models.available import ROUTE_TARGET
from ontology_agent.adapters.models.protocol import (
    BOUNDED_VERSIONS, CONCISE_VERSIONS, DECLARED_VERSIONS, DISCOVERY_VERSIONS, EXECUTABLE_VERSIONS, EXPANSION_FEEDBACK,
    FINISH_FEEDBACK, FINISH_NO_CHANGE, FINISH_TOO_BROAD, FINISH_VERSIONS, NARROW_VERSIONS,
    COMPARISON_VERSIONS, ELIGIBLE_VERSIONS, OBJECT_VERSIONS, SCOPED_VERSIONS, UNIFIED_VERSIONS, V8, V38,
    CandidateLimits, discovery_round_limit, valid_discovery_reply,
)
from ontology_agent.agent.grounding import usable

from .bounded_discovery import CheckedChoice, Visit, _registered, check_choice, requirements, route_requirements
from .discovery_names import prepare_projection, project_discovery
from .discovery_protocol import DiscoveryInput, prior_origin
from .first_lookup import FirstLookup
from .grounding import InitialTask
from .local_names import LocalRef
from .measure_goals import MeasureCatalog, MeasurePreview, _preview_catalog
from .mention_proposals import MentionGrant
from .visible_mentions import _NameAccess


@dataclass(frozen=True, repr=False)
class DiscoveryPreview:
    """宿主只核准 packet。原件、完整目录指纹和稳定表仅供本地重新装配，不得交给模型。"""

    packet: DiscoveryInput
    refs: tuple[LocalRef, ...]
    original: MeasurePreview
    max_names: int
    max_bytes: int
    max_candidates: int
    allow_expand: bool
    calls_before: int
    fingerprint: bytes
    history: tuple[Visit, ...] = ()

    @property
    def payload(self) -> str:
        return self.packet.question


def _valid(packet: DiscoveryInput, raw: object) -> bool:
    return valid_discovery_reply(
        raw, max_mentions=packet.max_mentions, candidates=CandidateLimits(packet.max_candidates, packet.count),
        can_expand=packet.can_expand, prompt_version=packet.prompt_version, question=packet.question,
        expansion_options=packet.expansion_options, feedback=packet.feedback, comparison_pairs=packet.comparison_pairs,
        match_outputs=packet.match_outputs, quantity_pairs=packet.quantity_pairs,
    )


def _catalog(session: FirstLookup, grant: MentionGrant, catalog: MeasureCatalog) -> bytes:
    """回放可在新访问里核对整个目录。只忽略登记顺序，不忽略未展示的列、依赖或权限变化。"""
    rows = sorted(session.directory.items, key=lambda row: (row["kind"], row["id"], row["version"]))
    declarations = [
        dict(item.definition, requires=sorted(item.definition["requires"], key=lambda r: (r["kind"], r["id"])))
        for item in sorted(catalog.items, key=lambda m: m.ref)
    ]
    data = (
        rows, sorted(grant.kinds), session.allow_trial, session.access.measure_tool,
        catalog.state, sorted(catalog.missing), declarations,
    )
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).digest()


def _snapshot(preview: DiscoveryPreview) -> bytes:
    """补表可能使用首表以外的行。未出现在首表内的方向、竞争和状态变化也使预览失效。"""
    session, packet, refs = preview.original.session, preview.packet, preview.refs
    data = (session.allow_trial, session.access.measure_tool, session.directory.items)
    # 旧版保留原摘要。新版也核对实际版号、限额和每个临时号对应的原件，防止重排后借号补看。
    if packet.prompt_version != V8:
        fields = astuple(packet)[:8 if packet.prompt_version in SCOPED_VERSIONS else 7]
        data += (fields, tuple(astuple(ref) for ref in refs))
    if packet.prompt_version in BOUNDED_VERSIONS:
        # 预览只供这一次本地访问。跨任务回放另比对稳定目录摘要和各包的授权、选择链。
        task = session.view
        data += (
            id(session), id(session.directory), id(preview.original.grant), id(task), task.task_id, task.revision,
            task.authorization, task.question, task.release, task.zone, preview.max_names, preview.max_bytes,
            preview.max_candidates, preview.allow_expand, preview.calls_before, tuple(astuple(v) for v in preview.history),
            packet.feedback, packet.origin.hex(), packet.catalog_fingerprint.hex(),
        )
    if packet.prompt_version in COMPARISON_VERSIONS:
        data += (packet.comparison_pairs,)
    if packet.prompt_version in OBJECT_VERSIONS:
        data += (packet.match_outputs,)
    if packet.prompt_version in ELIGIBLE_VERSIONS:
        data += (packet.quantity_pairs,)
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).digest()


def _visible(session: FirstLookup) -> dict:
    directory = session.directory
    return {
        r: row for r, row in zip(directory.refs, directory.items, strict=True)
        if usable(row.get("status"), session.allow_trial)
    }


def _offered(selection):
    """旧版未声明的资格补 None，已经核准但没有可用选项时保留空元组。"""
    return selection + (None,) * (6 - len(selection))


def _build(
    session: FirstLookup, grant: MentionGrant, catalog: MeasureCatalog, max_names: int, max_bytes: int,
    allow_expand: bool, *, first: DiscoveryPreview | None = None, requests: list[dict] | list[str] | None = None,
    prompt_version: str = V8,
) -> DiscoveryPreview | str:
    """预览和实际派发共用同一投影。第十四版起首包之后只能通过核实当前选择换表。"""
    if type(allow_expand) is not bool or type(session.max_candidates) is not int or session.max_candidates < 1:
        return "limit"
    if (first is None) != (requests is None) or first and first.packet.prompt_version != prompt_version:
        return "stale"
    if first is not None and prompt_version in BOUNDED_VERSIONS:
        if (
            first.original.session is not session or first.original.grant is not grant
            or first.original.catalog is not catalog or first.allow_expand is not allow_expand
            or first.max_names != max_names or first.max_bytes != max_bytes
        ):
            return "stale"
        return preview_expansion(first, {"expand": requests})
    # 选择入口概况前先核实本轮是否真的能补看。最后仅对有省略的首表开放补看分支。
    expandable = first is None and allow_expand and grant.calls_left >= 2
    selection = project_discovery(
        session.view.question, _visible(session), grant.kinds, catalog.items, max_names, max_bytes,
        partial=catalog.state in ("unavailable", "missing"), can_expand=expandable,
        first=first.refs if first else (), requests=requests, prompt_version=prompt_version, with_options=True,
        can_revisit=prompt_version != V38 or grant.calls_left >= 3,
    )
    if isinstance(selection, str):
        return selection
    payload, refs, options, pairs, matches, quantities = _offered(selection)
    can_expand = bool(options) if prompt_version in SCOPED_VERSIONS else expandable and json.loads(payload)["partial"]
    packet = DiscoveryInput(
        payload, grant.max_mentions, min(session.max_candidates, len(refs)), len(refs), 2 if first else 1, can_expand,
        prompt_version=prompt_version, expansion_options=options,
        catalog_fingerprint=_catalog(session, grant, catalog) if prompt_version in BOUNDED_VERSIONS else b"",
        comparison_pairs=pairs, match_outputs=matches, quantity_pairs=quantities,
    )
    preview = DiscoveryPreview(
        packet, refs, MeasurePreview(payload, session, grant, grant.kinds, catalog, prompt_version),
        max_names, max_bytes, session.max_candidates, allow_expand, grant.calls_left, b"",
    )
    return replace(preview, fingerprint=_snapshot(preview))


async def preview_discovery(
    session: FirstLookup, grant: MentionGrant, *, allow_expand: bool = False, max_names: int = 16, max_bytes: int = 4096,
    prompt_version: str = V8,
) -> DiscoveryPreview | str:
    """取本次获准目录和发布口径，供部署核对首包。不调用模型、不消耗模型次数。"""
    if type(prompt_version) is not str or prompt_version not in DISCOVERY_VERSIONS:
        return "invalid_config"
    catalog = await _preview_catalog(session, grant, max_names, max_bytes)
    if isinstance(catalog, str):
        return catalog
    return _build(session, grant, catalog, max_names, max_bytes, allow_expand, prompt_version=prompt_version)


def preview_expansion(first: DiscoveryPreview, reply: dict) -> DiscoveryPreview | str:
    """按首包的完整补看请求独立组表。可在首包派发前试装，也可在收到首轮回复后试装。"""
    if type(first) is not DiscoveryPreview or type(first.original) is not MeasurePreview:
        return "stale"
    packet, original = first.packet, first.original
    if type(packet) is DiscoveryInput and packet.prompt_version in BOUNDED_VERSIONS:
        if type(reply) is not dict or "expand" not in reply:
            return "invalid_proposal"
        return preview_next(first, reply)
    if (
        type(packet) is not DiscoveryInput or packet.round_number != 1 or not packet.can_expand
        or not _valid(packet, reply) or "expand" not in reply
    ):
        return "invalid_proposal"
    session, grant = original.session, original.grant
    if stop := session.check():
        return stop
    if grant.allow_question is not True or grant.kinds != original.kinds:
        return "not_authorized"
    if type(grant.calls_left) is not int or grant.calls_left < 1:
        return "model_budget"
    if (
        original.version != packet.prompt_version or original.payload != packet.question or not first.allow_expand
        or session.view is not grant.task or grant.max_mentions != packet.max_mentions
        or first.calls_before < 2 or grant.calls_left not in (first.calls_before, first.calls_before - 1)
        or session.max_candidates != first.max_candidates or session.access.data_snapshot is not None
        or session.directory is None or _snapshot(first) != first.fingerprint
        or not original.catalog.current(session)
    ):
        return "stale"
    return _build(
        session, grant, original.catalog, first.max_names, first.max_bytes, first.allow_expand,
        first=first, requests=reply["expand"], prompt_version=packet.prompt_version,
    )


def _current(preview: DiscoveryPreview) -> str | None:
    """独立预览不扣次，在线访问已逐次扣减。两边都按首包额度计算下一包的实际余量。"""
    original, packet = preview.original, preview.packet
    session, grant = original.session, original.grant
    if stop := session.check():
        return stop
    if grant.allow_question is not True or grant.kinds != original.kinds:
        return "not_authorized"
    if (
        original.version != packet.prompt_version or packet.prompt_version not in BOUNDED_VERSIONS
        or original.payload != packet.question
        or packet.round_number != 1 + len(preview.history)
        or not 1 <= packet.round_number <= discovery_round_limit(packet.prompt_version)
        or session.view is not grant.task or type(grant.max_mentions) is not int or grant.max_mentions != packet.max_mentions
        or type(session.max_candidates) is not int or session.max_candidates != preview.max_candidates
        or session.directory is None or session.access.data_snapshot is not None
        or not _registered(session.view, session.directory) or not original.catalog.current(session)
        or _snapshot(preview) != preview.fingerprint
        or _catalog(session, grant, original.catalog) != packet.catalog_fingerprint
    ):
        return "stale"
    initial = preview.calls_before + len(preview.history)
    if type(grant.calls_left) is not int or grant.calls_left not in (
        initial, preview.calls_before, preview.calls_before - 1,
    ):
        return "model_budget"
    return None


def _repeated(
    current: DiscoveryPreview, refs: tuple[LocalRef, ...], options: tuple[str, ...], *, overview: bool = False,
) -> bool:
    """一张表的定义和可选操作一起核对。重排编号没有进展，回到概况改选则可能有不同入口。"""
    def offered(table, codes):
        # 只在本地判重时解开临时号。签发仍保留模型看到的顺序和实际点选原件。
        return {
            (kind, table[int(n) - 1] if n else None)
            for kind, _, n in (code.partition("/") for code in codes)
        }

    table = set(refs)
    if current.packet.prompt_version not in FINISH_VERSIONS:
        # 旧版按当时签发的入口顺序判重，保留既有回放。
        return any(table == set(v.refs) and (not options or options == v.options) for v in current.history)
    # 本次点回具体定义并关闭展开时，只有旧表也已关闭才算重复。概览导航仍按原规则核对增量。
    reject_seen_table = not options and (current.packet.prompt_version not in EXECUTABLE_VERSIONS or overview)
    choices = offered(refs, options)
    return table == set(current.refs) or any(
        table == set(v.refs) and (reject_seen_table or choices == offered(v.refs, v.options))
        for v in current.history
    )


def _projection_args(current: DiscoveryPreview, visible: dict, tables: tuple, remaining: int) -> dict:
    """实际换表与本地试投按同一轮次结算，最后一次只可提交，不能再用来换表。"""
    original = current.original
    return dict(
        question=original.session.view.question, rows=visible, kinds=original.kinds, items=original.catalog.items,
        max_names=current.max_names, max_bytes=current.max_bytes,
        partial=original.catalog.state in ("unavailable", "missing"),
        can_expand=remaining >= 2, first=current.refs, prompt_version=current.packet.prompt_version, with_options=True,
        seen_before=frozenset().union(*tables), can_revisit=remaining >= 3, prior_tables=tables,
    )


def _effective_options(current: DiscoveryPreview, visible: dict, tables: tuple, remaining: int) -> tuple[str, ...]:
    """仅在超限后试投本表单项。重选会占一轮，刚受阻的表也要参与历史和概况重访判断。"""
    project = prepare_projection(
        **_projection_args(current, visible, (*tables, current.refs), remaining - 1), feedback="too_broad",
    )
    if isinstance(project, str):
        return ()
    return tuple(
        code for code in current.packet.expansion_options
        if not isinstance(selection := project([code]), str)
        and not _repeated(current, selection[1], selection[2], overview=code == "overview")
    )


def _next(
    current: DiscoveryPreview, choice: dict,
) -> DiscoveryPreview | CheckedChoice | str:
    """按实际回包计算唯一的后继。只有本次表核准的操作或本地确定的缺口能触发下一轮。"""
    packet, original = current.packet, current.original
    session, catalog = original.session, original.catalog
    if packet.prompt_version in BOUNDED_VERSIONS:
        if stop := _current(current):
            return stop
    if not _valid(packet, choice):
        return "invalid_proposal"
    if "expand" in choice and packet.prompt_version not in BOUNDED_VERSIONS:
        return preview_expansion(current, choice)
    visible = _visible(session)
    question = session.view.question
    rounds = discovery_round_limit(packet.prompt_version)
    remaining = min(rounds - packet.round_number, current.calls_before - 1) if current.allow_expand else 0
    prior_feedback = {v.feedback for v in current.history if v.feedback and set(v.refs) == set(current.refs)}
    required, comparison, feedback = (), None, None
    options = packet.expansion_options
    if "expand" in choice:
        if remaining < 1:
            return "model_budget"
        # 已见定义可在新表共现。旧表仅用于识别回访，不能用来解释本轮临时号。
        tables = tuple(v.refs for v in current.history)
        selection = project_discovery(
            **_projection_args(current, visible, tables, remaining),
            requests=choice["expand"], feedback=packet.feedback,
        )
        if not isinstance(selection, str):
            payload, refs, options, pairs, matches, quantities = _offered(selection)
            if _repeated(current, refs, options, overview=choice["expand"] == ["overview"]):
                selection = "no_new_names"
        if isinstance(selection, str):
            # 第三十五版概况可显示整组输出和结果。模型可主动选择，但补看失败并不证明范围已齐。
            concrete = ("property", "linkType")
            if packet.prompt_version not in ELIGIBLE_VERSIONS:
                concrete += ("output", "result")
            retry = selection == "limit" and remaining >= 2 and not prior_feedback
            if retry and packet.prompt_version in NARROW_VERSIONS:
                options = _effective_options(current, visible, tables, remaining)
            if retry and options:
                # 还来得及缩小范围、查看新表并提交。
                feedback = "too_broad"
            elif (
                packet.prompt_version in FINISH_VERSIONS and selection in ("limit", "no_new_names")
                and packet.operations != ("unknown",)
                and (packet.prompt_version not in UNIFIED_VERSIONS or any(
                    row["kind"] in concrete for row in json.loads(packet.question)["names"]
                ))
            ):
                # 允许主动选口径；补看失败不能反过来要求从没有关系、列或输出的概览提交。
                feedback = FINISH_TOO_BROAD if selection == "limit" else FINISH_NO_CHANGE
            else:
                return selection
    else:
        if not choice["goals"]:
            return "unresolved"
        result = check_choice(packet, choice, question, current.refs, visible, catalog.items)
        if packet.prompt_version not in BOUNDED_VERSIONS:
            return result
        if isinstance(result, CheckedChoice):
            # 本地可以从完整目录补出唯一关系，但不能借此绕过本次提议允许的定义种类。
            if (packet.prompt_version in OBJECT_VERSIONS and "linkType" not in original.kinds
                    and any(g.paths for g in result.goals)):
                return "not_authorized"
            if packet.prompt_version == V38:
                required = route_requirements(result, packet, question, current.refs, visible)
                if required:
                    result = ROUTE_TARGET
        if isinstance(result, CheckedChoice):
            history = current.history
            if history and history[-1].comparison and history[-1].refs == current.refs:
                result = history[-1].corrected(result, packet, question, visible)
                if isinstance(result, str):
                    return result
                history = history[:-1]
            if not all(v.preserved(result, packet.prompt_version, question, visible) for v in history):
                return "inline_batch"
            # 显式跟进先由缺项承载，须等主项取得实际对象后再查，重复询问模型不会得到这些键。
            missing = any(g.operation == "unknown" and g.gap == "missing" and not g.intent for g in result.goals)
            if not missing or not packet.can_expand or remaining < 2 or prior_feedback:
                return result
            if packet.prompt_version in DECLARED_VERSIONS:
                # 只省去对同一次问的重复提议。保留模型的原始缺项，是否能补查仍须单独确认。
                from .followup_purpose import follows_result

                if follows_result(result, packet.prompt_version, question, visible, catalog.items):
                    return result
            feedback = "missing"
        else:
            # 缩小或结束补看时还没提交目标。第十八版起在原额度内保留首次真实纠错机会。
            if packet.prompt_version in CONCISE_VERSIONS:
                prior_feedback.difference_update(EXPANSION_FEEDBACK)
            # 第三十八版可就新缺口继续纠正。同表同一项反馈已经给过时，剩余额度不构成重发理由。
            if remaining < 1 or prior_feedback and (packet.prompt_version != V38 or result in prior_feedback):
                return result
            feedback = result
        if not required:
            required, comparison = requirements(packet, choice, question, current.refs, visible, catalog.items, result)

    if feedback:
        payload, refs = current.payload, current.refs
        if remaining < 2 or feedback in FINISH_FEEDBACK:
            options = ()
        pairs, matches, quantities = packet.comparison_pairs, packet.match_outputs, packet.quantity_pairs
    issued = replace(
        packet, question=payload, count=len(refs), max_candidates=min(current.max_candidates, len(refs)),
        round_number=packet.round_number + 1, can_expand=bool(options), expansion_options=options,
        feedback=feedback, origin=prior_origin(packet, choice), comparison_pairs=pairs, match_outputs=matches,
        quantity_pairs=quantities,
    )
    # 重新选择比较路线不能把用户要核实的任一项改成全部，或退成独立列表。
    combine = None
    if (packet.prompt_version in COMPARISON_VERSIONS and feedback == "inline_binding"
            and any("compare" in g for g in choice["goals"])):
        combine = choice["combine"]
    previous = Visit(current.refs, packet.expansion_options, feedback, required, comparison, combine)
    preview = replace(
        current, packet=issued, refs=refs, original=replace(original, payload=payload),
        calls_before=current.calls_before - 1, history=(*current.history, previous),
    )
    return replace(preview, fingerprint=_snapshot(preview))


def preview_next(current: DiscoveryPreview, choice: dict) -> DiscoveryPreview | str | None:
    """仅用本地原件和本轮 choice 预览下一包。None 表示完整提议已可绑定，字符串为停因。"""
    if (
        type(current) is not DiscoveryPreview or type(current.packet) is not DiscoveryInput
        or type(current.original) is not MeasurePreview or current.packet.prompt_version not in BOUNDED_VERSIONS
    ):
        return "stale"
    try:
        step = _next(current, choice)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        return "stale"
    return None if isinstance(step, CheckedChoice) else step


@dataclass(frozen=True, repr=False, kw_only=True)
class DiscoveryGoals(_NameAccess):
    """默认第八版。allowed 每次检查完整报文，model 每次只负责一轮请求或回放。"""

    allowed: Callable[[InitialTask, DiscoveryInput], bool]
    max_names: int = 16
    max_bytes: int = 4096
    allow_expand: bool = False
    preview: DiscoveryPreview | None = None
    prompt_version: str = V8
    packet_type = DiscoveryInput

    def permits(self, packet: DiscoveryInput) -> bool:
        """仅批准当前轮整包。核权回调故障时不得继续。"""
        try:
            return (
                type(packet) is DiscoveryInput and packet.prompt_version == self.prompt_version
                and self.prompt_version in DISCOVERY_VERSIONS and self.allowed(self.task, packet) is True
            )
        except Exception:
            return False

    def prepare_first(
        self, session: FirstLookup, grant: MentionGrant, catalog: MeasureCatalog,
    ) -> DiscoveryPreview | str:
        """预览本身不是许可。核对实际访问、原件和按当前限额重建的首包。"""
        current = _build(
            session, grant, catalog, self.max_names, self.max_bytes, self.allow_expand,
            prompt_version=self.prompt_version,
        )
        if self.preview is not None and self.preview != current:
            return "stale"
        return current

    async def propose(self, packet: DiscoveryInput, grant: MentionGrant) -> dict | str:
        """按这一轮的声明校验解包后的响应。空目标不代表需要补看。"""
        if type(packet) is not DiscoveryInput or packet.prompt_version != self.prompt_version:
            return "stale"
        # 先冻结这一轮的上限。即使替身在等待期间改写 packet，也不能扩大回复的解释范围。
        issued = replace(packet)
        raw = await self._send(packet, grant)
        if isinstance(raw, str):
            return raw
        if not _valid(issued, raw):
            return "invalid_proposal"
        return raw if "expand" in raw or raw["goals"] else "unresolved"
