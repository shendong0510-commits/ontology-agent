"""逐组核对共同来源，分别说明两个操作数及其业务归属。共享量只在本组核算一次。"""

from ontology_agent.adapters.platform import DefinitionDetail
from ontology_agent.agent.evidence.quantities import exact_sum

from .derive_compare import _parts
from .derive_facts import Evaluated, Measured
from .interactive_values import (
    Record, Statement, SubjectTitles, _basis, _receipt, cells, comparison_value, duration_unit, relation, show_measure,
    show_rule, shown, sources, stamp, subject, visible,
)
from .object_sets import ObjectSet
from .path_names import directions
from .quantity_presentation import number, subtotal
from .read_result import chain, column_key


def _field_name(fact, field):
    """量的角色指向本次核算的声明。不能把主量名同时用作差值或余量的名字。"""
    data = fact.result
    if isinstance(data, Evaluated):
        return field.label
    if isinstance(data, Measured):
        rule = data.binding.rule
        spec = data.definition.definition["measure"]
        if field == rule.amount or field in ("quantity", "total"):
            return spec["name"]
        if field == rule.baseline or field == "baseline":
            return rule.baseline.definition["name"]
        if field == "balance":
            return rule.balance.name
        if field == "difference":
            return spec["baseline"]["differenceName"]
    if isinstance(field, DefinitionDetail):
        return field.definition["name"]
    return relation(data)


def _operand(report, fact, field, *, op, instant, titles):
    """先按实键索引整组原件。取比较列的真实属主，保留沿途限制与该笔独有的时间和计量单位。"""
    data = fact.result
    derived = not isinstance(data, ObjectSet)
    if derived:
        node = data.source.original
        details = show_measure if isinstance(data, Measured) else show_rule
        lines = dict(zip(data.source.keys, details(report, fact, titles=titles), strict=True)) if data.source.keys else {}
        source = next(f for f in report.facts if f.handle == fact.requires[0])
    else:
        node = fact.level(field.definition["objectType"]) if isinstance(field, DefinitionDetail) else data
        source = fact
    rows = {row.key: row for row in node.rows}
    via = relation(node)
    identity = op == "equal" and not derived and (not field or field == node.owner.primary_key)
    label = via if identity else _field_name(fact, field)
    fields = {c.ref.ref: column_key(c) for c in (*node.display, *visible(report, fact, node))} if identity else {}

    def describe(operand, keys, captions):
        row = rows[operand.key]
        if derived:
            title = titles.name(node, row)
            proof = lines[row.key].evidence
            value = operand.value
            if value is None:
                text = "未核实"
            elif type(value) is bool:
                text = "是" if value else "否"
            else:
                text = f"{number(value)} {duration_unit(operand.unit or '')}".strip()
            heading = f"{title} 的{label} {text}"
        else:
            # 共享终点只展示本笔共同来源的来路，避免把另一笔的关联当作本笔依据。
            if len(keys) == 1 and data is node:
                proof = sources(report, node, (row.key,), fact=fact, anchor=keys[0])
            else:
                proof = _basis(report, fact, node, row)
            if identity:
                # 身份对照不能借普通列表的页序或重名序号补名。另查来的区分值带回自己的原件。
                heading = via
                for i, part in enumerate(captions):
                    text = f"{part.label} {part.text}" if part.label else part.text
                    heading += f"（{text}）" if i or part.label else f" {text}"
                    extra = part.proof
                    if extra.node is not node and row.properties.get(fields.get(part.field)) in (None, ""):
                        anchor = extra.anchor or (keys[0] if len(keys) == 1 else None)
                        proof = (*proof, *sources(report, extra.node, (extra.key,), fact=extra.fact, anchor=anchor))
                return heading, proof
            proof = (*proof, *titles.evidence(node, row))
            own = keys == ((node.owner.detail.ref, row.key),)
            if op == "equal":
                # 比较属性时，不能拿对象名顶替不可展示的原值。
                text = comparison_value(report, fact, node, row, field)
                name = label if own else f"{via}的{label}"
                return f"{name} {text}" if text else name, proof
            title = titles.name(node, row)
            heading = f"{via} {title}"
            if instant or field in visible(report, fact, node):
                owner = "" if own and instant else heading + " 的"
                heading = f"{owner}{label} {shown(report, field, row.properties)}"
            if instant:
                return heading, proof
        # 共享量的快照决定可用范围。两侧正文只带相关时点，限定和全列保留在依据。
        if op == "coverage":
            qualifiers = [
                f"{col.definition['name']} {shown(report, col, row.properties)}"
                for col in visible(report, source, node)
                if col.definition.get("baseType") == "timestamp" and col != field
                and row.properties.get(column_key(col)) is not None
            ]
        else:
            qualifiers = [f"{k} {v}" for k, v in cells(report, source, row, node=node)
                          if k != label or field is None]
        if qualifiers:
            heading += "（" + "，".join(qualifiers) + "）"
        return heading, proof

    return node, label, describe, identity


def _amount(values):
    total = exact_sum([_parts(o.value) for o in values]) if values else 0
    return number(total)


