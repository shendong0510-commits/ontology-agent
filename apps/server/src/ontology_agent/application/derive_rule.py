"""在已核集合上调用时间规则。逐项复核同一回执的输入和输出，保留缺项、布尔值和关联时长。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ontology_agent.adapters.platform import (
    CatalogRef, DefinitionDetail, RelatedVerdictResult, RuleResult, VerdictResult,
    call_related_verdict, call_row_verdicts, get_rule,
)
from ontology_agent.adapters.platform.related_rule import RelatedRule, bind_related_rule
from ontology_agent.adapters.platform.row_verdicts import _dependencies
from ontology_agent.adapters.platform.verdict import _original_rule
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.evidence.row_verdicts import RowCondition, RowVerdict, verify_row_verdicts
from ontology_agent.agent.grounding.window_rule import applies_at, time_comparisons, time_inputs
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .definition_checks import consistent_definitions
from .measure_lookup import key
from .path_plan import PathAccess
from .row_filter_plan import _inputs
from .successor_plan import _time_role

if TYPE_CHECKING:
    from .derive_facts import Derivations, Source


type Original = VerdictResult | RelatedVerdictResult


@dataclass(frozen=True, repr=False)
class Evaluated:
    """items 只含已逐项复核的输出，original 保留完整函数回执。关联聚合输入不冒充单笔记录。"""

    source: Source
    rule: RuleResult
    original: Original | None
    definitions: tuple[DefinitionDetail, ...]
    items: tuple[dict, ...]
    checks: tuple[RowVerdict, ...]
    gaps: tuple[str, ...]
    as_of: str
    grants: dict[str, PathAccess]
    related: RelatedRule | None
    fields: dict[str, tuple[str, str]]
    groups: tuple[QueryGroup, ...] = ()

    def current(self, run: Derivations) -> None:
        """重用判断时核对调用资格和时间用途，禁止用另一版同名输出或已撤销的输入。"""
        _original_rule(run.session.access, self.rule)
        if (run.intent.as_of != self.as_of or run.scoped(self.rule.function.requires) != self.grants
                or not self.matches(self.rule)):
            raise QuantityGap("stale")

    def matches(self, rule: RuleResult) -> bool:
        """当前访问重取同版正文并重读原件后，比对原输入、已核输出与逐项判断。"""
        if rule.stop or self.rule.function.ref != rule.function.ref or not same_record(rule.rule, self.rule.rule):
            return False
        if self.original is None:
            return not self.source.keys and not self.items
        try:
            items, checks = _verify(self.source, rule, self.original, self.as_of, self.related, self.fields)
            return same_record(self.items, items) and same_record(self.checks, checks)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False


def _items(source: Source, rule: RuleResult, original: Original) -> tuple[dict, ...]:
    """把完整页按原请求键序排列。判定主体已经查到，任何缺键都属于回执矛盾。"""
    if isinstance(original, VerdictResult):
        pages = (original.body,)
        saved = (original._saved,)
    else:
        pages, saved = original.pages, original._saved
    if not pages or original.stop or not same_record(saved, tuple(zip(original.request_ids, pages, strict=True))):
        raise QuantityGap("verdict_incomplete")
    first = source.group.result.pages[0]
    definition = rule.rule
    by_key = {}
    for page in pages:
        if (
            page["missingKeys"] or page["dataSnapshot"] != first.data_snapshot or page["release"] != first.release
            or page["function"] != {k: definition[k] for k in ("id", "version")}
            or not same_record(page["request"]["keys"], list(source.keys))
        ):
            raise QuantityGap("verdict_incomplete")
        for row in page["items"]:
            pk = key(source.owner, row["key"])
            if pk in by_key:
                raise QuantityGap("verdict_mismatch")
            by_key[pk] = row
    if by_key.keys() != set(source.keys):
        raise QuantityGap("verdict_mismatch")
    return tuple(by_key[pk] for pk in source.keys)


def _conditions(body, columns):
    """各项允许独立引用签名中的部分时间输入。"""
    conditions = tuple(
        RowCondition(name, True, expressions) for name in body["outputs"]
        if (expressions := time_comparisons(body, columns, output=name))
    )
    if not conditions:
        raise QuantityGap("verdict_unsupported")
    return conditions


def _related(session, source, rule, observed, docs, grants):
    """从两端正式的时间用途、关系和筛选声明绑定聚合。输出顺序和名称不决定类型。"""
    props = {DefinitionRef(*r): row for r, row in zip(session.directory.refs, session.directory.items, strict=True)}
    fields = {r.ref: r for r in props if r.kind == "property"}
    roles = {}
    for name, spec in rule.rule["inputs"].items():
        via = spec["source"].get("aggregate")
        if not via:
            raise QuantityGap("verdict_unsupported")
        roles[name] = _time_role(fields[via["value"]], grants[via["objectType"]], props)
    outputs = rule.rule["outputs"]
    names = {spec["type"]: name for name, spec in outputs.items()}
    if len(outputs) != 2 or names.keys() != {"boolean", "duration"}:
        raise QuantityGap("verdict_unsupported")
    plan = bind_related_rule(
        session.access, rule, source.owner, docs, names["boolean"], names["duration"], observed, roles,
    )
    return plan, roles


def _check_inputs(source, items, columns, observed):
    """选过同一时间列时，回执输入必须与原值相同。实际时刻在观察后时允许截止导致的未知。"""
    records = source.records()
    for row in items:
        props = records[row["key"]]
        for name, column in columns.items():
            field = column.partition(".")[2]
            if field not in props:
                continue
            value, cell = props[field], row["inputs"][name]
            at = event_instant(value)
            if value is not None and at is None:
                raise QuantityGap("verdict_mismatch")
            if cell.get("unknown") is True:
                if at and at <= observed:
                    raise QuantityGap("verdict_mismatch")
            elif at != event_instant(cell.get("value")):
                raise QuantityGap("verdict_mismatch")


def _verify(source, rule, original, as_of, plan, fields):
    """首次执行与历史复看都从同一原件复算，未支持的旁列不交给比较或展示。"""
    items = _items(source, rule, original)
    observed = event_instant(as_of)
    if plan:
        if plan.observed != observed or not all(plan.check_item(row) for row in items):
            raise QuantityGap("future_actual")
        return items, ()
    columns = time_inputs(rule.rule)
    _check_inputs(source, items, columns, observed)
    checks = verify_row_verdicts(
        items, keys=source.keys, observed=observed, parameter=rule.rule["appliesAt"], fields=fields,
        conditions=_conditions(rule.rule, columns), match="all",
    )
    if isinstance(checks, str):
        raise QuantityGap(checks)
    selected = tuple(
        dict(row, outputs={c.output: row["outputs"][c.output] for c in check.checks})
        for row, check in zip(items, checks, strict=True)
    )
    return selected, checks


async def evaluate(run: Derivations, source: Source, definition: CatalogRef) -> Evaluated | str:
    """从目录限定单个发布函数。取得整份签名及表达式后，只调用一次已核实键集合。"""
    session, sets, intent = run.session, run.sets, run.intent
    sdk, owner, keys = session.access, source.owner, source.keys
    if type(definition) is not CatalogRef or definition.kind != "function":
        return "invalid_rule"
    if len(keys) > 50:
        return "limit"
    if stop := await sets.verify((definition,)):
        return stop
    function = session.details[definition]
    header = function.definition
    if header.get("category") != "rule" or header.get("objectType") != owner.name:
        return "wrong_origin"
    if not {"get_rule", "call_function"} <= dict(sdk.catalog).keys():
        return "verdict_unavailable"
    grants = run.scoped(function.requires)
    observed = event_instant(intent.as_of)
    refs, pending = {}, [definition, owner.primary_key.ref]
    while pending:
        ref = pending.pop()
        if ref not in refs:
            refs[ref] = session.details[ref]
            pending.extend(refs[ref].requires)
    docs = tuple(refs.values())

    def check():
        rows = dict(zip(session.directory.refs, session.directory.items, strict=True))
        if grants != run.scoped(function.requires, source=source) or consistent_definitions(session, rows, refs):
            raise QuantityGap("stale")

    check()
    if definition not in run.rules:
        result = await get_rule(sdk, function)
        check()
        if result.stop:
            return result.stop
        run.rules[definition] = result
    rule = run.rules[definition]
    _original_rule(sdk, rule)
    plan: RelatedRule | None = None
    fields = {}
    if "appliesAt" in rule.rule:
        if applies_at(rule.rule, observed) is not True or not (columns := time_inputs(rule.rule)):
            return "invalid_time"
        _dependencies(sdk, rule, owner)
        fields = _inputs(sdk, owner, {d.ref.ref: d for d in docs if d.ref.kind == "property"}, columns)
        conditions = _conditions(rule.rule, columns)
    else:
        plan, roles = _related(session, source, rule, observed, docs, grants)
    if not keys:
        return Evaluated(source, rule, None, docs, (), (), (), intent.as_of, grants, plan, fields)

    pages, count = sets.limits()
    if pages < 1 or count < len(keys):
        return "budget"
    if plan:
        original = await call_related_verdict(
            sdk, rule, owner, keys, dependencies=docs, output=plan.output, duration=plan.duration, time_roles=roles,
            as_of=intent.as_of, plant_scope=run.plant, review_cutoff=intent.review_cutoff, max_pages=pages,
        )
    else:
        original = await call_row_verdicts(
            sdk, rule, owner, keys, outputs=tuple(c.output for c in conditions), as_of=intent.as_of,
            plant_scope=run.plant, review_cutoff=intent.review_cutoff,
        )
    if original.request_ids:
        sets.charge(len(original.request_ids), len(keys))
    check()
    if original.stop:
        return original.stop
    items, checks = _verify(source, rule, original, intent.as_of, plan, fields)
    unknown = any(cell.get("unknown") for row in items for cell in row["outputs"].values())
    return Evaluated(source, rule, original, docs, items, checks, ("missing_input",) if unknown else (),
                     intent.as_of, grants, plan, fields)
