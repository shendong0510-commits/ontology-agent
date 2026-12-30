"""从本次受信访问或离线回放取得名称提议。临时号只在当前报文解引用，补答只复核稳定依据。"""

import asyncio
import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from datetime import datetime
from hashlib import sha256

from ontology_agent.adapters.models.protocol import (
    DISCOVERY_VERSIONS, INLINE_VERSIONS, MEASURE_VERSIONS, OBJECT_VERSIONS, PATH_VERSIONS, RELATED_VERSIONS, V5,
)
from ontology_agent.adapters.platform import CatalogRef, DefinitionResult
from ontology_agent.adapters.platform._read import same_value
from ontology_agent.agent.grounding import usable
from ontology_agent.domain.selection import DefinitionRef

from .bounded_discovery import CheckedChoice, _identifier, _locate, _registered
from .discovery_goals import DiscoveryGoals, DiscoveryPreview, _next
from .first_lookup import FirstLookup
from .goal_intake import GoalIntake, _CheckedWords
from .grounding import InitialTask
from .local_goals import LocalGoals, ProposedGoal, ProposedPath, bind_goals, valid_dependencies
from .local_names import MeasureResultRef, source_ref
from .measure_goals import MeasureCatalog, MeasureGoals, MeasureWords, discover_measures
from .mention_proposals import MentionGrant
from .path_goals import PathGoals, bind_paths
from .proposed_scope import ProposedPhrase
from .value_mentions import ValueMention
from .visible_mentions import VisibleNames
from .workspace_progress import execution


@dataclass(frozen=True, repr=False, kw_only=True)
class NameProposal:
    """装配端独立核实原话、身份、发布和原名称表。allowed 须能随时收回这份提议的使用权。"""

    task: InitialTask
    directory: DefinitionResult
    table: Mapping[str | int, CatalogRef]
    proposal: dict
    allowed: Callable[[], bool]


type NameLoader = (
    Callable[[FirstLookup], NameProposal | None] | VisibleNames | LocalGoals | MeasureGoals | PathGoals | DiscoveryGoals
)


@dataclass(frozen=True, repr=False)
class NameBasis:
    """等待时只保留原词和稳定提议。指纹比较内容，取证仍须新访问签发原件。"""

    phrases: tuple[ProposedPhrase, ...]
    labels: frozenset[tuple[DefinitionRef, str, frozenset[str]]]
    goals: tuple[ProposedGoal, ...] = ()
    version: str | None = None
    fingerprint: bytes | None = None
    combine: str = "separate"
    # 按需发现按原文起点保留整批出现序号。核准端即使只处理部分词，也不重排或重编原序号。
    occurrences: tuple[tuple[int, int | None], ...] = ()

    @property
    def paths(self) -> tuple[ProposedPath, ...]:
        """按目标首次使用的顺序给出稳定路径，不保留回复中的临时表号。"""
        return tuple(dict.fromkeys(path for goal in self.goals for path in goal.paths))

    @property
    def single_step(self) -> bool:
        """旧核验器只处理本端或单条一步依赖，不能把两步或比较当作无关系的本端读取。"""
        # 即使从所求列描述了单值归属，编号端向外查也可能有多行，必须交集合计划核实。
        if self.version in OBJECT_VERSIONS and any(
            g.operation == "read" and g.paths and any(p.role == "reference" for p in g.support)
            for g in self.goals
        ):
            return False
        if self.version in DISCOVERY_VERSIONS and (
            len(self.goals) != 1 or any(
                goal.operation == "collect" or goal.expected is not None or goal.claims or goal.gap != "none"
                or isinstance(goal.target, MeasureResultRef) for goal in self.goals
            ) or any(not step.single_valued for path in self.paths for step in path.steps)
        ):
            return False
        return self.combine == "separate" and all(
            goal.operation != "compare" and (
                not goal.paths or len(goal.paths) == 1 and len(goal.paths[0].steps) == 1
            )
            for goal in self.goals
        )


