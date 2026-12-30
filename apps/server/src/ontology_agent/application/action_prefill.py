"""按父断言原有的主体、分笔和度量粒度复核预填。只能建议已经交付、当前仍成立的正差额。"""

from decimal import Decimal

from ontology_agent.agent.delivery import same_record

from .action_parent import amount_fact
from .action_preflight import Assessment, label
from .action_reads import DraftFailure, checked, need
from .derive_breakdown import breakdown
from .filtered_property import _digest
from .quantity_presentation import number


def _same_row(snapshot, row):
    """补读的列允许更多，原件中参与当前核对的同名列不得变值。"""
    return all(same_record(value, row.properties[k]) for k, value in snapshot["fields"].items()
               if k in row.properties)


async def _parts(assessment, row, measured):
    """复用既有分笔核算器。只有声明的归属边和基准同时匹配才可细分。"""
    sets, spec = assessment.sets, assessment.spec
    basis = next((m for m in assessment.run.catalog.items if m.ref.ref == row["basis"]), None)
    need(basis and basis.ref.version == row["basisVersion"] and _digest(basis.definition) == row["basisDeclaration"],
         "parent_changed")
    base = basis.definition["measure"]["baseline"]
    rule = measured.binding.rule
    need(rule.parent_owner_link, "parent_changed")
    checks = [c for c in spec.checks if c.rule.get("amount") == base["quantity"]
              and c.hop.relation.ref == rule.parent_owner_link.link.ref.ref]
    need(checks, "ambiguous_parent")
    columns = [c.ref.ref for c in measured.binding.parent_select]
    parents = await assessment.relation(checks[0], extra=(*columns, base["quantity"], base["unit"]))
    result = checked(await breakdown(assessment.run, measured, parents, sets.ref("property", base["quantity"])))
    need(result.definition is basis and sets.may_measure(), "not_authorized")
    check = dict(result.items).get(row["key"])
    need(check, "parent_changed")
    supplied = {v.key: v for v in parents.rows}
    fresh = {p.key: p for p in check.parents}
    matches = {}
    for saved in row["parts"]:
        pk = saved["key"]
        if (saved["objectType"] != parents.owner.name or saved["version"] != parents.owner.detail.ref.version
                or pk not in supplied or pk not in fresh or not _same_row(saved, supplied[pk])):
            continue
        part, entry = fresh[pk], supplied[pk]
        related = {}
        for clause in (w for c in checks for w in c.rule.get("where", ())):
            name = clause.get("parameter")
            if name not in spec.objects or name == spec.origin:
                continue
            owner = spec.objects[name]
            field = clause["property"].partition(".")[2]
            key = sets.key(owner, entry.properties[field])
            keys = {r["key"] for r in saved["links"] if r["objectType"] == owner}
            # 起点与待填对象的真实归属来自同一行。旧关联存在时还要逐一核对其原键。
            need((not keys or keys == {key}) and related.setdefault(name, key) == key, "parent_changed")
        if not related:
            continue
        extra = []
        for name, key in related.items():
            node = await sets.direct(spec.objects[name], sorted(spec.fields[name]), keys=(key,))
            extra.append((name, node))
        amount = None
        note = "分笔差额未核实"
        if same_record(saved["amount"], amount_fact(part)):
            if part.eligible and not part.gap and part.difference is not None and part.difference > 0:
                amount = number(part.difference)
                note = f"分笔差额 {amount} {part.unit}"
            elif part.baseline is not None and part.unit:
                note = f"分配 {number(part.baseline)} {part.unit}，差额未核实"
        matches.setdefault(_digest(related), []).append((extra, related, amount, note))
    # 同一对象对应多条分笔时，不能任选一笔、相加或取最小上限代填。
    return [(items[0] if len(items) == 1 else (*items[0][:2], None, "对应多笔，请核定数量"))
            for items in matches.values()]


async def _quantity(assessment, parameters, name, amount):
    """数量可与起点和关联对象一起带入，但不会根据上限猜一个更小的数。"""
    if not amount or Decimal(amount) <= 0:
        return
    proposal = {**parameters, name: amount}
    try:
        for check in assessment.spec.checks:
            if check.rule["mode"] != "empty":
                await assessment.evaluate(check, proposal)
    except DraftFailure as error:
        if error.code in ("above_limit", "not_related", "different_property", "unit_mismatch", "missing_input"):
            return
        raise
    parameters[name] = amount


async def suggestions(sets, spec, catalog, row):
    """返回可选输入和出处。存在分解但资格不明时保留对象，不把主体差额改称分笔差额。"""
    if spec.subject != row["objectType"] or spec.origin == spec.candidate:
        return []
    need(sets.ref("objectType", spec.subject).version == row["version"], "parent_changed")
    assessment = Assessment(sets, spec, catalog)
    root = await assessment.point(spec.origin, row["key"])
    if not _same_row(row, root.rows[0]):
        return []
    title = label(root, root.rows[0])
    base = {spec.origin: row["key"]}
    origin = [(spec.origin, root)]
    plain = [(base, origin, f"{title}，请核定输入")]
    candidates = [check for check in spec.checks if check.measure and check.measure.ref.ref == row.get("measure")]
    if len(candidates) != 1:
        return plain
    check, = candidates
    if check.measure.ref.version != row["measureVersion"] or _digest(check.measure.definition) != row["declaration"]:
        return plain
    measured = await assessment.measure(check)
    item, = measured.evidence.items
    if item.key != row["key"] or item.difference <= 0 or not same_record(row["amount"], amount_fact(item)):
        return plain
    parameter = check.rule["parameter"]
    if "parts" not in row:
        await _quantity(assessment, base, parameter, number(item.difference))
        if parameter in base:
            return [(base, origin, f"{title}，差额 {base[parameter]} {item.unit}")]
        return plain
    records = []
    for extra, related, amount, note in await _parts(assessment, row, measured):
        if spec.candidate in related:
            # 专用选项必须从平台重新列出。未选定前不能把普通点查结果冒充专用候选。
            continue
        params = {**base, **related}
        if amount:
            await _quantity(assessment, params, parameter, amount)
            if parameter not in params:
                note = "数量与当前上限不符，请核定"
        subjects = " · ".join((title, *(label(node, node.rows[0]) for _, node in extra)))
        records.append((params, origin + extra, f"{subjects}，{note}"))
    return records or plain
