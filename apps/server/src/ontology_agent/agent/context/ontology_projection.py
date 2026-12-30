"""只沿目标和合格读法的必要依赖取定义。局部编号供模型使用，核对依据留在运行端。"""

from collections import deque
from dataclasses import replace

from ontology_agent.domain.quantities import QuantityTarget
from ontology_agent.domain.reading import Target, View
from ontology_agent.domain.selection import Definition, DefinitionRef, LocalDefinition, SelectionRecord

from .prompts import SELECT_READ


def project(
    view: View, target: Target | QuantityTarget, aliases: dict[str, str],
) -> tuple[tuple[LocalDefinition, ...], SelectionRecord]:
    """按目标、候选及直接依赖的声明顺序遍历。发现缺项后仍要检查其余必要项是否失效。"""
    materials = view.selection
    record = SelectionRecord(view.revision, SELECT_READ[0], "incomplete")
    if materials is None:
        return (), record
    if materials.scope != view.scope:
        return (), replace(record, result="stale")

    matches = target.matches(materials.target) if isinstance(target, QuantityTarget) else materials.target == target
    missing = not target.object_type or not matches or materials.target_requires is None
    target_roots = dict.fromkeys(materials.target_requires or ())
    owners: dict[DefinitionRef, list[str]] = {}
    for ref, alias in aliases.items():
        roots = materials.option_requires.get(ref)
        if roots is None:
            missing = True
            continue
        for root in dict.fromkeys(roots):
            owners.setdefault(root, []).append(alias)

    pending = deque((*target_roots, *owners))
    visited: set[DefinitionRef] = set()
    valid: dict[DefinitionRef, Definition] = {}
    while pending:
        key = pending.popleft()
        if key in visited:
            continue
        visited.add(key)
        entries = materials.definitions.get((key.kind, key.ref), ())
        for item in entries:
            # 失效材料不再展开，也不能把旧范围中的出处登记到当前版本。
            if item.scope != view.scope:
                return (), replace(record, result="stale")
            if item.version == key.version:
                pending.extend(item.requires)
        if len(set(entries)) != 1 or entries[0].version != key.version:
            missing = True
            continue
        entry = entries[0]
        if not all(isinstance(s, str) and s.strip() for s in (
            key.kind, key.ref, key.version, entry.description, entry.source,
        )):
            missing = True
            continue
        valid[key] = entry

    checked = tuple((key, item.source) for key, item in valid.items())
    if missing:
        return (), replace(record, checked=checked)

    # 先分配所有序号，再表达依赖。遇到回边仍能核对引用，无需递归复制说明。
    numbers = {key: i for i, key in enumerate(valid, 1)}
    definitions = tuple(
        LocalDefinition(
            item.description, key in target_roots, tuple(owners.get(key, ())),
            tuple(numbers[ref] for ref in dict.fromkeys(item.requires)),
        )
        for key, item in valid.items()
    )
    return definitions, replace(record, result="ready", checked=checked)
