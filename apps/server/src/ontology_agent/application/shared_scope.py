"""核对同一比较的原词、两侧单值归属和分组预期。只给出待确认的读法，原提议仍用于补答。"""

import re
from dataclasses import dataclass, replace

from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.grounding.ontology_retrieval import normalized
from ontology_agent.agent.grounding.semantic_binding import _CLOCK
from ontology_agent.domain.grounding import Mention
from ontology_agent.domain.selection import DefinitionRef

from .fact_paths import directed_steps, hinted_steps, unique_step
from .local_goals import ProposedGoal, ProposedPath
from .local_names import MeasureResultRef
from .measure_names import _text_column
from .proposed_scope import ProposedPhrase, _labels, _simple


# 这类原词只表示要比较两项量，不能决定用哪一项差额，也不能代表任何记录已经可用。
ENOUGH = re.compile(r"(?:是否|能否|还|会)?(?:够不够|足不足|足够|够)(?:用|分|覆盖)?(?:吗|呢)?[？?]?")


def amount_columns(rows, owners):
    """按声明列出各候选主体的量。尚缺单位的量也参与排歧，不能凭权限或提示删掉竞争。"""
    return [
        ref for ref, row in rows.items() if ref.kind == "property" and row["objectType"] in owners
        and row.get("baseType") in ("decimal", "integer")
        and (row.get("role") in ("quantity", "amount") or "unit" in row or "unitProperty" in row)
    ]


def difference_condition(goal: ProposedGoal, phrase: ProposedPhrase, measures=None) -> bool:
    """仅判断条件是否回指本项已选差额。方向和真实过滤仍须按原问及完整口径核实。"""
    if phrase.role != "condition" or not isinstance(goal.target, MeasureResultRef) or goal.target.part != "difference":
        return False
    if phrase.candidates == {goal.target}:
        return True
    if not measures or goal.measure not in measures or len(phrase.candidates) != 1:
        return False
    # 对照时，差额的提示可以指向本口径的基准列。仅有列号不能改变原话里的总量或方向。
    from .batch_terms import short_difference

    ref, = phrase.candidates
    base = measures[goal.measure].definition["measure"]["baseline"]
    return (isinstance(ref, DefinitionRef) and ref.kind == "property" and ref.ref == base["quantity"]
            and (short_difference(phrase.mention.text) or normalized(phrase.mention.text) == normalized(goal.target.label)))


def property_subject(phrase: ProposedPhrase) -> bool:
    """原词指向属性时按列核实用途，不能因它被标为主体就要求值等于类型全名。"""
    return phrase.role == "subject" and any(
        isinstance(r, DefinitionRef) and r.kind == "property" for r in phrase.candidates
    )


def _owner_hint(phrase: ProposedPhrase, owner: str) -> bool:
    """仅指向核量主体本身的提示，不替换明确的属性或另一端的候选。"""
    if len(phrase.candidates) != 1:
        return False
    ref, = phrase.candidates
    return isinstance(ref, DefinitionRef) and ref.kind == "objectType" and ref.ref == owner


def clock_scope(phrase: ProposedPhrase, owner: str) -> ProposedPhrase:
    """核量时，主体提示只限定钟点归属。保留原提议，实际时间列和端点仍按完整原问核准。"""
    if phrase.role == "time" and _owner_hint(phrase, owner) and _CLOCK.search(phrase.mention.text):
        return replace(phrase, candidates=frozenset())
    return phrase


def oriented_path(path: ProposedPath, owner: str, rows, *, to_owner: bool) -> ProposedPath | None:
    """只在同一版本的同一条直连上核实两个方向。操作决定查向，不能靠基数猜方向。"""
    if len(path.steps) != 1:
        return None
    step, = path.steps
    allowed = directed_steps({r: rows[r] for r in (step.start, step.end, step.relation) if r in rows})
    if path.start != step.start or step not in allowed:
        return None
    for hop in allowed:
        if (hop.end if to_owner else hop.start).ref == owner:
            return replace(path, start=hop.start, steps=(hop,))
    return None


