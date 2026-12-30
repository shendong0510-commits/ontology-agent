"""在首读签发的终点上核准唯一发布窗口。只读定义，当前访问之外不能沿用依据。"""

from collections.abc import Callable
from dataclasses import dataclass, field

from ontology_agent.adapters.platform import CatalogRef, DefinitionDetail, ObjectType, get_rule
from ontology_agent.adapters.platform._objects import key_type
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent.grounding import usable
from ontology_agent.agent.grounding.window_rule import applies_at, published_window, window_inputs
from ontology_agent.domain.event_window import WindowRule, event_instant

from .definition_checks import BindingDefinitions
from .first_lookup import FirstLookup
from .grounding import InitialTask
from .linked_event import valid_event_columns
from .scoped_identifier import IdentifierBinding
from .semantic_roles import EventBatch, SemanticBinding


@dataclass(repr=False)
class WindowGrant:
    """受信运行端核准原观察时点及其用途。读前和实际取用时均可撤回许可。"""

    task: InitialTask
    purpose: str
    source: str
    as_of: str
    use_observation: bool = field(kw_only=True)
    allowed: bool = field(kw_only=True)


@dataclass(frozen=True, repr=False)
class WindowBasis:
    """计划只需局部列名和窗口口径。其余原件与请求出处仅供同一受权任务追查。"""

    start: str
    end: str
    actual: str
    rule: WindowRule
    as_of: str
    output: str
    binding: SemanticBinding
    function: DefinitionDetail
    columns: tuple[DefinitionDetail, ...]
    directory_sources: tuple[str, ...]
    rule_source: str


@dataclass(frozen=True)
class WindowBinding:
    """保留读取当时的停因与累计次数。请求号仅含本次补读，实际取用必须重新核权。"""

    stop: str | None
    requests: int
    request_ids: tuple[str, ...] = field(repr=False)
    retryable: bool | None = None
    _basis: WindowBasis | None = field(default=None, repr=False)
    _check: Callable[[WindowBinding], bool] | None = field(default=None, repr=False)

    def current(self) -> WindowBasis | None:
        """等待后若任务、授权或定位依据变化，不能用旧结果生成计划。"""
        return self._basis if self._check and self._check(self) else None


def _rules(
    rows: dict[CatalogRef, dict], owner: DefinitionDetail, trial: bool, named: CatalogRef | None = None,
) -> list[CatalogRef] | str:
    """从完整目录找竞争项。related 也会包含主体在别处的函数，不能单看反向引用。"""
    related = {ref for ref in owner.related if ref.kind == "function"}
    if not related <= rows.keys():
        return "incomplete"
    choices = []
    for ref, row in rows.items():
        if named is not None and ref is not named:
            continue
        if ref.kind != "function" or row.get("status") == "deprecated" or row.get("category") == "metric":
            continue
        if row.get("category") != "rule" or not row.get("objectType"):
            return "incomplete"
        if row["objectType"] != owner.ref.ref:
            continue
        if ref not in related:
            return "incomplete"
        if usable(row.get("status"), trial):
            choices.append(ref)
        elif row.get("status") != "trial":
            return "incomplete"
    return choices


async def bind_window_rule(
    session: FirstLookup, binding: SemanticBinding, grant: WindowGrant,
) -> WindowBinding:
    """以本次已签发的两端与出发侧为准，补齐同版详情后只查一次正文，不重试或查对象。"""
    return await _bind_window(session, binding, grant, None)