def _identity_roles(item, sides, proof):
    """只给已确认不同的两端原件补用途。按实键和本层回执定位，不能借同键的另一条来路。"""
    if item.value is not False or sides[0][1] == sides[1][1]:
        return ()
    roles = []
    for (node, label, *_), values in zip(sides, (item.left, item.right)):
        edge = node.via
        if not edge or len(values) != 1 or dict(directions(edge.link.definition)).get(edge.direction) != label:
            return ()
        target = subject(node, values[0].key)
        receipt = _receipt(node)
        matches = [r for r in proof if r.source == target and r.hop and r.hop.parents and r.hop.receipt == receipt]
        if len(matches) != 1:
            return ()
        roles.append((matches[0], label))
    return tuple(roles)


def _group_rows(report, fact, source):
    """按已核组值交付。逐笔沿数量的真实来路取原件，不能把共享终点另一组的数量并入。"""
    field, dimension = fact.operands
    label = field.definition["name"] + "合计"
    node = source.level(field.definition["objectType"])
    by_key = {r.key: r for r in node.rows}
    groups = source.level(dimension.definition["objectType"])
    names = {r.key: shown(report, dimension, r.properties) for r in groups.rows}
    for item in fact.result.items:
        title = names[item.right[0].key]
        amount = f"{number(item.value)} {item.unit}"
        fields = ((label, amount), ("笔数", str(len(item.left))))
        proof = tuple(dict.fromkeys(record for key in item.keys for record in _basis(report, source, node, by_key[key])))
        formula = subtotal([v.value for v in item.left], item.value, item.unit)
        text = f"{title}，{len(item.left)} 笔，{label} {amount}。"
        yield Statement(text, proof, f"按{dimension.definition['name']}分组，每笔只计一次。{formula}",
                        title=title, fields=fields, group="totals-" + fact.handle)