def upper_path(path: ProposedPath, owner: str, rows) -> ProposedPath | None:
    """从核量主体反查上游名称，必须有单值归属。"""
    actual = oriented_path(path, owner, rows, to_owner=False)
    return actual if actual and actual.steps[0].single_valued else None


def _to_upper(goal, owner, rows):
    """正式读取仍须在两端分别核对完整目录中的竞争关系。"""
    if len(goal.paths) != 1 or not (path := upper_path(goal.paths[0], owner, rows)):
        return None
    return replace(goal, paths=(path,), relation=path.steps[0].relation)


def _common_upper(pair, owners, rows):
    """按签发目录把两端分别转为单值反查。显式错路不能当作缺边，同一端的两种描述只核一次。"""
    edges = directed_steps(rows)
    selected = {}
    for goal, owner in zip(pair, owners):
        for step in hinted_steps(goal.paths, edges):
            path = upper_path(ProposedPath(step.start, (step,)), owner, rows)
            if not path or selected.setdefault(owner, path) != path:
                raise QuantityGap("invalid_link")
    if len(selected) < len(owners):
        if not any(g.intent == "pair" for g in pair):
            raise QuantityGap("invalid_link")
        # 只补到同一个上游。后面仍须按原词、名称列和实际键核对两侧指向同一对象。
        choices = [
            {selected[o].end} if o in selected else {h.end for h in edges if h.start.ref == o and h.single_valued}
            for o in owners
        ]
        common = set.intersection(*choices)
        if len(common) != 1:
            raise QuantityGap("clarify")
        upper, = common
        for owner in set(owners) - selected.keys():
            start, = (r for r in rows if r.kind == "objectType" and r.ref == owner)
            hop = unique_step(start, upper, edges, owner_rows=rows)
            selected[owner] = ProposedPath(start, (hop,))
    if len({p.end for p in selected.values()}) != 1:
        raise QuantityGap("invalid_link")
    return tuple(replace(g, paths=(selected[o],), relation=selected[o].steps[0].relation)
                 for g, o in zip(pair, owners))


def _isolated(phrase, rows, subject, resource):
    """仅在未决项出现的限定必须自有唯一归属。另一端同样可用时，模型指定的列不能消除竞争。"""
    if len(phrase.candidates) != 1:
        return None
    ref, = phrase.candidates

    def fits(row):
        if phrase.role == "time":
            return row.get("role") == "deadline" and row.get("baseType") == "timestamp" and row.get("filterable")
        return phrase.role in ("condition", "reference") and _text_column(row, upstream=False)

    owners = {subject, resource}
    match, _, fields = _dimensions(phrase, owners, rows)
    if fields:
        return subject if fields == [ref] and rows[ref]["objectType"] == subject else None
    if match and match[2]:
        # 只见于未决项的异名分组没有独立的归属依据。
        return None
    fields = [r for r, row in rows.items() if r.kind == "property" and row["objectType"] in owners and fits(row)]
    return rows[ref]["objectType"] if fields == [ref] else None


def _crosses(goal, opposite, rows) -> bool:
    """只引用一条路径的缺口，必须能由另一侧的原词解释。不能假定某个纯本端的缺失也能解决。"""
    for phrase in set(goal.support).intersection(opposite.support):
        if len(phrase.candidates) == 1:
            ref, = phrase.candidates
            if isinstance(ref, DefinitionRef) and ref.kind == "property" and rows[ref]["objectType"] == opposite.paths[0].start.ref:
                return True
    return False


def difference_source(known, measures, *, offer=False):
    """反查基准所属的唯一发布口径。这里只找候选，不能证明用户问的是差额。"""
    paired = any(g.intent == "pair" for g in known)
    matches = []
    for g in known:
        base_read = g.operation == "read" and (
            offer or not paired and any(
                isinstance(r, MeasureResultRef) and r.part == "difference" for r in g.focus.candidates
            )
        )
        for query, item in measures.items():
            spec = item.definition["measure"]
            if base := spec.get("baseline"):
                diff = MeasureResultRef(query, "difference", base["differenceName"])
                if g.target == diff or base_read and g.target.ref == base["quantity"]:
                    matches.append((g, diff, spec["subject"]))
    return matches[0] if len(matches) == 1 else None