async def _bind_window(
    session: FirstLookup, binding: SemanticBinding, grant: WindowGrant, identifier: IdentifierBinding | None,
) -> WindowBinding:
    """只有准备范围首读时才合批取得终点主键。独立窗口核验不要求可读对象。"""
    access, directory, task = session.access, session.directory, session.view
    ids = ()

    def stopped(reason: str, retryable: bool | None = None) -> WindowBinding:
        return WindowBinding(reason, access.requests, ids, retryable)

    if not isinstance(session, FirstLookup) or not isinstance(grant, WindowGrant) or not isinstance(task, InitialTask):
        return stopped("invalid_purpose")
    if not directory or directory.stop or directory.items is None:
        return stopped("incomplete")
    if not isinstance(binding, SemanticBinding) or binding.reason != "bound" or not binding.link:
        return stopped("stale")
    as_of = grant.as_of
    observed = event_instant(as_of)
    if observed is None:
        return stopped("invalid_time")
    definitions = BindingDefinitions(session, binding)
    originals, rows = definitions.originals, definitions.rows

    def check() -> str | None:
        """首问、补答末次签发共用同一核验。补答不要求再次产生模型提议。"""
        if stop := definitions.check():
            return stop
        if grant.task is not task or grant.as_of != as_of:
            return "stale"
        if (grant.purpose, grant.source) != (binding.roles.purpose, binding.roles.source):
            return "invalid_purpose"
        if grant.allowed is not True or grant.use_observation is not True:
            return "not_authorized"
        if identifier is not None:
            scope = identifier.current()
            if scope is None or scope.binding is not binding:
                return "stale"
        return None

    if stop := check():
        return stopped(stop)
    path, = binding.link.candidates
    if not {path.start, path.target, path.link} <= originals.keys():
        return stopped("incomplete")
    # 只有本次绑定仍持有的指名原件才能缩小候选范围。旧入口没有这份依据，继续核对全部竞争项。
    batch = session._proposal[0] if session._proposal else None
    focus = batch.focus if isinstance(batch, EventBatch) else None
    if focus and (
        binding.roles is not batch.roles or focus.start is not path.start or focus.target is not path.target
        or focus.observed_at != observed
    ):
        return stopped("stale")
    choices = _rules(rows, originals[path.target], session.allow_trial, focus.rule if focus else None)
    if isinstance(choices, str):
        return stopped(choices)
    if len(choices) > session.max_candidates:
        return stopped("limit")
    # 适用期不明的定义仍可能竞争。只有唯一候选才检查能否理解其实现。
    possible = [ref for ref in choices if applies_at(rows[ref], observed) is not False]
    if not possible:
        return stopped("no_match" if not choices else "inactive")
    if len(possible) != 1:
        return stopped("ambiguous")
    selected, = possible
    row = rows[selected]
    if applies_at(row, observed) is None:
        return stopped("invalid_time")
    if row["status"] == "trial" or row.get("implementation") != {"kind": "expression"}:
        return stopped("unsupported")
    inputs = window_inputs(row)
    if not inputs:
        return stopped("unsupported")
    properties = {ref.ref: ref for ref in rows if ref.kind == "property"}
    if not set(inputs.values()) <= properties.keys():
        return stopped("invalid_field")
    fields = tuple(properties[name] for name in inputs.values())
    # 按有效期排除的候选也必须核到同版详情。另取主键会随依赖回读并替换已签发的终点。
    required = (*choices, *fields)
    if identifier is not None:
        primary = rows[path.target].get("primaryKey")
        name = primary.get("property") if type(primary) is dict else None
        if type(name) is not str or name not in properties:
            return stopped("missing_key")
        key = properties[name]
        required += (key,)
    stop = await definitions.complete(required, path.target, check)
    ids = definitions.request_ids
    if stop:
        return stopped(stop, definitions.retryable)
    if identifier is not None:
        try:
            key_type(access, ObjectType(originals[path.target], originals[key]))
        except ReadFailure as error:
            return stopped(error.stop, error.retryable)

    function = originals[selected]
    if not {path.target, *fields} <= set(function.requires):
        return stopped("incomplete")
    if any(
        path.target not in originals[ref].requires or rows[ref].get("objectType") != path.target.ref
        for ref in fields
    ):
        return stopped("invalid_field")
    # 合批详情和必要依赖整组通过后，才可作为后续首读的缓存。
    session.details.update(originals)
    result = await get_rule(access, function)
    ids += result.request_ids
    if result.stop:
        return stopped(result.stop, result.retryable)
    if stop := check():
        return stopped(stop)
    window = published_window(result.rule, inputs)
    if window is None:
        return stopped("unsupported")
    names = window.start, window.end, window.actual
    columns = tuple(originals[properties[name]] for name in names)
    if not valid_event_columns(columns, require_pair=True):
        return stopped("invalid_field")
    rule = WindowRule(selected.ref, selected.version, window.include_start, window.include_end, False)
    basis = WindowBasis(
        *(name.partition(".")[2] for name in names), rule, as_of, window.output, binding, function, columns,
        directory.request_ids, result.request_ids[0],
    )
    issued = WindowBinding(None, access.requests, ids, _basis=basis, _check=lambda item: item is issued and not check())
    return issued
