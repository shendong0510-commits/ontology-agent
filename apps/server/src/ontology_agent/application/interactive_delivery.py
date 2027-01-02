"""把本次交付选择投影为桌面回答和对应依据。未被选中的探索结果不能单独作为结论。"""

from collections import Counter

from .advice_notes import explain_advice
from .evidence_lineage import evidence_path
from .group_totals import missing_total
from .interactive_outcomes import linked_outcomes
from .interactive_values import Statement, _verdict, pending_filters
from .object_links import ObjectLookup


def _identity_labels(lines):
    """汇总、单笔与建议共用同一份标题。同一原件若有多种用途，不能按出现顺序选一个。"""
    roles = {}
    for _, line in lines:
        for record, role in line.identity_roles:
            if roles.setdefault(record, role) != role:
                roles[record] = None
    return {record: f"{role} · {record.title}" for record, role in roles.items()
            if role and record.title != role and not record.title.startswith(f"{role} · ")}


def _items(line: Statement, cid: str, refs, *, labels=None):
    """同一份原件在事实和建议间共用引用。来路或获准列不同的原件仍须分别核对。"""
    return [dict(ref=refs.setdefault(item, f"{cid}_{i}"), state="verified",
                 label=labels.get(item, item.title) if labels else item.title, coverage=item.coverage,
                 values=[dict(name=n, value=v) for n, v in item.values])
            for i, item in enumerate(dict.fromkeys(line.evidence), 1)]


def _row(line, groups):
    """表格组号不使用取证句柄。同名列按原顺序并列展示，不能让后值覆盖前值。"""
    if not line.title or not line.fields or not line.group:
        return None
    cells = {}
    for name, value in line.fields:
        if name.strip() and value.strip():
            cells.setdefault(name.strip(), {})[value] = None
    if cells:
        return dict(group=groups.setdefault(line.group, f"g{len(groups) + 1}"), subject=line.title,
                    fields=[dict(name=k, value="、".join(v)) for k, v in cells.items()])


def _single_summary(first: Statement, others):
    """单笔默认只显示直答，补回本笔已核字段。另有同源明细表时仍让表格逐笔说明。"""
    sources = set(first.subjects) | {r.source for r in first.evidence if r.source}
    sizes = Counter(line.group for line in others)
    covered = set(first.embedded_fields)
    for line in others:
        if sources.isdisjoint(line.subjects):
            continue
        if sizes[line.group] > 1:
            return first.lead
        # 一个主体可以同时有核量和比较。独立结果只收起同一笔已展示的同名同值列。
        covered.update(line.fields)

    # 判断、差额和覆盖结果可在直答中换成短句。整项匹配，防止同值异名或数字前后缀误判。
    lead = f"，{first.lead}，".replace("。", "，")

    def mentioned(term):
        return f"，{term}，".replace("。", "，") in lead

    titles = set(first.title.removeprefix("所选记录中，").split(" · "))
    if first.group == "checks":
        covered.update(first.fields[:2])  # 核对项与结果已连成一句。
    extra = []
    for name, value in dict.fromkeys(first.fields):
        if (name, value) in covered or value in titles:
            continue
        pair = f"{name} {value}"
        if mentioned(pair) or mentioned(f"{name}为 {value}") or name == "结果" and mentioned(value):
            continue
        # 时间判断的行把布尔结论和时长合在一格，直答中二者分别给出。
        verdict = value.partition("（")[0]
        if verdict in ("是", "否") and mentioned(_verdict(name, verdict == "是") or f"{name} {verdict}"):
            continue
        extra.append(pair)
    if first.inclusion_note and not mentioned(first.inclusion_note):
        extra.append(first.inclusion_note)
    return first.lead + ("，".join(extra) + "。" if extra else "")


