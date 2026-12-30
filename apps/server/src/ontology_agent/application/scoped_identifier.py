"""按本次起点声明核准原词、业务日与单厂范围。只补取定义，实例读取沿用范围首读。"""

from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass, field, replace
from string import punctuation
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import CatalogRef, DefinitionDetail, ObjectType
from ontology_agent.adapters.platform._objects import key_type, property_name
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent.grounding.entity_linking import valid_segment
from ontology_agent.domain.event_window import EventPlantScope, EventReviewCutoff, event_instant, valid_review
from ontology_agent.domain.grounding import Mention

from .definition_checks import BindingDefinitions
from .first_lookup import FirstLookup
from .grounding import InitialTask
from .range_lookup import PartitionScope, RangeCondition, RangeSpec, range_conditions
from .scoped_event import scoped_link
from .semantic_roles import EventBatch, SemanticBinding

if TYPE_CHECKING:
    from .published_event import IntentTerms


@dataclass(repr=False)
class IdentifierGrant:
    """受信运行端按原任务核准日期依据和指定厂。许可可撤销，不能指定列、条件角色或编号格式。"""

    task: InitialTask
    purpose: str
    source: str
    as_of: str
    instance: Mention
    _: KW_ONLY
    day_source: str
    plant: str
    plant_source: str
    plant_version: str
    allowed: bool
    day: str | None = None
    today: bool = False
    review_cutoff: EventReviewCutoff | None = None


@dataclass(frozen=True, repr=False)
class IdentifierBasis:
    """同一次签发的范围与依据。计划中的单厂限制必须与首读共用同一份声明。"""

    word: Mention
    spec: RangeSpec
    binding: SemanticBinding
    columns: tuple[DefinitionDetail, ...]
    directory_sources: tuple[str, ...]

    @property
    def plant_scope(self) -> EventPlantScope:
        return self.spec.plant_scope


@dataclass(frozen=True)
class IdentifierBinding:
    """记录累计请求数和本次补读回执。首读前须重新核准这份签发原件。"""

    stop: str | None
    requests: int
    request_ids: tuple[str, ...] = field(repr=False)
    retryable: bool | None = None
    _basis: IdentifierBasis | None = field(default=None, repr=False)
    _check: Callable[[IdentifierBinding], bool] | None = field(default=None, repr=False)

    def current(self) -> IdentifierBasis | None:
        """等待后更正、撤权或已有业务读取时，不再提供原范围。"""
        return self._basis if self._check and self._check(self) else None


def identifier_range(
    session: FirstLookup, rows: dict[CatalogRef, dict], owner: CatalogRef, word: Mention,
    grant: IdentifierGrant | IntentTerms, *, verified_segment: str | None = None,
) -> RangeSpec | str:
    """默认只认本轮原话。接续时仅服务端可提供已复核的完整末段，仍须按本轮声明核实分区。"""
    declaration = rows[owner].get("scopedIdentifier")
    if declaration is None:
        return "incomplete"
    if type(declaration) is not dict or declaration.keys() != {"code", "businessDate", "plant", "separator"}:
        return "invalid_field"
    names = tuple(declaration[k] for k in ("code", "businessDate", "plant"))
    separator = declaration["separator"]
    properties = {ref.ref: ref for ref in rows if ref.kind == "property"}
    if (
        type(separator) is not str or len(separator) != 1 or separator not in punctuation
        or any(type(name) is not str or name not in properties for name in names)
        or len(set(names)) != 3
    ):
        return "invalid_field"
    code, date, plant = (properties[name] for name in names)
    if rows[code].get("role") != "code" or rows[plant].get("baseType") != "string":
        return "invalid_field"
    task = session.view
    if type(word) is not Mention or word.expansions:
        return "invalid_mention"
    source = task.question
    if verified_segment is not None:
        if type(verified_segment) is not str or word.start != 0 or word.text != verified_segment:
            return "invalid_mention"
        source = verified_segment
    if not valid_segment(source, word, separator):
        return "invalid_mention"
    # 首问有整批提议，必须核准同一原文位置。末答仅沿用运行端在本次访问重新核准的原词。
    if session._proposal is not None:
        batch = session._proposal[0]
        if type(batch) is not EventBatch or batch.instance != word:
            return "invalid_mention"

    observed = event_instant(grant.as_of)
    if observed is None or not valid_review(grant.review_cutoff, observed):
        return "invalid_time"
    if type(grant.today) is not bool or grant.today != (grant.day is None):
        return "invalid_day"
    day = grant.day
    if grant.today:
        zone = session.directory_zone(task.zone)
        if zone is None:
            return "invalid_zone"
        try:
            day = observed.astimezone(zone).date().isoformat()
        except OverflowError:
            return "invalid_day"

    date_term = RangeCondition("businessDate", date, day, grant.day_source)
    plant_term = RangeCondition("plant", plant, grant.plant, grant.plant_source)
    partitions = PartitionScope(task, (date_term, plant_term), (grant.plant,), grant.plant_source)
    scope = EventPlantScope(grant.plant, grant.plant_source, grant.plant_version, plant_term.role)
    spec = RangeSpec(
        task, owner, code, separator, f"scopedIdentifier:{owner.ref}@{owner.version}",
        date_term, (plant_term,), grant.as_of, partitions, grant.review_cutoff, scope,
    )
    # 复用首读的严格日期、归属、类型、可筛选性和条件原件核验。
    return spec if range_conditions(session, spec) is not None else "invalid_range"