def show_comparison(report, fact, *, titles=None):
    """每笔差异单列。同一对照中的一致项只在正文报数，逐笔数值和关联可从汇总展开。"""
    data = fact.result
    refs = {f.handle: f for f in report.facts}
    if data.op == "group_total":
        yield from _group_rows(report, fact, refs[fact.requires[0]])
        return
    titles = titles or SubjectTitles(report)
    sides = [_operand(report, refs[key], field, op=data.op, instant=data.time_difference, titles=titles)
             for key, field in zip(fact.requires, fact.operands)]
    identity = all(side[3] for side in sides)
    # 缺值的比较单独成句。只有多笔已核时间差可能排成表格，单笔仍直接读完整原句。
    time_rows = data.time_difference and sum(not item.gap for item in data.items) > 1
    same, compared = [], []
    for item in data.items:
        targets = tuple((item.owner.detail.ref, key) for key in item.keys)
        # 同类对象可能在一条路径上出现多次。只取共同来源，不拿任一同名上游补标题。
        roots = [n for n in chain(sides[0][0]) if n.owner == item.owner and set(item.keys) <= set(n.keys)]
        root = roots[0] if len(roots) == 1 else None
        members = [r for r in root.rows if r.key in item.keys] if root else []
        title = "、".join(titles.name(root, r) for r in members)
        prefix = f"{title}，" if title else ""
        parts, proof = [], []
        names = titles.comparison_labels(item) if identity else ((), ())
        for (_, label, describe, _), inputs, captions in zip(sides, (item.left, item.right), names):
            values = []
            for value in inputs:
                name, records = describe(value, targets, captions)
                values.append(name)
                proof.extend(records)
            if identity and item.gap and inputs:
                parts.append(f"{label} {len(inputs)} 条")
            else:
                parts.append("、".join(values) or f"{label}未核实")
        if not proof and root and item.keys:
            proof.extend(sources(report, root, item.keys))
        for member in members:
            proof.extend(titles.evidence(root, member))
        proof = list(dict.fromkeys(proof))
        pairs = tuple(zip(("第一项", "第二项"), parts))
        if item.gap:
            reason = {"ambiguous": "有多条记录，无法一一对应", "unit_mismatch": "计量单位不同",
                      "missing_input": "缺少对应记录或数值", "missing_unit": "缺少计量单位",
                      "invalid_time": "时间或时区无法核实", "incomplete": "部分关联未核实，无法确认一一对应",
                      "precision_exceeded": "超出可核算精度"}.get(item.gap, "缺少可比的依据")
            gap = prefix + reason + "。"
            proof.append(Record("核对结果", (*pairs, ("未计入原因", reason)), "已核对两侧实际返回的记录。", targets))
            compared.extend(proof)
            yield Statement(gap + "，".join(parts) + "。", tuple(proof), "仅比较来源和单位相符的记录。", gap, targets)
            continue
        unit = duration_unit(item.unit or "")
        lead, fields, named_sources, highlight = "", (), (), None
        value = item.value
        if data.op == "equal":
            status = "一致" if value else "不同"
            # 不假定两项的时间顺序。用发布标签将真实值与各自一侧配对，在多行表中也保留它们。
            labels = "与".join(side[1] for side in sides)
            if identity and sides[0][1] == sides[1][1]:
                labels = f"两侧的{sides[0][1]}"
            pair = "与".join(parts) if identity else " 与 ".join(parts)
            if identity and not any(names):
                pair = labels
            fields = (("核对项", pair), ("结果", status))
            highlight = ("核对项", labels)
            text = f"{prefix}{pair}{status}。" if identity else f"{prefix}{pair} {status}。"
            formula = "逐笔核对同一来源下的两项记录。"
            proof.append(Record((title or "逐项核对") + " · " + status, pairs, formula, targets))
            compared.extend(proof)
        elif data.time_difference:
            lhs = stamp(report, item.left[0].value, detail=True)
            rhs = stamp(report, item.right[0].value, detail=True)
            formula = f"{sides[0][1]} {lhs} − {sides[1][1]} {rhs} = {number(value)} {unit}"
            if value:
                direction = "晚" if value > 0 else "早"
                # 仅在能整除时换算分钟，整除检查不受 Decimal 上下文精度影响。
                seconds = value.copy_abs()
                whole = int(seconds)
                elapsed = f"{whole // 60} 分钟" if seconds == whole and whole % 60 == 0 else f"{number(seconds)} 秒"
                delta = f"{direction} {elapsed}"
                comparison = f"{parts[0]} 比 {parts[1]} {delta}"
            else:
                delta = "0 秒"
                comparison = f"{parts[0]} 与 {parts[1]} 是同一时刻，相差 {delta}"
            text = f"{prefix}{comparison}。"
            if time_rows:
                # 两端可能同名。整项保留方向和时刻，不能按列名合并，也不让附加状态取代比较。
                fields = (("时间差", comparison),)
                highlight = ("时间差", delta)
            proof.append(Record((title or "本组") + " · 时间差", pairs, formula, targets))
        elif data.op == "total":
            operands = {v.key: v for v in (*item.left, *item.right)}
            text = f"{sides[0][1]}共 {len(operands)} 笔，合计 {number(value)} {unit}。"
            formula = " + ".join(number(v.value) for v in operands.values()) + f" = {number(value)} {unit}"
        else:
            positive = [o for o in item.left if _parts(o.value)[0] > 0]
            lhs = _amount(positive if data.op == "coverage" else item.left)
            rhs = _amount(item.right)
            formula = f"{lhs} − {rhs} = {number(value)} {unit}"
            if data.op == "coverage":
                delta = f"还差 {number(value)} {unit}" if value > 0 else (
                    f"可覆盖，还余 {number(value.copy_abs())} {unit}" if value < 0 else "正好覆盖"
                )
                text = f"{prefix}合计需补 {lhs} {unit}，可用 {rhs} {unit}，{delta}。"
                fields = (("合计需补", f"{lhs} {unit}"), ("可用", f"{rhs} {unit}"), ("结果", delta))
                lead = text
                if len(item.right) == 1:
                    source = refs[fact.requires[1]]
                    node = sides[1][0]
                    row = next(r for r in node.rows if r.key == item.right[0].key)
                    at = tuple((c.definition["name"], shown(report, c, row.properties))
                               for c in visible(report, source, node) if c.definition.get("baseType") == "timestamp"
                               and row.properties.get(column_key(c)) is not None)
                    if at:
                        fields = (*fields, *at)
                        lead += titles.name(node, row) + "，" + "，".join(f"{k} {v}" for k, v in at) + "。"
                        named_sources = (subject(node, row.key),)
                if len(item.keys) > 1:
                    text += "共用量只计一次。"
                formula += "。只累计正缺口，同一份可用量只计一次。"
            else:
                text = f"{prefix}差额为 {number(value)} {unit}。"
                fields = (("差额", f"{number(value)} {unit}"),)
                lead = text
            text += "，".join(parts) + "。"
            proof.append(Record((title or "本组") + " · 核算", pairs, formula, targets))
            highlight = fields[0]
        identity_columns = tuple(
            (subject(c.proof.node, c.proof.key), c.field) for group in names for c in group if c.field
        )
        line = Statement(text, tuple(dict.fromkeys(proof)), formula, subjects=targets, identity_columns=identity_columns,
                         identity_roles=_identity_roles(item, sides, proof) if identity else (),
                         title=title, fields=fields, lead=lead or text, named_sources=named_sources, highlight=highlight)
        if data.op == "equal" and value is True and len(data.items) > 1:
            same.append(line)
        else:
            yield line
    if same:
        proof = tuple(dict.fromkeys(compared))
        target = tuple(t for line in same for t in line.subjects)
        labels = "与".join(dict.fromkeys(s[1] for s in sides))
        different = sum(i.value is False for i in data.items)
        missing = len(data.items) - len(same) - different
        counts = f"{different} 条不同，{len(same)} 条一致" + (f"，{missing} 条未核实" if missing else "")
        yield Statement(f"{labels}逐笔核对 {len(data.items)} 条，其中 {counts}。", proof,
                        "按每条来源分别核实两侧的记录。", subjects=target, matched=True)
