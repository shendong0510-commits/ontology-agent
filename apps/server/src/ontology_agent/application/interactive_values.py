"""把已核集合、判断与度量投影为业务事实。展示名来自获准的列，实际关联由逐层原键确定。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import CatalogRef
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.event_window import event_instant
from ontology_agent.domain.selection import DefinitionRef

from .batch_review import _conditions, _gap
from .business_sources import BusinessSources
from .derive_facts import Compared, Evaluated, Measured
from .interactive_titles import (
    ComparisonLabel, TitleOptions, TitleSource, aliases, distinguish, settled_links, subject, title_path,
)
from .local_names import OutputRef
from .measure_lookup import key as business_key
from .object_plan import moment
from .object_sets import ObjectSet
from .path_names import single_valued
from .path_plan import _end
from .quantity_presentation import number, subtotal
from .read_result import Finding, chain, column_key


def link_origin(node, key):
    """同一主体向不同方向查同一条边，缺项和独立查空依据不能串用。"""
    return node.via.link.ref, node.via.direction, key


@dataclass(frozen=True, repr=False)
class RecordHop:
    """本条原件所在的查询、直接上游查询和本次实际选中的父记录。回执及实键只供服务端连边。"""

    receipt: str
    parent_receipt: str | None
    parents: tuple
    label: str


@dataclass(frozen=True)
class Record:
    """展示所依赖的一笔实际记录。窗口、过滤条件与计算方式通过依据查看。"""

    title: str
    values: tuple[tuple[str, str], ...]
    coverage: str
    # 两笔同名同值的原件仍是两笔。来路影响去重，不输出内部键或回执。
    origin: tuple = ()
    # 同一行可以有多种来路和展示列。只有真实对象填此项，规则、空页、算式不增加记录数。
    source: tuple = ()
    # 路径投影不改变原件相等性，跨断言仍沿用先前签发的引用。
    hop: RecordHop | None = field(default=None, compare=False, repr=False)


class AdviceSource(NamedTuple):
    """说明所指的判断、主体、选中分笔和实读定义。仅真实的超期预警优先展示原话。"""

    decision: str
    subject: tuple
    member: tuple
    origin: tuple
    definition: CatalogRef
    late: bool


@dataclass(frozen=True)
class Statement:
    """一段可单独复核的事实。编号由任务和顺序产生，不使用平台键。"""

    text: str
    evidence: tuple[Record, ...]
    formula: str
    gap: str = ""
    subjects: tuple = ()
    matched: bool = False
    kind: str = "fact"
    # 短答和行均从已核值直接构建，不反解析正文。组号只在本次投影内有效。
    title: str = ""
    fields: tuple[tuple[str, str], ...] = ()
    lead: str = ""
    highlight: tuple[str, str] | None = None
    group: str = ""
    supporting: bool = False
    priority: bool = False
    # 汇总原因按核实过的来源和主体去重。同名规则、不同方向的关联不能互相覆盖。
    limits: tuple[tuple[tuple, str], ...] = ()
    # 名单已逐笔写明的规则缺项不再计入全局汇总，其他筛选条件仍保留各自的说明。
    explained_limits: tuple[tuple, ...] = ()
    # 仅供同一断言去重，记录直答已点名的补充来源，不能据此增加建议归属。
    named_sources: tuple = ()
    # 单笔直答和正文共用核算时确认的计入笔数，不额外增加明细表列。
    inclusion_note: str = ""
    # 身份对照已展示的对象和列。只用于收起同一笔的重复字段，不进入工作台。
    identity_columns: tuple = ()
    # 仅在展开原件时补充关系端名，不改变原件、断言或引用的去重。
    identity_roles: tuple[tuple[Record, str], ...] = field(default=(), compare=False)
    # 缺少行动依据会影响回答完整性，但不使已核实的事实主体失去追问资格。
    advice_gap: str = ""
    # 同一发布规则对多笔记录的行动限制只汇总一次，不能凭名称合并不同依据。
    advice_source: DefinitionRef | None = None
    # 跟进说明只属于生成这项待办的判断、主体、分笔和实际来源。时序列另核展示权。
    note_source: AdviceSource | None = field(default=None, compare=False)
    time_fields: tuple = field(default=(), compare=False)
    # 只影响本条依据的解释，不影响整问的回答完整性。
    detail_limit: str = ""
    # 正文已直接写入的表格字段。仅用于直答去重，不改变断言和原件的相等性。
    embedded_fields: tuple[tuple[str, str], ...] = field(default=(), compare=False)
    # None 保留整体说明，空串表示本笔原句和展示值已经写明。其余说明按最终可见位置补入。
    local_limit: str | None = field(default=None, compare=False)

    @property
    def limitation(self) -> str:
        """正文和原件都展示两类缺口，追问核对事实时只看 gap。"""
        return self.gap + self.advice_gap


def stamp(report, raw, *, detail=False):
    """同一业务日收起重复的日期。跨日和展开依据时保留日期。"""
    instant = event_instant(raw)
    if instant is None:
        return "未核实"
    zone = ZoneInfo(report.zone)
    text = moment(raw, zone)
    if not detail and instant.astimezone(zone).date() == event_instant(report.intent.as_of).astimezone(zone).date():
        return text.split(" ", 1)[1]
    return text


def shown(report, column, values, *, detail=False) -> str:
    """单位只取该行同版列或正式定义，保留原始编号、实零与空值的区别。"""
    doc = column.definition
    value = values.get(column_key(column))
    if value is None or type(value) is str and not value.strip():
        return "未填写"
    if doc.get("baseType") == "timestamp":
        return stamp(report, value, detail=detail)
    if type(value) is bool:
        return "是" if value else "否"
    if doc.get("baseType") in ("decimal", "integer"):
        unit = doc.get("unit") or values.get(doc.get("unitProperty", "").partition(".")[2])
        if unit:
            return f"{value if detail else number(value)} {unit}"
    return str(value)


_KEY_ROLES = {"identifier", "code", "id", "key", "primaryKey", "foreignKey"}


def _short_name(node, column, text):
    """仅按获准展示的限定编号及发布分隔符取短名。没有分隔符时不截取内部键。"""
    scope = node.owner.detail.definition.get("scopedIdentifier") or {}
    separator = scope.get("separator")
    if (scope.get("code") == column.ref.ref and isinstance(separator, str) and separator
            and DefinitionRef(*column.ref) in node.permits_used[-1].right.display
            and column.definition.get("role") not in _KEY_ROLES - {"code"}
            and (column.ref != node.owner.primary_key.ref or separator in text)):
        return text.rsplit(separator, 1)[-1].strip()
    return ""


def _caption(report, node, row, detail):
    """原件列保留完整显示名。正文优先用发布的业务名称和限定编号的短名，不拼接主键。"""
    for column in node.display:
        doc = column.definition
        raw = row.properties.get(column_key(column))
        if raw is None or isinstance(raw, str) and not raw.strip():
            continue
        if not detail and (DefinitionRef(*column.ref) not in node.permits_used[-1].right.display
                           or column.ref in _bridges(report)):
            continue
        text = shown(report, column, row.properties)
        if detail:
            yield text
        elif short := _short_name(node, column, text):
            yield short
        elif column.ref != node.owner.primary_key.ref and doc.get("role") not in _KEY_ROLES - {"code"} and (
            doc.get("role") == "name" or doc.get("searchable") or len(node.display) == 1
        ):
            yield text


def _query_keys(node):
    """只用本层首次读取的实键去重定位。补列可能换序，不能用后一次回执给原件编号。"""
    start = len(node.parent.groups) if node.parent else 0
    if start >= len(node.groups):
        return node.keys
    return tuple(dict.fromkeys(business_key(node.owner, item["key"])
                               for page in node.groups[start].result.pages or () for item in page.items))


def _numbered(title, index, complete):
    """只有核全同名组才能用组内序号，否则明确标出原查询位置。"""
    return f"{title}（同名第 {index} 笔）" if complete else f"{title}（原查询第 {index} 条）"


def identity(report, value, row, *, detail=False):
    """按原集合中获准展示的同名对象编号。筛选或点选后只沿同一查询找早先核过的名称。"""
    def caption(item):
        return " · ".join(dict.fromkeys(_caption(report, value, item, detail)))

    title = caption(row)
    keys = _query_keys(value)
    if title:
        # 不得从原页读被过滤行的属性。补列或点选只回到同一查询的完整获准集合。
        rows = value.rows
        if len(rows) != len(keys) or len(value.groups) > 1 + (len(value.parent.groups) if value.parent else 0):
            rows = next((node.rows for f in report.facts if isinstance(f.result, ObjectSet)
                         for node in chain(f.result) if node.owner == value.owner and node.display == value.display
                         and len(node.rows) == len(keys) and _receipt(node) == _receipt(value)), rows)
        matches = tuple(r.key for r in rows if caption(r) == title)
        if len(matches) <= 1:
            return title
        if len(rows) == len(keys) and row.key in matches:
            return _numbered(title, matches.index(row.key) + 1, True)
    position = (keys if row.key in keys else value.keys).index(row.key) + 1
    if title:
        return _numbered(title, position, False)
    return f"{value.owner.detail.definition.get('name') or '记录'}第 {position} 条"


def relation(node):
    if node.via:
        try:
            return _end(node.via.link.definition, node.via.direction)
        except (KeyError, QuantityGap):
            # 方向已核准但没有可读端名时，不把接口名放入回答。
            pass
    return node.owner.detail.definition.get("name") or "关联记录"


def visible(report, fact, value):
    """补列后的同一组原件沿用已选列。筛选、分区或核算内部列不能借此取得展示资格。"""
    requested = set(fact.columns)
    pending = set(fact.requires)
    for prior in reversed(report.facts):
        if prior.handle not in pending or not isinstance(prior.result, ObjectSet):
            continue
        pending.update(prior.requires)
        if any(n.owner == value.owner and n.groups and len(n.groups) <= len(value.groups)
               and n.groups[-1] is value.groups[len(n.groups) - 1] for n in chain(prior.result)):
            requested.update(prior.columns)
    requested.update(item.property for item in value.permits_used[-1].scope[-1])
    return tuple(c for c in value.columns if DefinitionRef(*c.ref) in requested and c not in value.display
                 and c.ref != value.owner.primary_key.ref)


def role_of(node, column):
    """优先使用发布角色。没有声明角色时，时间列还可使用当前获准的版本化用途。"""
    grant = node.permits_used[-1].right
    return column.definition.get("role") or dict(getattr(grant, "time_roles", ())).get(DefinitionRef(*column.ref))


def linked_keys(facts):
    """只登记本次实际返回的单值邻接。沿另一条路径读到同一对象时，也可收起重复的关联编号。"""
    adjacent = defaultdict(set)
    for fact in facts:
        if not isinstance(fact.result, ObjectSet):
            continue
        for node in chain(fact.result):
            if not node.via:
                continue
            edge, direction = node.via.link.definition, node.via.direction
            outgoing = single_valued(edge, direction)
            incoming = single_valued(edge, "forward" if direction == "reverse" else "reverse")
            for row in node.rows:
                for origin in row.origins:
                    if outgoing:
                        adjacent[subject(node.parent, origin)].add(row.key)
                    if incoming:
                        adjacent[subject(node, row.key)].add(origin)
    return adjacent


def _bridges(report):
    """口径中用来连边的外键可能没有列角色。显式点选也不能把它当成业务标签。"""
    result = set()
    # 只比较属性也可能读到已发布的归属键。识别它不要求本次恰好执行了对应的核量。
    for item in getattr(getattr(report, "catalog", None), "items", ()):
        spec = item.definition["measure"]
        parent = spec.get("parent") or {}
        keys = (spec.get("subjectForeignKey"), parent.get("subjectForeignKey"), parent.get("foreignKey"))
        result.update(ref for ref in item.requires if ref.kind == "property" and ref.ref in keys)
    for prior in report.facts:
        if isinstance(prior.result, Measured):
            rule = prior.result.binding.rule
            result.update(c.ref for c in (rule.detail_subject_key, rule.detail_parent_key, rule.parent_subject_key)
                          if c is not None)
    return result


def _granted(node):
    """补列可沿用本层早先的展示许可或单列许可，不能借父层读权。"""
    offset = len(node.parent.permits_used) if node.parent else 0
    return {ref for p in node.permits_used[offset:] for ref in (*p.right.display, *p.additional)}


def comparison_value(report, fact, node, row, column):
    """对照只使用本层已获准的业务列。筛选、隐式带回的键和借用的称呼不能代替所比属性。"""
    ref = DefinitionRef(*column.ref)
    right = node.permits_used[-1].right
    if column.ref == node.owner.primary_key.ref or ref == right.plant or ref not in _granted(node):
        return ""
    if column in node.display:
        if column.ref in _bridges(report) or role_of(node, column) in _KEY_ROLES - {"code"}:
            return ""
        text = shown(report, column, row.properties)
        return _short_name(node, column, text) or text
    if column not in business_columns(report, fact, row, node=node):
        return ""
    return shown(report, column, row.properties)


def focused_labels(report, fact, node, row, adjacent):
    """仅回填实际点名且获准作显示名的业务列。筛选权、桥接值和核算用键均无此用途。"""
    right = node.permits_used[-1].right
    selected = set(fact.columns).intersection(report.focus, right.display)
    if not selected:
        return
    bridges = _bridges(report)
    for column in node.display:
        ref = DefinitionRef(*column.ref)
        if ref not in selected or ref == right.plant or column.ref == node.owner.primary_key.ref or column.ref in bridges:
            continue
        value = row.properties.get(column_key(column))
        if value is None or not str(value).strip() or value == row.key or value in adjacent:
            continue
        role = role_of(node, column)
        text = shown(report, column, row.properties)
        if short := _short_name(node, column, text):
            yield ref, short
        elif role in ("code", "name") or not role and column.definition.get("searchable"):
            yield ref, text


def business_columns(report, fact, row, *, node=None, detail=False, covered=(), supplemental=False):
    """补查与比较共用展示列选择。已核归属键、单位和重复限定留在原件中，点名的业务列仍可见。"""
    value = node or fact.result
    columns = visible(report, fact, value)
    units = {d.definition.get("unitProperty") for d in columns}
    right = value.permits_used[-1].right
    day = value.owner.detail.definition.get("scopedIdentifier", {}).get("businessDate")
    focus = {f: i for i, f in enumerate(report.focus) if isinstance(f, DefinitionRef)}
    if focus and not detail:
        columns = sorted(columns, key=lambda c: focus.get(DefinitionRef(*c.ref), len(report.focus)))
    bridges = _bridges(report) if not detail else ()
    preferred = any(DefinitionRef(*c.ref) in focus or c.definition.get("role") in
                    ("status", "quantity", "forecast", "actualTime", "plannedTime", "deadline") for c in columns)
    for col in columns:
        if not detail:
            ref = DefinitionRef(*col.ref)
            role = role_of(value, col)
            if col.ref.ref in units or col.ref.ref in covered or role in _KEY_ROLES:
                continue
            if ref == right.plant or col.ref in bridges:
                continue
            # 重点列决定阅读顺序。把所有列都列作重点时，仍然只展示能解释判断的内容。
            if supplemental:
                raw = row.properties.get(column_key(col))
                if raw is None or isinstance(raw, str) and not raw.strip():
                    # 单独做过判空且点名展示的列是本笔核对结果。其他补查空列不占用主表。
                    if (ref not in focus or ref not in fact.columns or column_key(col) not in row.properties
                            or not any(t.field == ref and t.op == "absent" for t in value.where)):
                        continue
                if ref not in focus and (
                    ref.ref == day or not role and any(t.field == ref and t.op == "eq" for t in value.where)
                ):
                    continue
            if ref not in focus and preferred and len(columns) > 1:
                if not role and row.properties.get(column_key(col)) in (None, ""):
                    continue
        yield col


def cells(report, fact, row, *, node=None, detail=False, covered=(), supplemental=False):
    """只把已核过展示资格的列转为业务名称与原值。"""
    for col in business_columns(report, fact, row, node=node, detail=detail, covered=covered, supplemental=supplemental):
        yield col.definition["name"], shown(report, col, row.properties, detail=detail)


def lineage(node: ObjectSet, keys, anchor=None):
    """逐层保留真正通往所选主体的边。同一终点可以经过多笔中间记录，只展示本笔经过的那些记录。"""
    roots = [n for n in chain(node) if n.owner.detail.ref == anchor[0] and anchor[1] in n.keys] if anchor else []
    root = roots[0] if len(roots) == 1 else None
    while node:
        if root is not None:
            if root is node:
                keys = {anchor[1]} & set(keys)
                root = None
            else:
                links = node.ancestors(root)
                keys = {k for k in keys if anchor[1] in links.get(k, ())}
        selected = [row for row in node.rows if row.key in keys]
        if not selected:
            break
        yield node, selected
        keys = {pk for r in selected for pk in r.origins}
        node = node.parent


def _receipt(node: ObjectSet) -> str:
    """取首次取得本层的查询回执。按键补列增加页组，但不产生一条新关系。"""
    return node.groups[len(node.parent.groups) if node.parent else 0].result.receipt


def _coverage(report, node: ObjectSet) -> str:
    """只显示这个类型各份来源都已覆盖的最早截止时间，不用观察时间补缺。"""
    pages = node.groups[-1].result.pages if node.groups else ()
    through = [w["coveredThrough"] for p in pages for w in p.freshness if w["objectType"] == node.owner.name]
    return "数据截至 " + stamp(report, min(through, key=event_instant), detail=True) + "。" if through else "数据截止时间未知。"


def sources(report, node: ObjectSet, keys, *, fact: Finding | None = None, anchor=None):
    """原件和正文共用同一条来路。共享终点按本笔选择限制上游，独立查看时保留所有来路。"""
    result = []
    parents = {}
    path = tuple(lineage(node, keys, anchor))
    for node, selected in reversed(path):
        names = {}
        receipt = _receipt(node)
        coverage = _coverage(report, node)
        parent = _receipt(node.parent) if node.parent else None
        label = node.owner.detail.definition.get("name") or "记录"
        for row in selected:
            attrs = [(c.definition["name"], shown(report, c, row.properties, detail=True)) for c in node.display]
            if fact:
                attrs.extend(cells(report, fact, row, node=node, detail=True))
            selected_keys = tuple(k for k in row.origins if k in parents)
            if node.via:
                before = "、".join(parents[k] for k in selected_keys)
                attrs.append(("关联", before + " → " + relation(node)))
            names[row.key] = title = identity(report, node, row, detail=True)
            origin = (*subject(node, row.key), node.via.link.ref if node.via else None, row.origins)
            hop = RecordHop(receipt, parent, tuple(subject(node.parent, k) for k in selected_keys), label)
            result.append(Record(f"{label} · {title}", tuple(attrs), coverage, origin, subject(node, row.key), hop))
        parents = names
    if fact and path:
        result.extend(_origin_sources(report, fact, path))
    return tuple(dict.fromkeys(result))


def _origin_sources(report, fact, path):
    """从上游另查一条边时，带回决定该上游入选的原路径。共享类型或重名不代表命中。"""
    facts = {f.handle: f for f in report.facts}
    while not fact.origin:
        if len(fact.requires) != 1:
            return
        fact = facts[fact.requires[0]]
    original = facts[fact.origin]
    # 再次沿关系读取时，类型可能重复。按签发集合所在的实际查询组定位，不能按类型拼接旁支。
    source = fact.result
    for node, selected in path:
        if node.owner != source.owner or not node.groups or node.groups[-1] is not source.groups[-1]:
            continue
        for row in selected:
            if row.key in source.keys:
                yield from _basis(report, original, source, row)
        return


def _source(report, fact):
    return next(f for f in report.facts if f.handle == fact.requires[0])


def _title_columns(report, fact, node, bridges):
    """只在本层已获准的显示列与选中列里取名。普通文本可区分同名对象，不能独自充当名称。"""
    allowed = _granted(node)
    right = node.permits_used[-1].right
    units = {c.definition.get("unitProperty") for c in node.columns}
    for column in (*node.display, *visible(report, fact, node)):
        ref, doc = DefinitionRef(*column.ref), column.definition
        if (ref not in allowed or ref == right.plant or ref.ref in units or column.ref in bridges
                or column.ref == node.owner.primary_key.ref):
            continue
        role = role_of(node, column)
        if role == "deadline" and doc["baseType"] == "timestamp":
            yield column, "deadline"
        elif role == "code" and doc["baseType"] in ("string", "integer"):
            yield column, "code"
        elif doc["baseType"] == "string" and role in (None, "name"):
            yield column, "name" if role == "name" or doc.get("searchable") or column in node.display else "detail"


class SubjectTitles:
    """按本次已核报告的实键统一取名。先定称呼再构造断言，原件标题始终直接取自本次查询。"""

    def __init__(self, report):
        self.report = report
        self.adjacent = linked_keys(report.facts)
        self._names, self._sources, self._proof, self._positions = {}, {}, {}, {}
        self._labels = {}
        facts = [f for f in report.facts if isinstance(f.result, ObjectSet)]
        groups = {id(g): g.result for f in report.facts for g in f.groups}
        # 补查可以复用同一原页。缺页或夹入其他发布、快照时不能在不同查询间补名。
        if (any(g.stop or not g.pages or len(g.pages) != len(g.request_ids) for g in groups.values())
                or len({(p.release, p.data_snapshot) for g in groups.values() for p in g.pages}) != 1):
            return
        bridges, settled = _bridges(report), settled_links(report.facts)
        candidates = defaultdict(TitleOptions)
        compare = any(isinstance(f.result, Compared) and f.result.op == "equal" for f in report.facts)
        labels = defaultdict(dict)
        numbered = set()
        for fact in facts:
            levels = title_path(fact)
            scoped = {}
            for node, rows in levels:
                # 同一实键再次补列时可能倒序返回。没有可读名称也应沿用第一次的页内位置。
                group = node.groups[-1]
                if id(group) not in numbered:
                    numbered.add(id(group))
                    keys = _query_keys(node)
                    for i, key in enumerate(keys, 1):
                        self._positions.setdefault(subject(node, key), (i, len(keys) == len(node.rows)))
                columns = tuple(_title_columns(report, fact, node, bridges))
                for row in rows.values():
                    target = subject(node, row.key)
                    choices = candidates[target]
                    proof = TitleSource(fact, node, row.key)
                    raw = row.properties
                    caption = " · ".join(dict.fromkeys(_caption(report, node, row, False)))
                    if caption:
                        choices.direct.setdefault(caption, proof)
                        for c in node.display:
                            if (c.ref not in bridges and (text := raw.get(column_key(c)))
                                    and (short := _short_name(node, c, str(text)))):
                                scoped[target] = short
                    for col, kind in columns:
                        value = raw.get(column_key(col))
                        if value is None or not str(value).strip():
                            continue
                        if kind == "deadline":
                            if event_instant(value):
                                choices.deadlines.setdefault(stamp(report, value), proof)
                            continue
                        if value == row.key or value in self.adjacent.get(target, ()):
                            continue
                        if kind == "name" and col not in node.display:
                            choices.names.setdefault(value, proof)
                        if compare and value not in row.origins:
                            text = _short_name(node, col, str(value)) or str(value).strip()
                            label = col.definition["name"] if kind == "detail" else ""
                            part = ComparisonLabel(text, proof, col.ref.ref, label)
                            labels[target].setdefault(col.ref, {}).setdefault(text, part)
            for target, source, proof in aliases(fact, levels, scoped, settled):
                candidates[target].linked.setdefault((source, scoped[source]), proof)

        # 同一名称来自多次核准读取只算一次。多义关联不挑第一条，重名主体仍逐笔区分。
        used = defaultdict(list)
        for target, choices in candidates.items():
            title, proof = choices.choose()
            if title:
                used[target[0], title].append(target)
                self._sources[target] = proof
            if compare:
                # 补查不能覆盖同一实键同一列上的冲突值。已核单值关系可以提供另一种业务称呼。
                parts = [part for values in labels[target].values() if len(values) == 1 for part in values.values()]
                if len(choices.linked) == 1:
                    ((_, short), source), = choices.linked.items()
                    parts.append(ComparisonLabel(short, source))
                self._labels[target] = tuple(sorted(parts, key=lambda c: bool(c.label)))
        for (_, title), targets in used.items():
            for i, target in enumerate(targets, 1):
                position, complete = self._positions.get(target, (i, True))
                self._names[target] = title if len(targets) == 1 else _numbered(title, i if complete else position, complete)

    def name(self, node, row):
        """重名用报告内固定顺序区分。缺少可靠名称时仍按原始页顺序编号。"""
        target = subject(node, row.key)
        if target in self._names:
            return self._names[target]
        if target in self._positions and not any(_caption(self.report, node, row, False)):
            return f"{node.owner.detail.definition.get('name') or '记录'}第 {self._positions[target][0]} 条"
        return identity(self.report, node, row)

    def named(self, node, row):
        """区分已核名称与仅供同页定位的序号，无须解析已经写出的文案。"""
        return subject(node, row.key) in self._names

    def comparison_labels(self, item):
        """仅在已证实一一对应时取两端称呼。实键相同复用同一称呼，实键不同才需区分。"""
        if item.gap:
            return (), ()
        left, right = (self._labels.get((o.owner.detail.ref, o.key), ()) for o in (item.left[0], item.right[0]))
        return distinguish(left, right, same=item.value)

    def evidence(self, node, row):
        """只展开最终用到的补名原件，关联命中共享终点时按本笔来路裁剪。"""
        if any(_caption(self.report, node, row, False)):
            return ()
        key = subject(node, row.key)
        if key not in self._proof:
            self._proof[key] = tuple(dict.fromkeys(
                record for proof in self._sources.get(key, ())
                for record in sources(self.report, proof.node, (proof.key,), fact=proof.fact, anchor=proof.anchor)
            ))
        return self._proof[key]


def _business_context(report, node, row, who):
    """仅用这笔实际经过且只有一个对象的上游名称。多条来路不能任选一条作标题。"""
    if not any(_caption(report, node, row, False)):
        return ""
    for layer, rows in lineage(node, (row.key,)):
        if layer is node or len(rows) != 1:
            continue
        if any(_caption(report, layer, rows[0], False)):
            label = identity(report, layer, rows[0])
            return label if label != who else ""
    return ""


def show_row(report, fact, row, *, titles=None):
    """只在这笔结果需要独立说明时生成原值和来源，已并入判断的辅助行不再重复展开。"""
    titles = titles or SubjectTitles(report)
    node = fact.result
    values = row.properties
    adjacent = titles.adjacent.get(subject(node, row.key), ())
    columns = tuple(c for c in business_columns(report, fact, row)
                    if role_of(node, c) or values.get(column_key(c)) not in adjacent)
    if any(role_of(node, c) for c in columns):
        columns = tuple(c for c in columns if role_of(node, c) or c.definition["baseType"] != "string"
                        or c.definition.get("searchable") or not c.definition.get("filterable")
                        or DefinitionRef(*c.ref) in report.focus)
    fields = tuple((c.definition["name"], shown(report, c, values)) for c in columns)
    focus = tuple(pair for c, pair in zip(columns, fields) if DefinitionRef(*c.ref) in report.focus)
    who = titles.name(node, row)
    context = _business_context(report, node, row, who)
    title = " · ".join(filter(None, (context, who)))
    # 只查关系且两端都无名称时，仍要保留上游定位和关系名。
    if not fields and not titles.named(node, row) and node.parent:
        context = "、".join(identity(report, node.parent, p) for p in node.parent.rows if p.key in row.origins)
    if not fields and context:
        title, fields = context, ((relation(node), who),)
    text = sentence(title, fields)
    proof = (*sources(report, node, (row.key,), fact=fact), *titles.evidence(node, row))
    return Statement(text, tuple(dict.fromkeys(proof)), "直接读取原值",
                     subjects=(subject(node, row.key),), title=title, fields=fields,
                     lead=sentence(title, focus or fields),
                     highlight=fields[0] if columns and columns[0].definition["baseType"] in ("decimal", "integer") else None)


def sentence(title, fields):
    """单笔与表格共享同一组核准值。"""
    return "，".join(filter(None, (title, *(f"{k} {v}" for k, v in fields)))) + "。"


def _condition_value(op: str, value: object, kind: str | None) -> str:
    """空集依据展示筛选条件。判空操作不带值，布尔列的原始条件仍可能是文本。"""
    if op == "present":
        return "已填写"
    if op == "absent":
        return "未填写"
    if kind == "boolean" and value in ("true", "false"):
        value = value == "true"
    if type(value) is bool:
        return "是" if value else "否"
    text = str(value) if value is not None else ""
    return text if text.strip() else "未核实"


def show_set(report, fact, *, gaps_only=False, titles=None):
    """一笔结论对应一个实际终点。已证空集合可以直接回答，未决的关联不能解释为没有记录。"""
    titles = titles or SubjectTitles(report)
    node = fact.result
    if not gaps_only:
        for row in node.rows:
            yield show_row(report, fact, row, titles=titles)
    if (not node.rows and not node.gaps and not (fact.selection and not fact.selection.matched)
            and not node.has_unknown):
        label = node.owner.detail.definition.get("name") or "记录"
        text = f"未查到符合条件的{label}。"
        columns = (*node.display, *visible(report, fact, node))
        values = tuple(
            (c.definition["name"], _condition_value(term.op, term.value, c.definition.get("baseType")))
            for term in node.where for c in columns if term.field == DefinitionRef(*c.ref)
        )
        proof = Record(label, values, _coverage(report, node))
        yield Statement(text, (proof,), "未查到符合条件的记录。")
    for level in chain(node):
        yield from _missing(report, fact, level, titles)


def _pending_records(report, node, step):
    """未决行不进入命中名单。只从当次原页取已核准的显示名和缺项，不套用后续补列。"""
    group = node.groups[step.group]
    properties = {business_key(node.owner, r["key"]): r["properties"]
                  for page in group.result.pages for r in page.items}
    labels = {DefinitionRef(*c.ref): c.definition["name"] for c in group.select}
    for item in step.unknown:
        values = properties[item.key]
        display = tuple((c.definition["name"], shown(report, c, values, detail=True))
                        for c in node.display if DefinitionRef(*c.ref) in labels)
        missing = "、".join(labels[f] for f in item.fields)
        proof = Record(node.label, (*display, ("缺少筛选依据", missing)), "缺少筛选依据，暂时无法判断是否符合条件。",
                       (group.result.receipt, item.key), subject(node, item.key))
        parents = sources(report, node.parent, item.origins) if node.parent else ()
        yield item.key, missing, (*parents, proof)


def pending_filters(report):
    """每次实际筛选只报告一次。后续即使只交付计算或关联结果，也不能丢失上游未决项。"""
    seen = set()
    for fact in report.facts:
        if not isinstance(fact.result, ObjectSet):
            continue
        for node in chain(fact.result):
            for step in node.post_filters:
                marker = (node.groups[step.group].result.receipt, step)
                if not step.unknown or marker in seen:
                    continue
                seen.add(marker)
                if fact.selection and step.where == fact.selection.attributes:
                    # 联合筛选由判断名单逐键披露，不能再作为独立一组重复计数。
                    continue
                proof, causes = [], Counter()
                for _, missing, records in _pending_records(report, node, step):
                    proof.extend(records)
                    causes[missing] += 1
                detail = "，".join(f"{count} 条{node.label}缺少{fields}" for fields, count in causes.items())
                gap = f"{detail}，无法判断是否符合条件。"
                yield Statement(gap, tuple(dict.fromkeys(proof)), "只计入各项条件均已核实的记录。", gap,
                                lead="尚无可确认符合条件的记录。", supporting=True, group="pending-" + fact.handle)


def _missing(report, fact, node, titles):
    """路上未核实的记录不会出现在终点行中，仍须保留对应来源及未计入原因。"""
    for key, reason in node.gaps:
        parent = node.parent
        row = next(r for r in parent.rows if r.key == key)
        what = relation(node)
        gap = reason == "unresolved"
        status = "未核实" if gap else "未填写" if reason == "missing_key" else "未查到"
        text = f"{titles.name(parent, row)}，{status}关联的{what}。"
        proof = Record(what, (("核对结果", status),), "已核对这笔来源的关联返回。", link_origin(node, key))
        basis = (*sources(report, parent, (key,), fact=fact), *titles.evidence(parent, row), proof)
        yield Statement(text, tuple(dict.fromkeys(basis)), "按来源记录核实关联。",
                        text if gap else "", subjects=(subject(parent, key),),
                        limits=((proof.origin, f"{status}关联的{what}"),) if gap else ())


def _verdict(label, value):
    """保留发布定义的主语和否定方向。缺少输入时不把未知改写成肯定的否。"""
    if type(value) is not bool or "是否" not in label:
        return ""
    head, tail = label.split("是否", 1)
    if tail.startswith("有"):
        return head + ("" if value else "没") + tail
    if tail.startswith("已"):
        return head + (tail if value else "尚未" + tail[1:])
    if tail.startswith(("晚于", "早于", "超过", "符合", "一致", "相同")):
        return head + ("" if value else "不") + tail
    return ""


def _basis(report, fact, node, row):
    """主体可能来自一个筛过终点的集合。按真实边保留筛选依据，不漏掉终点实际命中的对象。"""
    end = fact.result
    if end is node:
        return sources(report, node, (row.key,), fact=fact)
    if end.owner.name != node.owner.name:
        upstream = next(n for n in chain(end) if n.owner == node.owner)
        keys = [k for k, ids in end.ancestors(upstream).items() if row.key in ids]
        return sources(report, end, keys, fact=fact, anchor=subject(node, row.key))
    return sources(report, node, (row.key,), fact=fact)


def duration_unit(unit):
    return {"minute": "分钟", "hour": "小时", "second": "秒", "day": "天"}.get(unit, unit)


def show_rule(report, fact, *, titles=None):
    """只认函数实际核过的输出。未知不是否，规则参数和上游时间仍可在依据中核对。"""
    titles = titles or SubjectTitles(report)
    value: Evaluated = fact.result
    source = _source(report, fact)
    node = value.source.original
    rule = value.rule.rule
    name = value.rule.function.definition.get("name") or "时间判断"
    focus = {o.key for o in report.focus if isinstance(o, OutputRef)
             and o.function == DefinitionRef(*value.rule.function.ref)}
    for row, item in zip(node.rows, value.items, strict=True):
        inputs, outputs, answers, missing, times, fields = [], [], [], [], [], []
        # 时间差与布尔判断由同一已核规则产生。只给出一项会丢失差距或不足整单位的命中。
        chosen = set(item["outputs"]) if value.related else focus & item["outputs"].keys() or set(item["outputs"])
        affected = frozenset(key for key in chosen if item["outputs"][key].get("missing"))
        absent = frozenset(key for output in affected for key in item["outputs"][output]["missing"])
        # 仅当缺项是本笔自己的属性，才能直接解释对应输出。关联最大值可能来自多笔共用的记录。
        own = bool(absent) and all(rule["inputs"][k]["source"].get("property", "").partition(".")[0] == node.owner.name
                                   for k in absent)
        missing_inputs = defaultdict(list)
        for key, cell in item["inputs"].items():
            spec = rule["inputs"][key]
            label = spec.get("label") or "判断时点"
            raw = cell.get("value")
            aggregate = spec.get("source", {}).get("aggregate")
            unknown = "未核实"
            if key in absent:
                # 原记录可以有值。只对本项明确带筛选的关联输入说明按条件未取得。
                if aggregate and aggregate.get("where"):
                    unknown = "筛选后未取得"
                    missing_inputs["未查到符合条件的"].append(f"「{label}」")
                else:
                    missing_inputs["缺少"].append(label)
            inputs.append((label + ("（关联最大值）" if aggregate else ""),
                           stamp(report, raw, detail=True) if raw else unknown))
            if raw and not spec.get("source", {}).get("parameter"):
                times.append((label, stamp(report, raw)))
        for key, cell in item["outputs"].items():
            spec = rule["outputs"][key]
            label = spec.get("label") or name
            v = cell.get("value")
            if v is None or cell.get("unknown"):
                text = "缺少判断依据"
                if key in chosen:
                    missing.append(label)
            elif type(v) is bool:
                text = "是" if v else "否"
            else:
                text = f"{v} {duration_unit(cell.get('unit', ''))}".strip()
            outputs.append((label, text))
            if key in chosen:
                if own and key in affected:
                    absent_labels = "、".join(rule["inputs"][k].get("label") or "判断时点" for k in cell["missing"])
                    text = f"未核实（缺少{absent_labels}）"
                fields.append((label, text))
                sentence = _verdict(label, v) if not cell.get("unknown") else ""
                answers.append(sentence or f"{label} {text}")
        if not answers:
            answers = [f"{n} {v}" for n, v in outputs]
        who = titles.name(node, row)
        head = " · ".join(filter(None, (_business_context(report, node, row, who), who)))
        text = "，".join((head, *answers)) + "。"
        if times:
            text += "，".join(f"{k} {v}" for k, v in times) + "。"
        target = subject(node, row.key)
        proof = Record(name, (("判断对象", head), *inputs, *outputs), "已核对规则版本、实际输入和判断结果。",
                       (value.rule.function.ref, target))
        causes = tuple(reason + "、".join(labels) for reason, labels in missing_inputs.items()) or ("缺少判断依据",)
        cause = "，".join(causes)
        gap = f"{head} {cause}，未能核实{'、'.join(missing)}。" if missing else ""
        limits = tuple(((proof.origin, affected, absent, i), label) for i, label in enumerate(causes)) if missing else ()
        # 关联比较核验过两个输出用同一对时点。整单位数为零也可能已超时，不能扔掉布尔判断。
        highlight = None
        if related := value.related:
            by_key = dict(zip(item["outputs"], outputs, strict=True))
            label, verdict = by_key[related.output]
            duration = by_key[related.duration]
            fields = [(label, "未核实" if missing else f"{verdict}（{duration[1]}）")]
            if missing:
                text = f"{head}，{cause}，无法判断{label}。"
            elif item["outputs"][related.output]["value"]:
                highlight = duration
        basis = (*_basis(report, source, node, row), *titles.evidence(node, row), proof)
        yield Statement(text, tuple(dict.fromkeys(basis)), f"按发布规则“{name}”逐笔核对。", gap,
                        (target,), title=head, fields=tuple(fields + times), lead=text,
                        limits=limits, highlight=highlight, local_limit="" if own and missing else None)
    if not value.items:
        yield from show_set(report, source, titles=titles)


def show_selection(report, fact, *, titles=None):
    """名单按原判断主体计数，沿关系补查后终点数可能不同。未决、已排除和实际命中分别留证。"""
    titles = titles or SubjectTitles(report)
    chosen = fact.selection
    source = _source(report, fact)
    node = source.original
    answer = "、".join(f"“{field.label}”为{'是' if expected else '否'}" for field, expected in chosen.terms)
    if chosen.attributes:
        # 筛选资格不授予原值展示权。只说明核过的条件和属性名，不复述用于过滤的原件。
        labels = {DefinitionRef(*d.ref): d.definition.get("name") or "该属性" for d in report.definitions
                  if d.ref.kind == "property"}
        for term in chosen.attributes:
            qualifier = {"absent": "为空", "present": "有值"}.get(term.op, "符合筛选条件")
            answer += f"且“{labels[term.field]}”{qualifier}"
    rows = {r.key: r for r in node.rows}
    names = "、".join(titles.name(node, rows[key]) for key in chosen.matched)
    count = len(chosen.matched) + len(chosen.excluded) + len(chosen.unknown)
    label = node.owner.detail.definition.get("name") or "记录"
    text = f"{answer}的{label}有 {len(chosen.matched)} 条"
    if names:
        text += f"（{names}）"
    lead = f"{text}。" if len(chosen.matched) <= 1 else ""
    if (len(chosen.matched) == 1 and fact.result.parent and fact.result.rows
            and not titles.named(node, rows[chosen.matched[0]])):
        # 未找到可回查的业务名称时，首句只报数，页内序号随筛选明细展开。
        lead = f"{answer}的{label}有 1 条。"
    text += f"。共核对 {count} 条，{len(chosen.excluded)} 条不符合"
    if chosen.unknown:
        text += f"，另有 {len(chosen.unknown)} 条无法判断"
    # 只追溯实际参与本次选择的行。其他输出缺证不影响已核准的布尔判断。
    focus = tuple(field for field, _ in chosen.terms)
    lines = {line.subjects[0][1]: line for line in show_rule(replace(report, focus=focus), source, titles=titles)
             if line.subjects}
    proof = [Record(label, (("筛选条件", answer), ("核对记录", f"{count} 条")), "按本次选中的主体逐笔核对。")]
    pending = {}
    if chosen.attributes:
        start = next(n for n in chain(fact.result) if n.parent is node.parent)
        pending = {k: (label, items) for k, label, items in _pending_records(report, start, start.post_filters[-1])}
    gaps, explained = [], []
    for status, keys in (("符合", chosen.matched), ("不符合", chosen.excluded), ("无法判断", chosen.unknown)):
        for key in keys:
            line = lines[key]
            proof.extend(line.evidence)
            if key in pending:
                missing, records = pending[key]
                proof.extend(records)
                gaps.append(f"{titles.name(node, rows[key])} 缺少{missing}，无法判断是否符合条件。")
            elif status == "无法判断":
                gaps.append(line.gap or f"{titles.name(node, rows[key])} 缺少判断依据。")
                explained.extend(origin for origin, _ in line.limits)
            proof.append(Record(titles.name(node, rows[key]), (("筛选结果", status),), answer,
                                subject(node, key)))
    if not node.rows:
        proof.extend(item for line in show_set(report, _source(report, source), titles=titles) for item in line.evidence)
    gap = "".join(gaps)
    return Statement(text + "。" + gap, tuple(proof), "按发布的判断结果逐条筛选，缺证的记录单列。", gap,
                     lead=lead, explained_limits=tuple(explained))


def _balance(item, name):
    """仅比较同一口径核实的差额和扣减后余量，不把多项合计的效果归给单项。"""
    if item.difference is None or item.difference <= 0:
        return ""
    if item.balance is None:
        return f"暂时无法判断能否补足{name}"
    if item.balance < 0:
        return f"已核实的数量比{name}多 {number(item.balance.copy_abs())} {item.unit}"
    if item.balance == 0:
        return f"已核实的数量正好覆盖全部{name}"
    if item.balance == item.difference:
        return f"计入已核实的数量后，{name}不变"
    if item.balance < item.difference:
        return f"已核实的数量只能解释部分{name}"
    return f"计入已核实的数量后，{name}增加"


def show_measure(report, fact, *, titles=None):
    """每个主体与实际计入的明细同步交付。按发布的扣减项区分差额和扣减后的余额。"""
    titles = titles or SubjectTitles(report)
    value: Measured = fact.result
    source = _source(report, fact)
    node = value.source.original
    binding = value.binding
    rule = binding.rule
    spec = value.definition.definition["measure"]
    label = spec["name"]
    display = BusinessSources(report.definitions, {ref.ref: grant for ref, grant in report.rights})
    for row, item in zip(node.rows, value.evidence.items, strict=True):
        title = titles.name(node, row)
        proof = list(dict.fromkeys((*_basis(report, source, node, row), *titles.evidence(node, row))))
        conclusion, inputs, formulas, missing, amounts, fields = [], [], [], [], [], []
        target = subject(node, row.key)

        def add(name, quantity, unit, section):
            if quantity is None:
                missing.append(name)
                fields.append((name, "未核实"))
            else:
                section.append(f"{name} {number(quantity)} {unit}")
                amounts.append((name, f"{quantity} {unit}"))
                fields.append((name, f"{number(quantity)} {unit}"))

        add(rule.baseline.definition["name"], item.baseline, item.baseline_unit, inputs)
        owner = rule.detail_link.target
        # 只沿已核的直接明细边延伸。混有排除项时保留逐条理由，不能把原件数误读为计入笔数。
        detail_hop = None
        receipts = [g.result.receipt for g in item.sources if g.around == rule.detail_link]
        if len(receipts) == 1 and item.decisions and all(
            d.included and d.row.origin == row.key for d in item.decisions
        ):
            detail_hop = RecordHop(receipts[0], _receipt(node), (target,), owner.detail.definition.get("name") or "记录")
        included = []
        for i, decision in enumerate(item.decisions, 1):
            props = dict(decision.row.properties)
            if decision.included:
                included.append(props[column_key(rule.amount)])
            status = "计入" if decision.included else "未计入"
            code = display.code(owner, decision.row.key)
            detail = code[1] if code else f"第 {i} 笔"
            reason = _conditions(decision.checks, binding.detail_select)
            cells = [(col.definition["name"], shown(report, col, props, detail=True))
                     for col in binding.detail_select if col not in (
                         owner.primary_key, rule.detail_subject_key, rule.detail_parent_key,
                     )]
            if decision.parent:
                parent = rule.parent_link.target
                if code := display.code(parent, decision.parent.key):
                    cells.append((parent.detail.definition["name"], code[1]))
                parent_columns = tuple(c for c in binding.parent_select
                                       if c not in (rule.parent_subject_key, parent.primary_key))
                if display.columns(parent, parent_columns) == parent_columns:
                    cells.extend((c.definition["name"], shown(report, c, dict(decision.parent.properties), detail=True))
                                 for c in parent_columns)
                    reason += "。" + _conditions(decision.parent_checks, parent_columns)
            proof.append(Record(f"{detail} · {status}", (("所属", identity(report, node, row, detail=True)), *cells),
                                reason, (owner.detail.ref, decision.row.key, target),
                                (owner.detail.ref, decision.row.key), detail_hop))
        add(label, item.total, item.unit, inputs)
        if item.total is not None:
            formulas.append(f"{label} = {subtotal(included, item.total, item.unit)}")
            if not item.decisions:
                proof.append(Record(label, (("明细数", "0"),), "已核实明细为空，按发布口径计零。", target))
        difference = spec["baseline"]["differenceName"]
        add(difference, item.difference, item.unit, conclusion)
        if item.difference is not None:
            formulas.append(f"{difference} = {number(item.baseline)} − {number(item.total)} = {number(item.difference)} {item.unit}")
        if rule.balance:
            if verdict := _balance(item, difference):
                conclusion.append(verdict)
            add(rule.balance.name, item.balance, item.unit, conclusion)
            for field in rule.balance.deductions:
                add(field.definition["name"], dict(item.deductions).get(field.ref.ref), item.unit, inputs)
            if item.balance is not None:
                values = " − ".join(number(v) for _, v in item.deductions)
                formulas.append(f"{rule.balance.name} = {number(item.difference)} − {values} = {number(item.balance)} {item.unit}")
        inclusion_note = ""
        if item.decisions and len(included) < len(item.decisions):
            inclusion_note = f"已计入 {len(included)} 笔，未计入 {len(item.decisions) - len(included)} 笔"
            inputs.append(inclusion_note)
        elif not item.decisions and item.total == 0:
            inputs.append("明细为空，按口径计零")
        if amounts:
            proof.append(Record(f"{title} · 核算", tuple(amounts), "按已发布的口径和同一笔原始明细核对。",
                                (value.definition.ref, target)))
        impact = _gap(item, missing, False, False) if missing else ""
        gap = f"{title}，{impact}" if impact else ""
        # 缺原值仍可定位到本笔。明细未查全、计入条件不明或涉及共同口径的缺项留在整体。
        own = item.gaps and all(reason.partition(":")[0] in {"invalid_baseline", "invalid_amount"}
                                for reason in item.gaps)
        text = "，".join((title, *(conclusion or inputs))) + "。" if conclusion or inputs else gap
        if conclusion and inputs:
            text += "，".join(inputs) + "。"
        # 正文先给结果和差额。核算过程、逐项计入原因和算式只在依据里展开。
        baseline, total, delta, *rest = fields
        if rule.balance:
            balance, *deducted = rest
            lead = sentence(title, (delta, *deducted, balance))
        else:
            lead = sentence(title, (total, delta))
        yield Statement(text, tuple(proof), "。".join(formulas) or "只列明已核实的数值。", gap, (target,),
                        title=title, fields=(delta, total, baseline, *rest), lead=lead, highlight=delta,
                        inclusion_note=inclusion_note, local_limit=impact if own and (conclusion or inputs) else None)
    if not value.evidence.items:
        yield from show_set(report, source, titles=titles)