def shared_goals(
    goals: tuple[ProposedGoal, ...], rows, measures, *, delta: ProposedPhrase | None = None,
) -> tuple[ProposedGoal, ...] | None:
    """只合并同一所求下的两种量。未决目标可以复述已核条件，不得补入另一项读取或删除限定。"""
    known = [g for g in goals if g.operation != "unknown"]
    if len(known) != 2 or any(
        g.operation not in ("read", "measure") or g.gap != "none" or not g.target or g.target not in g.focus.candidates
        or g.operation == "read" and (not isinstance(g.target, DefinitionRef) or g.target.kind != "property")
        for g in known
    ):
        return None
    match = difference_source(known, measures, offer=delta is not None)
    if not match:
        return None
    source, difference, subject = match
    other = next(g for g in known if g is not source)
    if other.operation != "read" or other.claims or delta is None and difference not in source.focus.candidates:
        return None
    resource = rows[other.target]["objectType"]
    if subject == resource:
        return None
    try:
        batch, value = _common_upper((source, other), (subject, resource), rows)
    except QuantityGap:
        return None

    same_focus = source.focus.mention == other.focus.mention
    if source.operation == "read" or same_focus:
        # 比较本身不能证明用户问的是差额。差量可另有所求引文，也可由同一焦点下的陈述指出。
        # 两者都交给 batch_terms 按发布名称检查原词，不能把“总数”换成“缺多少”。
        if (
            not ENOUGH.fullmatch(other.focus.mention.text)
            or not (source.focus.candidates | other.focus.candidates) <= {source.target, other.target, difference}
        ):
            return None
        focus = source.focus
        if same_focus:
            if delta is None and len(source.claims) == 1:
                delta, = source.claims
            if not delta or source.claims and source.claims != (delta,):
                return None
            if delta.role != "condition" or not (
                delta.candidates <= {difference} or difference_condition(source, delta, measures)
            ):
                return None
            focus = replace(delta, role="focus", candidates=frozenset({difference}))
            # 同一原词转为待核差额焦点后，不能又交给文本列作为数据筛选。
            batch = replace(batch, support=tuple(p for p in batch.support if p != delta))
            value = replace(value, support=tuple(p for p in value.support if p != delta))
        elif source.claims:
            return None
        batch = replace(batch, operation="measure", focus=focus, target=difference, claims=())

    paths = {*source.paths, *other.paths}
    checked = {*source.support, *other.support}
    pending = [g for g in goals if g.operation == "unknown"]
    for goal in pending:
        if (
            goal.target is not None or goal.gap not in ("unsupported", "missing")
            or goal.focus != other.focus or not ENOUGH.fullmatch(goal.focus.mention.text)
            or not goal.paths or not set(goal.paths) <= paths or not set(goal.claims) <= set(source.claims)
        ):
            return None
        for phrase in goal.support:
            if phrase in checked:
                continue
            owner = _isolated(phrase, rows, subject, resource)
            if owner == subject:
                batch = replace(batch, support=(*batch.support, phrase))
            elif owner == resource:
                value = replace(value, support=(*value.support, phrase))
            else:
                return None
            checked.add(phrase)
    # 先核完全部额外限定再看缺口，解释与未决项的顺序无关。
    for goal in pending:
        if len(goal.paths) == 1:
            opposite = batch if goal.paths == other.paths else value
            if not _crosses(goal, opposite, rows) and not (opposite is batch and goal.claims):
                return None
    return batch, value


@dataclass(frozen=True)
class GroupCount:
    """用户给出的组数不是取数上限。只有完整定位的每一笔都有获准的维度值，才能计算实际组数。"""

    column: DefinitionRef
    label: str
    expected: int
    word: str | None = None

    def check(self, found: dict) -> tuple[tuple[str, ...], str]:
        """只按实际值去重，同名不同键仍逐笔核量。缺值时不能用已知的组数当作完整范围。"""
        name = self.column.ref.partition(".")[2]
        values = [p.get(name) for p in found.values()]
        if any(type(v) is not str or not v.strip() for v in values):
            return (), f"部分记录缺少{self.label}，无法核实分组范围。"
        groups = tuple(dict.fromkeys(values))
        if len(groups) != self.expected:
            return groups, f"按{self.label}查到 {len(groups)} 组，与所问的 {self.expected} 组不符，无法核对是否够用。"
        return groups, ""