def _summary(facts):
    """只对同一项的并列结果报数，不对不同行的数值做新运算，也不把部分选择说成全量。"""
    visible = [(line, claim) for line, claim in facts if not line.supporting and not line.matched] or facts
    # 空集仍可单独查看。分组合计和规则名单没有单一主体，分别由表格行和实有原件识别。
    visible = [(line, item) for line, item in visible
               if line.subjects or "row" in item or any(record.source for record in line.evidence)] or visible
    first, claim = visible[0]
    related = [(line, item) for line, item in visible if line.group == first.group]
    if len(related) == 1:
        if not first.lead:
            return first.text, [claim["claimId"]]
        summary = _single_summary(first, [line for line, item in visible[1:] if item.get("role") == "primary"])
        if first.lead != first.text or summary != first.lead:
            claim["role"] = "supporting"
        return summary, [claim["claimId"]]
    if any("row" not in item for _, item in related):
        return "", []
    first_values = [line.highlight or line.fields[0] for line, _ in related]
    if first.group == "checks":
        statuses = {line.fields[1][1] for line, _ in related}
        if len(statuses) == 1 and len({line.title for line, _ in related}) == 1:
            labels = "、".join(dict.fromkeys(value for _, value in first_values))
            return f"{first.title}，{labels}均{statuses.pop()}。", [item["claimId"] for _, item in related]
        # 跨主体的核对项可能相同、判断却不同。保留逐行对照，不把列名汇总成结果。
        return "", []
    labels = {name for name, _ in first_values}
    if len(labels) != 1:
        return "", []
    n, label = len(related), first_values[0][0]
    if n > 4:
        # 大名单逐行引用，不把所有脚注铺在首句。
        return f"本次查到 {n} 条记录。", []
    refs = [item["claimId"] for _, item in related]
    owner = first.title + "，" if len({line.title for line, _ in related}) == 1 else ""
    grouped = first.group.startswith("totals-")
    if len(set(first_values)) == 1:
        # 相同结果只报一次。分组名说明合计的范围，普通明细的逐笔称呼留在表内。
        subjects = "、".join(line.title for line, _ in related) if grouped else f"{owner}{n} 笔记录"
        return f"{subjects}的{label}均为{first_values[0][1]}。", refs
    if grouped or any(line.highlight for line, _ in related):
        # 表格首列可能是带布尔方向的时长，按已核摘要量与同一笔主体配对，不重新读数或汇总。
        values = "、".join(f"{line.title} {value}" for (line, _), (_, value) in zip(related, first_values))
        return f"{label}为{values}。", refs
    values = "、".join(value for _, value in first_values)
    return f"{owner}{n} 笔记录的{label}分别为{values}。", refs


def _place_limit(goal, line, claim):
    """直答可代替单笔原句，表格只显示字段。给实际可见的各个位置填入同一条说明。"""
    direct = goal.get("summaryRefs") == [claim["claimId"]]
    if line.local_limit is None:
        return False
    if goal.get("summary") and claim.get("role") == "supporting":
        # 有引用也不保证摘要沿用了原句。仅限本笔独占直答且能完整补入说明时收回整体提示。
        if not direct or not line.local_limit:
            return False
    if not line.local_limit:
        return True
    if row := claim.get("row"):
        name = "跟进" if line.advice_gap else "缺项"
        if any(cell["name"] == name for cell in row["fields"]):
            return False  # 同名业务列不能改写，也不能据其文字推断已显示了缺项。
        row["fields"].append(dict(name=name, value=line.local_limit))
    claim["text"] += line.local_limit
    if direct:
        goal["summary"] += line.local_limit
    return True