async def bind_scoped_identifier(
    session: FirstLookup, binding: SemanticBinding, grant: IdentifierGrant,
) -> IdentifierBinding:
    """按已签发的直接关系核实起点三列与主键。仅在整组核准后交回原件，失败不重试。"""
    access, task, directory = session.access, session.view, session.directory

    def stopped(reason: str, ids: tuple[str, ...] = (), retryable: bool | None = None) -> IdentifierBinding:
        return IdentifierBinding(reason, access.requests, ids, retryable)

    if not isinstance(session, FirstLookup) or type(task) is not InitialTask or type(grant) is not IdentifierGrant:
        return stopped("invalid_purpose")
    if not directory or directory.stop or directory.items is None:
        return stopped("incomplete")
    if type(binding) is not SemanticBinding or binding.reason != "bound" or not binding.link:
        return stopped("stale")
    definitions = BindingDefinitions(session, binding)
    originals, approved = definitions.originals, replace(grant)
    proposal = session._proposal

    def check() -> str | None:
        """等待前后与交接时，核验同一份许可及其核准的原词和回看依据。"""
        if stop := definitions.check():
            return stop
        if grant.allowed is not True:
            return "not_authorized"
        if (grant.purpose, grant.source) != (binding.roles.purpose, binding.roles.source):
            return "invalid_purpose"
        if (
            grant.task is not task or session._proposal is not proposal or grant.instance is not approved.instance
            or grant.review_cutoff is not approved.review_cutoff or grant.today is not approved.today or grant != approved
        ):
            return "stale"
        return None

    if stop := check():
        return stopped(stop)
    path, = binding.link.candidates
    if not {path.start, path.target, path.link} <= originals.keys():
        return stopped("incomplete")
    if scoped_link(session, binding.start) is None:
        return stopped("invalid_link")
    spec = identifier_range(session, definitions.rows, path.start, approved.instance, approved)
    if isinstance(spec, str):
        return stopped(spec)
    primary = definitions.rows[path.start].get("primaryKey")
    name = primary.get("property") if type(primary) is dict else None
    key = next((ref for ref in directory.refs if ref.kind == "property" and ref.ref == name), None)
    if not key:
        return stopped("missing_key")
    fields = (spec.identifier, spec.day.field, spec.conditions[0].field)
    stop = await definitions.complete((*fields, key), path.start, check)
    ids = definitions.request_ids
    if stop:
        return stopped(stop, ids, definitions.retryable)
    # 主键可能就是编号。按适配器的原件和所属依赖规则核验，不要求编号可筛选。
    obj = ObjectType(originals[path.start], originals[key])
    columns = tuple(originals[ref] for ref in fields)
    try:
        key_type(access, obj)
        for column in columns:
            property_name(access, obj, column)
    except ReadFailure as error:
        return stopped(error.stop, ids)

    session.details.update(originals)
    basis = IdentifierBasis(approved.instance, spec, binding, columns, directory.request_ids)
    issued = IdentifierBinding(None, access.requests, ids, _basis=basis, _check=lambda item: item is issued and not check())
    return issued