_DIGITS = str.maketrans("零一二两三四五六七八九", "01223456789")
_COUNT = re.compile(r"([0-9]++|[零一二两三四五六七八九十百千万亿]++)\s*([个条处家种座]?)\s*([^\W\d_]\w*)")


def _positive(raw: str) -> int:
    """按完整数词取值。支持批量范围内的百位写法，不把“一百二”之类省略读法补成某个整数。"""
    if raw.isdecimal():
        return int(raw)
    digits = raw.translate(_DIGITS)
    if not re.fullmatch(r"[1-9]百(?:0[1-9]|[1-9]十[1-9]?)?|[1-9]?十[1-9]?|[1-9]", digits):
        raise QuantityGap("unsupported")
    hundreds, _, tail = digits.rpartition("百")
    tens, ten, units = tail.rpartition("十")
    return int(hundreds or 0) * 100 + int(tens or bool(ten)) * 10 + int(units or 0)


def _dimensions(phrase, owners, rows):
    """先用维度名称和别名核对指代。未获展示权的同名列也参与排歧。"""
    if phrase.role != "condition" or not (match := _COUNT.fullmatch(normalized(phrase.mention.text))):
        return None, {}, []
    term = match[3]
    units = {row["unitProperty"] for row in rows.values() if isinstance(row.get("unitProperty"), str)}
    dimensions = {
        r: _labels(row) for r, row in rows.items()
        if r.kind == "property" and row["objectType"] in owners and r.ref not in units
        and row["baseType"] == "string" and row.get("role") not in ("unit", "identifier")
    }
    return match, dimensions, [
        r for r, names in dimensions.items()
        if any(re.sub(r"(?:名称|简称|编号|代码|编码|别)$", "", name).endswith(term) or name == term for name in names)
    ]


def group_phrases(goals: tuple[ProposedGoal, ...], rows, measures) -> tuple[ProposedGoal, ...]:
    """在核验副本中区分分组与差额方向，连写和分写都交给同一口径和整句核验。"""
    from .batch_terms import group_prefix

    match = difference_source(goals, measures, offer=True)
    if not match:
        return goals
    source, difference, subject = match
    changes = {}
    for phrase in source.support:
        if phrase.role != "condition":
            continue
        word = phrase.mention
        prefix = group_prefix(word.text, difference.label)
        typed = _owner_hint(phrase, subject)
        # 空前缀表示整段就是差额方向。主体只说明归属，不能把它当作行筛选或把基准改成差额。
        if typed and prefix == "" and source.target == difference:
            changes[phrase] = replace(phrase, candidates=frozenset({difference}))
            continue
        if not prefix and not typed:
            continue
        # 提到类型只确定这一端，不能用它排除同一类型下的其他分组列。
        group = replace(phrase, candidates=frozenset()) if typed else phrase
        count, _, named = _dimensions(group, {subject}, rows)
        if prefix and not named:
            group = replace(group, mention=Mention(word.start, prefix))
            count, _, named = _dimensions(group, {subject}, rows)
        # 只有具名维度或完整数词和量词可进入分组核验。其余数字开头的值保留原样。
        if count and (named or count[2]) and group != phrase:
            changes[phrase] = group
    if not changes:
        return goals
    return tuple(replace(g, support=tuple(changes.get(p, p) for p in g.support)) for g in goals)


