"""每次模型调用按用途构造局部输入。更换供应商时仍可沿用相同的语义投影。"""

from ontology_agent.domain.property_reads import PropertyInput, PropertyView
from ontology_agent.domain.quantities import QuantityTarget
from ontology_agent.domain.reading import ModelInput, Target, View
from ontology_agent.domain.selection import LocalDefinition, SelectionRecord

from .ontology_projection import project
from .prompts.stages import SELECT_PROPERTY, SELECT_READ


def _properties(
    view: PropertyView, choices: tuple[tuple[str, str], ...],
) -> tuple[PropertyInput, SelectionRecord]:
    """按本轮别名配对获准的局部定义。原件来源只进入服务端的选择记录。"""
    definitions = tuple(
        LocalDefinition(option.definition, False, (alias,), ())
        for option, (alias, _) in zip(view.options, choices, strict=True)
    )
    request = PropertyInput(
        *SELECT_PROPERTY, view.question, view.as_of, choices, definitions, view.verified, view.gaps,
        view.reads_left, view.requests_left,
    )
    checked = tuple(dict.fromkeys(item for option in view.options for item in option.checked))
    return request, SelectionRecord(view.revision, request.prompt_version, "ready", checked)


def selection(
    view: View | PropertyView, target: Target | QuantityTarget | PropertyView,
    option_refs: tuple[str, ...], choices: tuple[tuple[str, str], ...],
) -> tuple[ModelInput | PropertyInput | None, SelectionRecord]:
    """引用与别名来自同一组已筛选的读法。缺少任何必要定义时只返回核对记录。"""
    if isinstance(view, PropertyView):
        if target is not view or view.stop or option_refs != tuple(item.ref for item in view.options):
            return None, SelectionRecord(view.revision, SELECT_PROPERTY[0], "stale")
        return _properties(view, choices)
    aliases = {ref: alias for ref, (alias, _) in zip(option_refs, choices, strict=True)}
    definitions, record = project(view, target, aliases)
    if record.result != "ready":
        return None, record

    assert view.selection is not None and target.object_type and view.required_grain
    examples = tuple(
        item.text for item in view.selection.examples
        if item.approved is True and item.revision == view.revision and item.scope == view.scope
    )
    condition = target.condition
    return ModelInput(
        *SELECT_READ, question=view.question, metric=target.metric, as_of=target.as_of, unit=target.unit,
        object_type=target.object_type, required_grain=view.required_grain, choices=choices,
        condition=(condition.attribute, condition.operator, condition.value.isoformat()) if condition else None,
        empty_means_zero=target.empty_means_zero, definitions=definitions, examples=examples,
    ), record