def _fingerprint(
    session: FirstLookup, observed_at: datetime, rows: dict[CatalogRef, dict], kinds: tuple[str, ...],
    version: str, phrases: tuple[ProposedPhrase, ...], goals: tuple[ProposedGoal, ...], catalog: MeasureCatalog | None,
    combine: str, occurrences: tuple[tuple[int, int | None], ...],
) -> bytes:
    """同版也要重核口径内容、列归属、候选竞争和关系方向。忽略目录、批次和依赖清单的排列。"""
    task, access = session.view, session.access

    def encode(value):
        if isinstance(value, frozenset):
            return sorted(json.dumps(r, default=encode, sort_keys=True) for r in value)
        # 历史等待记录不含后来才引入的字段，不能把新增默认值算进旧版指纹。
        return {
            f.name: getattr(value, f.name) for f in fields(value)
            if (f.name != "paths" or version in PATH_VERSIONS)
            and (f.name != "inferred" or value.inferred)
            and (f.name not in ("claims", "single_valued") or version in DISCOVERY_VERSIONS)
            and (f.name not in ("intent", "depends_on") or version in RELATED_VERSIONS)
            and (f.name not in ("expected", "match_combine") or version in OBJECT_VERSIONS)
        }

    declarations = [
        dict(item.definition, requires=sorted(item.definition["requires"], key=lambda r: (r["kind"], r["id"])))
        for item in sorted(catalog.items, key=lambda m: m.ref)
    ] if catalog else []
    # 包括只出现在 goal.relation 中的边和每一项 support。仅比较 labels 无法识别同名换列或换边。
    data = (
        task.task_id, task.revision, task.authorization, task.question, observed_at.isoformat(),
        access._application, access._ontology, access.release, access.time_zone, session.allow_trial, sorted(kinds),
        version, phrases, goals, [rows[k] for k in sorted(rows)], declarations,
        (catalog.state, sorted(catalog.missing)) if catalog else None,
    )
    if version in PATH_VERSIONS:
        data += (combine,)
    if version in DISCOVERY_VERSIONS:
        data += (access.measure_tool, occurrences)
    return sha256(json.dumps(data, sort_keys=True, default=encode, ensure_ascii=False).encode()).digest()


def _parse(source: NameProposal, visible: dict[CatalogRef, dict], limit: int) -> tuple[ProposedPhrase, ...] | None:
    """离线回放整表核对原件身份。生成的追问、解释或指令不进入待答底稿。"""
    raw, table = source.proposal, source.table
    if type(raw) is not dict or raw.get("status") != "clarify" or not isinstance(table, Mapping):
        return None
    if (
        len(table) != len(visible) or any(not _identifier(k) for k in table)
        or {id(v) for v in table.values()} != {id(ref) for ref in visible}
    ):
        return None
    stable = {n: DefinitionRef(*ref) for n, ref in table.items()}
    return _locate(source.task.question, raw.get("phrases"), stable, limit, live=False)