def group_condition(
    phrase: ProposedPhrase, owner: str, rows, *, excluded: set[DefinitionRef | None] | None = None,
) -> GroupCount | None:
    """原词优先。异名短指代只接受完整数词、量词与唯一文本提议，须向用户明示对应关系。"""
    if excluded is not None and (phrase.role == "quantity" or property_subject(phrase) and all(
        r not in excluded and rows[r].get("objectType") == owner and rows[r].get("role") not in ("name", "code")
        for r in phrase.candidates
    )):
        phrase = replace(phrase, role="condition")
    match, dimensions, columns = _dimensions(phrase, {owner}, rows)
    if not match:
        return None
    number, classifier, term = match.groups()
    word = None
    if not columns:
        # 以数字开头的名称仍可按原来明确的列名和值核对，不能仅凭数词改作计数。
        if not classifier:
            return None
        if (
            not _simple(term)
            or re.search(r"时|刻|号|代码|编码|单位|数量|以上|以下|左右|[吗呢呀啊了]", term)
            or any(term == row.get("unit") for row in rows.values())
        ):
            raise QuantityGap("unsupported")
        eligible = phrase.candidates
        if not eligible and excluded is not None:
            # 先在完整目录找出可提议的维度，再单独核展示权。撤去一列的权限不能让另一列成为唯一选项。
            eligible = {r for r in dimensions if r not in excluded and rows[r].get("role") not in ("name", "code")}
            if len(eligible) > 1:
                eligible = {r for r in eligible if rows[r].get("filterable") is True and rows[r].get("searchable") is True}
        if len(eligible) != 1:
            raise QuantityGap("clarify")
        proposed, = eligible
        aliases = dimensions.get(proposed, set())
        columns = [r for r, names in dimensions.items() if names & aliases]
        word = phrase.mention.text
    count = _positive(number)
    if count < 1 or len(columns) != 1 or phrase.candidates != set(columns) and (phrase.candidates or excluded is None):
        raise QuantityGap("clarify")
    column, = columns
    if not (rows[column].get("name") or "").strip():
        raise QuantityGap("incomplete")
    return GroupCount(column, rows[column]["name"], count, word)


def joint_limits(batch, value, rows, group: GroupCount | None):
    """两端已核定同一单值上游。只在待确认副本中分配没有列提示的共同条件。"""
    from .ground_claims import upper_name
    from .measure_plan import _NOW, _one

    upper = batch.paths[0].end
    subject, resource = batch.paths[0].start.ref, value.paths[0].start.ref
    owners = {subject, resource}
    fields = {r: d for r, d in rows.items() if r.kind == "property" and d["objectType"] in owners}
    shared = set(batch.support) & set(value.support)
    left = [p for p in batch.support if p not in shared]
    right = [p for p in value.support if p not in shared]
    for phrase in sorted(shared, key=lambda p: p.mention.start):
        named = phrase.role in ("subject", "reference") or phrase.role == "condition" and phrase.candidates
        if named and upper_name(phrase, {upper}, rows, by_scope=True):
            # 同一列与同一原词只能证明条件一致。取证与回看仍须比对两端实际指向的键。
            name = replace(phrase, role="reference", candidates=phrase.candidates or frozenset({upper}))
            left.append(name)
            right.append(name)
        elif not phrase.candidates and phrase.role == "time":
            # 观察词和业务日由口径端统一核对，不能当成第二个实际截止条件。
            if re.fullmatch(_NOW, phrase.mention.text) or phrase.mention.text in ("今天", "今日", "当日", "当天"):
                left.append(phrase)
                continue
            field = _one([r for r, d in fields.items() if d.get("role") == "deadline"
                          and d["baseType"] == "timestamp" and d.get("filterable")])
            if rows[field]["objectType"] != subject:
                raise QuantityGap("invalid_time")
            left.append(phrase)
        elif not phrase.candidates and phrase.role == "condition":
            # 分组列不作等值筛选。除此之外两端都有相容的检索列时，不能自动选快照端。
            field = _one([r for r, d in fields.items() if _text_column(d, upstream=False)
                          and (not group or r != group.column)])
            target = left if rows[field]["objectType"] == subject else right
            target.append(replace(phrase, candidates=frozenset({field})))
        else:
            raise QuantityGap("clarify")
    return replace(batch, support=tuple(left)), replace(value, support=tuple(right))