def _limits(goal, facts):
    """只收回有同源、同主体的可见说明。独立缺项即使只在折叠来源里也须留在整体。"""
    seen = {key for line, _ in facts for key in line.explained_limits}
    shared = seen | {key for line, _ in facts if line.local_limit is None for key, _ in line.limits}
    visible = set()
    pending = []
    for line, claim in facts:
        if not line.limitation:
            continue
        # 角色在直答生成后才确定。没有摘要时工作台会展开辅助项，摘要已列的一笔也不算收起。
        if (not goal.get("summary") or claim.get("role") != "supporting"
                or claim["claimId"] in goal.get("summaryRefs", ())):
            visible.update(key for key, _ in line.limits)
        if not any(key in shared for key, _ in line.limits) and _place_limit(goal, line, claim):
            seen.update(key for key, _ in line.limits)
        else:
            pending.append(line)
    reasons, folded, other = Counter(), Counter(), {}
    for line in pending:
        if not line.limits or line.advice_gap:
            key = line.advice_source if not line.gap else None
            other.setdefault(key or (line.subjects, line.evidence, line.limitation), line.limitation)
            continue
        for key, label in line.limits:
            if key not in seen:
                reasons[label] += 1
                if key not in visible:
                    folded[label] += 1
                seen.add(key)
    details = []
    for label, n in reasons.items():
        scope = ""
        if hidden := folded[label]:
            scope = "（仅列在来源依据中）" if hidden == n else f"（其中 {hidden} 条仅列在来源依据中）"
        details.append(f"{n} 条{label}{scope}")
    return "".join(other.values()) + ("，".join(details) + "。" if details else "")


def statements(report, *, gaps=None):
    """交付和行动接续共用原断言顺序及结构化来源，不反解析正文或公开编号。"""
    lines = tuple(dict.fromkeys((*linked_outcomes(report, gaps=gaps), *pending_filters(report))))
    if getattr(report, "notes", ()):
        lines = explain_advice(report, lines)
    for i, line in enumerate(lines, 1):
        yield f"{report.prefix}_{i}", line


def project(report, ref, claim, *, object_link: ObjectLookup | None = None):
    """展示文本只由当前复核通过的结构化值产生，模型提供的自由文本不进入业务结论。"""
    claims, facts, refs, groups, sources = [], [], {}, {}, set()
    unresolved = []
    lines = tuple(statements(report, gaps=unresolved))
    labels = _identity_labels(lines) if claim else None
    for cid, line in lines:
        items = _items(line, cid, refs, labels=labels)
        if claim and claim != cid:
            continue
        if not items:
            if line.limitation and line.kind == "fact":
                unresolved.append(line.limitation)
            continue
        if claim:
            limitation = line.limitation + line.detail_limit
            detail = dict(claimId=claim, items=items, formula=line.formula,
                          limitations=[limitation] if limitation else [])
            if path := evidence_path(line, refs):
                detail["lineage"] = path
            # 引用在各断言间复用，公开定位只对这次打开的原件逐条授权。
            if object_link:
                for record, item in zip(dict.fromkeys(line.evidence), items, strict=True):
                    if record.source and (url := object_link(report.access, *record.source)):
                        item["objectUrl"] = url
            return detail
        entry = dict(goalId=report.goal, kind=line.kind, claimId=cid, asOf=report.intent.as_of,
                     text=line.text, evidenceRefs=[item["ref"] for item in items])
        if line.kind == "fact":
            facts.append((line, entry))
            sources.update(item.source for item in line.evidence if item.source)
            if row := _row(line, groups):
                entry["row"] = row
            if line.supporting:
                entry["role"] = "supporting"
            elif "row" in entry:
                entry["role"] = "primary"
        claims.append(entry)
    if claim:
        return None
    goal = dict(goalId=report.goal, kind="fact", coverage="complete")
    if not claims:
        goal.update(coverage="unknown", gap="".join(unresolved) or "未查到能回答这个问题的相关记录。")
    elif facts:
        goal["sourceCount"] = len(sources)
        summary, ids = _summary(facts)
        if summary:
            goal["summary"] = summary
            if ids:
                goal["summaryRefs"] = ids
        gaps = _limits(goal, facts) + "".join(unresolved)
        if missing_total({f.handle: f for f in report.facts}, report.requested, report.focus):
            gaps += "尚未核实合计，以上仅列出已查记录。"
        if not gaps and report.partial:
            gaps = "补查未完成，以上是已经核实的结果。"
        if gaps:
            goal["gap"] = gaps
        if gaps or any(line.limitation for line, _ in facts):
            goal["coverage"] = "partial"
    return {**ref, "readOnly": True, "endReason": "delivered" if claims else "insufficient_evidence",
            "goals": [goal], "claims": claims}