async def proposed_words(
    session: FirstLookup, grant: MentionGrant, observed_at: datetime, *,
    load: NameLoader | None = None, retained: NameBasis | None = None,
) -> tuple[_CheckedWords, NameBasis] | GoalIntake:
    """本次访问只用一份提议。重开目录时不复用临时号，也不调用原提议端口。"""
    task, sdk = session.view, session.access
    discovery = type(load) is DiscoveryGoals
    local = type(load) in (LocalGoals, MeasureGoals, PathGoals, DiscoveryGoals)
    live = load if local or type(load) is VisibleNames else None
    kinds, limit, trial, candidates = grant.kinds, grant.max_mentions, session.allow_trial, session.max_candidates
    stopped = GoalIntake("stale", task.question, observed_at, ())
    if (
        session._proposal_started or session.check() or grant.task is not task
        or (load is None) == (retained is None) or sdk.data_snapshot is not None
        or retained is not None and type(retained) is not NameBasis
        or live is not None and live.task is not task
    ):
        return stopped
    session._proposal_started = True
    version = retained.version if retained else None
    if discovery:
        # 只信本次装配。各轮提议、等待及补答都沿用这一版，不从报文形状反推。
        version = live.prompt_version
        if type(version) is not str or version not in DISCOVERY_VERSIONS:
            return stopped
    combine = retained.combine if retained else "separate"
    occurrences = retained.occurrences if retained else ()
    if retained and (
        version not in (None, V5, *MEASURE_VERSIONS)
        or bool(retained.goals) != bool(version) or bool(retained.fingerprint) != bool(version)
        or not valid_dependencies(retained.goals)
        or (version not in OBJECT_VERSIONS or combine != "separate")
        and any(g.expected is not None for g in retained.goals)
        or version not in RELATED_VERSIONS and any(g.intent for g in retained.goals)
        or version not in PATH_VERSIONS and (combine != "separate" or retained.paths)
        or version not in DISCOVERY_VERSIONS and (
            occurrences or any(g.claims for g in retained.goals)
            or any(s.single_valued is not None for p in retained.paths for s in p.steps)
        )
    ):
        return stopped
    measure = type(load) in (MeasureGoals, PathGoals) or version in MEASURE_VERSIONS
    if (live or version) and (type(observed_at) is not datetime or observed_at.utcoffset() is None):
        return GoalIntake("invalid_time", task.question, observed_at, ())
    required = {"objectType", "property"} if live or version else {"objectType", "property", "linkType", "function"}
    if (
        grant.allow_question is not True or type(kinds) is not tuple or not required.issubset(kinds)
        or type(limit) is not int or limit < 1
    ):
        return GoalIntake("not_authorized", task.question, observed_at, ())
    if live and (type(grant.calls_left) is not int or grant.calls_left < 1):
        return GoalIntake("model_budget", task.question, observed_at, ())
    if stop := await session.open():
        return GoalIntake(stop, task.question, observed_at, ())
    directory = session.directory
    if not directory or directory.stop or not directory.items or not session.directory_zone(task.zone):
        return GoalIntake("incomplete", task.question, observed_at, ())
    if len(directory.refs) != len(directory.items):
        return stopped
    rows = dict(zip(directory.refs, deepcopy(directory.items), strict=True))
    visible = {ref: row for ref, row in rows.items() if usable(row.get("status"), trial)}
    source = packet = None
    previous = []
    calls_left = grant.calls_left
    catalog = None

    def check(*, proposing: bool = False) -> str | None:
        """目录原件、任务、提议许可在等待之后仍必须成立，不能沿用接入时的一次判断。"""
        if grant.allow_question is not True or source is not None and source.allowed() is not True:
            return "not_authorized"
        if any(not live.permits(sent) for sent, _ in previous):
            return "not_authorized"
        if live and packet is not None and not live.permits(packet):
            return "not_authorized"
        # 核权回调也可能耗时或改变委托，最后再看访问和目录原件。
        if stop := session.check():
            return stop
        if discovery and live.prompt_version != version:
            return "stale"
        if discovery and proposing and (type(grant.calls_left) is not int or grant.calls_left != calls_left):
            return "model_budget"
        if discovery and packet is not None and (
            packet != prepared or any(sent != original for sent, original in previous)
            or live.allow_expand is not current.allow_expand or live.max_names != current.max_names
            or live.max_bytes != current.max_bytes
        ):
            return "stale"
        if (
            session.view is not task or grant.task is not task or session.directory is not directory
            or grant.allow_question is not True or grant.kinds != kinds or session.allow_trial is not trial
            or type(grant.max_mentions) is not int or grant.max_mentions != limit
            or (live or version) and (type(session.max_candidates) is not int or session.max_candidates != candidates)
            # 正式取证可能补入已核实的依赖。只有提议期间需要登记表与最初目录完全一致。
            or proposing and (live or version) and (sdk.data_snapshot is not None or not _registered(task, directory))
            or catalog is not None and not catalog.current(session)
            or not same_value(list(rows.values()), list(directory.items))
        ):
            return "stale"
        return None

    if stop := check(proposing=True):
        return GoalIntake(stop, task.question, observed_at, ())
    if measure:
        preview = live.preview if live else None
        if discovery and preview is not None:
            if type(preview) is not DiscoveryPreview:
                return stopped
            preview = preview.original
        result = await discover_measures(session, grant, kinds, preview=preview, retained=not live)
        if isinstance(result, str):
            return GoalIntake(result, task.question, observed_at, ())
        catalog = result
        if stop := check(proposing=True):
            return GoalIntake(stop, task.question, observed_at, ())
    goals = ()
    if live:
        if discovery:
            current = live.prepare_first(session, grant, catalog)
            if isinstance(current, str):
                return GoalIntake(current, task.question, observed_at, ())
            prepared = current.packet
        elif local:
            projection = (
                live.prepare_batch(visible, kinds, limit, candidates, catalog) if measure
                else live.prepare(visible, kinds, limit, candidates)
            )
            if isinstance(projection, str):
                return GoalIntake(projection, task.question, observed_at, ())
            prepared, table = projection
            version = prepared.prompt_version
        else:
            if any(ref.kind not in kinds for ref in visible):
                return GoalIntake("not_authorized", task.question, observed_at, ())
            prepared = live.prepare(visible, limit, candidates)
            if isinstance(prepared, str):
                return GoalIntake(prepared, task.question, observed_at, ())
            table = {i: DefinitionRef(*ref) for i, ref in enumerate(visible, 1)}
        # 每次只核准即将使用的整包。能否继续由本地核实后的选择、可见定义和剩余额度决定。
        while True:
            await asyncio.sleep(0)
            # 授权回调和端口只能看到副本。原件用于发现等待期间被替换的轮次、表或许可。
            packet = replace(prepared) if discovery else prepared
            if stop := check(proposing=True):
                return GoalIntake(stop, task.question, observed_at, ())
            reply = await live.propose(packet, grant)
            if discovery and (not isinstance(reply, str) or grant.calls_left != calls_left):
                calls_left -= 1
            if stop := check(proposing=True):
                return GoalIntake(stop, task.question, observed_at, ())
            if isinstance(reply, str):
                return GoalIntake(reply, task.question, observed_at, ())
            if not discovery:
                break
            step = _next(current, reply)
            if isinstance(step, str):
                if step.startswith("inline_"):
                    # 只有最终绑定失败才写入本地停因。中间可纠正的缺口随下一包核准，不改模型回执。
                    if version in INLINE_VERSIONS and (active := execution.get()) is not None:
                        active.rejected(sdk, task.revision, packet.round_number, step)
                    step = "invalid_proposal"
                elif step == "limit":
                    step = "expansion_limit"
                return GoalIntake(step, task.question, observed_at, ())
            if isinstance(step, CheckedChoice):
                phrases, goals, occurrences, combine = step.phrases, step.goals, step.occurrences, step.combine
                break
            previous.append((packet, prepared))
            current, prepared, packet = step, step.packet, None
        if not discovery:
            parts = reply["items"] if local else reply
            phrases = _locate(task.question, parts, table, limit, live=True)
            if local and phrases:
                if type(load) is PathGoals:
                    goals = bind_paths(reply, phrases, table, visible, catalog.items)
                    combine = reply["combine"]
                else:
                    goals = bind_goals(
                        reply["goals"], phrases, table, visible, catalog.items if catalog else (),
                        allow_local_filter=measure,
                    )
                if not goals:
                    return GoalIntake("invalid_proposal", task.question, observed_at, ())
    elif load is not None:
        source = load(session)
        if type(source) is not NameProposal or source.task is not task or source.directory is not directory:
            return stopped
        if stop := check():
            return GoalIntake(stop, task.question, observed_at, ())
        phrases = _parse(source, visible, grant.max_mentions)
    else:
        phrases = retained.phrases
        goals = retained.goals
    if not phrases or len(phrases) > grant.max_mentions:
        return GoalIntake("invalid_proposal", task.question, observed_at, ())
    phrases = tuple(sorted(phrases, key=lambda p: p.mention.start))
    if version and any(len(p.candidates) > candidates for p in phrases):
        return stopped
    refs = {source_ref(r) for p in phrases for r in p.candidates}
    refs.update(g.relation for g in goals if g.relation)
    for goal in goals:
        # 同位时总表只登记一次所求，其他目标的限定仍须核对自己的候选出处。
        refs.update(source_ref(r) for p in goal.support for r in p.candidates)
        for path in goal.paths:
            for step in path.steps:
                refs.update((step.start, step.relation, step.end))
    labels = frozenset(
        (DefinitionRef(*ref), row.get("name", ""), frozenset(row.get("aliases", ())))
        for ref, row in visible.items() if DefinitionRef(*ref) in refs
    )
    fingerprint = _fingerprint(
        session, observed_at, rows, kinds, version, phrases, goals, catalog, combine, occurrences,
    ) if version else None
    basis = NameBasis(phrases, labels, goals, version, fingerprint, combine, occurrences)
    if len(labels) != len(refs) or retained is not None and retained != basis:
        return stopped
    terms = tuple(ValueMention(p.role, p.mention) for p in phrases)
    intake = GoalIntake("checked", task.question, observed_at, (), terms)
    if catalog is not None:
        return MeasureWords(intake, rows, check, kinds, measures=catalog), basis
    # 关联取值需单独核对 linkType。传给下游的是提议前冻结且由 check 持续核实的许可。
    return _CheckedWords(intake, rows, check, kinds), basis
