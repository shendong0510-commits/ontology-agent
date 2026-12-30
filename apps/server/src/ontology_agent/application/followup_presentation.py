"""按本次已核的主体与关联分笔写跟进建议。共用快照只作对照，不参与差额计算。"""

from collections import Counter
from decimal import Decimal

from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.domain.event_window import event_instant

from .object_plan import moment
from .quantity_presentation import number


def source(label, coverage, fields):
    """只接收复核后准许展示的字段，来源引用随对应事实一同签发。"""
    return dict(label=label, coverage=coverage, state="verified",
                values=[dict(name=n, value=v) for n, v in fields])


def _identified(entry):
    """展示名须能沿已核关系查到原值，缺少任一项时沿用原来的业务标识。"""
    return all(isinstance(text, str) and text.strip() for text in (
        getattr(entry, "label", None), getattr(entry, "relation", None),
    )) and bool(getattr(entry, "values", ()))


def visible_names(checked, keys):
    """数量跟进和逐笔判断均按实际键取本次已核实的参照名，不能按返回顺序或同名拼接。"""
    return {k: v for k, v in getattr(checked, "names", {}).items() if k in keys and _identified(v)}


def subjects(follow, labels, dimensions):
    """可读名称优先，重名才补业务标识。地点等本笔维度不随关联名称一起省略。"""
    names = visible_names(follow, labels)
    titles = {key: names[key].label if key in names else label for key, label in labels.items()}
    counts = Counter(map(normalized, titles.values()))
    brief, sources = {}, {}
    for key, title in titles.items():
        details = []
        # 相邻建议沿用正文中的唯一名称。重名才用已经消歧的业务标识，不能靠别笔仍可见来认领。
        duplicate = counts[normalized(title)] > 1
        brief[key] = labels[key] if duplicate else title
        if key in names:
            name = names[key]
            if duplicate and normalized(title) != normalized(labels[key]):
                details.append(labels[key])
            sources[key] = source(name.label, f"{labels[key]}通过“{name.relation}”关联。", name.values)
        details.extend(f"{caption} {value}" for caption, value in dimensions.get(key, ())
                       if value not in (title, labels[key]))
        if details:
            titles[key] = f"{title}（{'，'.join(dict.fromkeys(details))}）"
    return titles, brief, sources


def inline_label(text: str, *, leading: bool = True) -> str:
    """编号与相邻中文之间留空，句首或顿号后不加前导空格。保留编号内部的原文。"""
    if leading and text[:1].isascii() and text[:1].isalnum():
        text = " " + text
    if text[-1:].isascii() and text[-1:].isalnum():
        text += " "
    return text


def progress_lines(parent, events, state):
    """同笔中至多有一条实绩时才并列同状态对象。地点、时间和数量始终紧跟各自的记录。"""
    rows = [parent, *events, state]
    # 列用途已由调用方核实。重名或多次实绩逐条列出，不按返回顺序选一次代表全程。
    merge = len(events) <= 1 and len({normalized(name) for name, _, _ in rows}) == len(rows)
    groups = {}
    lines = []
    for name, status, details in rows:
        group = groups.setdefault(status, []) if merge and status else []
        if not group:
            lines.append(group)
        group.append((name, status, details))
    result = []
    for group in lines:
        if len(group) == 1:
            result.append("，".join(filter(None, group[0])))
        else:
            names = [f"{name}（{details}）" if details else name for name, _, details in group]
            _, status, _ = group[0]
            result.append(f"{inline_label('、'.join(names), leading=False)}均为“{status}”")
    return result


def next_step(row, title, state, party, line, measure, unit, observed="", risk=""):
    """进度关联只支持向对方核实进度。实绩、待核数量和预计风险各按本笔依据说明。"""
    which = inline_label(f"{title}（{state}）" if state else title)
    progress = ""
    if state and not observed:
        who = f"向{party}" if party else ""
        progress = f"建议先{who}核实{which}的实际进度。"
        which = "这笔"
    if row.gap == "unit_mismatch":
        check = f"核对{which}的单位与{measure}是否一致"
    elif row.eligible is False:
        amount = f"这 {number(row.baseline)} {row.unit}" if row.baseline is not None and row.unit else ""
        if risk:
            return f"{progress}{amount or which}尚未计入{measure}。{risk}"
        subject = amount if progress and amount else which + amount
        check = f"核对{subject}计入{measure}还需满足哪些条件"
    elif row.difference is not None and row.difference > 0:
        amount = f"{number(row.difference)} {unit}"
        if risk:
            return f"{progress}还差 {amount}。{risk}"
        if observed:
            check = f"核实{which}还差的 {amount}中有多少能计入{measure}"
        elif state:
            check = f"核对所缺 {amount}对应的{line}"
        else:
            check = f"核实{which}还差的 {amount}是否有未登记的{line}"
    elif row.gap == "missing_zero_rule":
        check = f"核实{which}在没有计入明细时如何计算{measure}"
    else:
        check = f"核对{which}的{line}和计入量"
    if observed:
        contact = f"。可向{party}核实进度" if party else ""
        return f"建议从{observed}查起，{check}{contact}"
    if progress:
        return f"{progress}另{check}" + (f"。{risk}" if risk else "")
    return f"建议{check}"


def snapshots(follow, items, titles, zone, issues):
    """上游已按实际参照键和时点核实每行。若有主体不再可见，不能摘取剩余主体另造一组。"""
    rows = []
    for snapshot in getattr(follow, "resources", ()):
        keys = tuple(dict.fromkeys(snapshot.members))
        if len(keys) < 2 or not all(k in items for k in keys):
            continue
        if not _identified(snapshot):
            issues.append("缺少能核对快照来源的名称或关联。")
            continue
        if (not isinstance(snapshot.amount, Decimal) or not snapshot.amount.is_finite()
                or not event_instant(snapshot.at) or not snapshot.unit
                or any(items[k].unit != snapshot.unit for k in keys)):
            issues.append("快照的数量、单位或时点无法核实。")
            continue
        stamp = moment(snapshot.at, zone)
        rows.append(((frozenset(keys), normalized(snapshot.label), normalized(snapshot.quantity), stamp), keys, snapshot))
    # 数值不同不代表用户能区分来源。同一组同名快照不按顺序暗选、不合并。
    counts = Counter(tag for tag, _, _ in rows)
    for tag, keys, snapshot in rows:
        if counts[tag] > 1:
            issues.append(f"无法区分同名的{snapshot.label}快照。")
            continue
        members = "、".join(titles[k] for k in keys)
        stamp = tag[-1]
        label = inline_label(snapshot.label)
        text = (f"{inline_label(members, leading=False)}可对照{label}的快照。"
                f"{stamp}，{snapshot.quantity} {number(snapshot.amount)} {snapshot.unit}。")
        fields = [*snapshot.values, ("快照时点", snapshot.at),
                  (snapshot.quantity, f"{snapshot.amount:f} {snapshot.unit}")]
        proof = source(snapshot.label, f"{members}通过“{snapshot.relation}”关联同一对象。", dict.fromkeys(map(tuple, fields)))
        # 一份正数快照只支持共同核实可调配量，不能当作已经分配给任何一笔。
        action = (f"建议确认{label}的 {number(snapshot.amount)} {snapshot.unit}中，"
                  f"有多少可调配给这 {len(keys)} 笔缺口") if snapshot.amount > 0 else ""
        yield keys, text, proof, action
