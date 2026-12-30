"""把续问可用的主体和口径投影成首包目录编号。模型侧没有成员键或原条件值。"""

import re
from dataclasses import dataclass


FOLLOWUP_INSTRUCTION = (
    "anchors 是本轮可指代的目录数据，仅在问题承接上轮时使用。独立新问从 t 起查。"
    "每项从 start 沿 via 到原主体 owner，conditions 只列原条件的字段和操作。"
    "指原对象或原批次用 members 的 b 号，按原条件重新筛选用 repeat 的 c 号，成员可能变化。"
    "两者只能填 read_set.source，items 留空。服务端已定位到 owner，via 只填从这里继续走的新关系。"
    "where 只填本轮新增或更正的条件。重选时更正同一字段会替换该字段全部旧条件，replace 中各字段须传新值。"
    "换对象要用本轮明确的新值从 t 起查或用 c 重新绑定，不能沿用原成员。"
    "即使没有可用入口，也可参考 fields、definition 和 focus 沿用原口径，按本轮所问重新查证。"
    "只用本轮取得的 h 计算或交付，不用新结果证明过去。"
)


@dataclass(frozen=True, slots=True, repr=False)
class ReadAnchor:
    """同一项可分别允许固定原成员和重选。两者均关闭时，仅保留查询口径。"""

    owner: str
    start: str
    via: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    conditions: tuple[tuple[str, str], ...] = ()
    definition: str | None = None
    focus: tuple[str, ...] = ()
    members: bool = True
    repeat: bool = False
    replace: tuple[str, ...] = ()

    def sources(self, index: int) -> dict[str, str]:
        """入口号取原清单的一基序号。关闭某一入口不能使后面的项移号。"""
        sources = {}
        if self.members:
            sources["members"] = f"b{index}"
        if self.repeat:
            sources["repeat"] = f"c{index}"
        return sources


def anchor_sources(anchors: tuple[ReadAnchor, ...]) -> tuple[str, ...]:
    """工具声明和响应校验共用本次签发的入口，不开放按格式猜号。"""
    if type(anchors) is not tuple:
        raise ValueError("invalid_anchor")
    sources = []
    for index, item in enumerate(anchors, 1):
        if (type(item) is not ReadAnchor or type(item.members) is not bool or type(item.repeat) is not bool
                or item.members and item.replace):
            raise ValueError("invalid_anchor")
        sources.extend(item.sources(index).values())
    return tuple(sources)


def anchor_manifest(
    anchors: tuple[ReadAnchor, ...], catalog: dict, *, operators: tuple[str, ...], roles: tuple[str, ...],
) -> list[dict]:
    """只接受首屏可见的有向路径、该路径上的属性及主体自己的发布定义和输出。"""
    entries = {e["id"]: e for e in catalog["entries"]}

    def entry(token: str, kinds: str) -> dict:
        if type(token) is not str or not re.fullmatch(f"[{kinds}][1-9][0-9]*", token) or token not in entries:
            raise ValueError("invalid_anchor")
        return entries[token]

    result = []
    for index, item in enumerate(anchors, 1):
        if any(type(v) is not tuple for v in (item.via, item.fields, item.conditions, item.focus, item.replace)):
            raise ValueError("invalid_anchor")
        owner = entry(item.start, "t")["id"]
        path = {owner}
        for link in item.via:
            edge = entry(link, "l")
            if "forward" in edge and edge.get("from") == owner:
                owner = edge.get("to")
            elif "reverse" in edge and edge.get("to") == owner:
                owner = edge.get("from")
            else:
                raise ValueError("invalid_anchor")
            path.add(entry(owner, "t")["id"])
        if entry(item.owner, "t")["id"] != owner:
            raise ValueError("invalid_anchor")
        if item.definition is not None and entry(item.definition, "mf").get("owner") != owner:
            raise ValueError("invalid_anchor")
        conditions = []
        for term in item.conditions:
            if (type(term) is not tuple or len(term) != 2 or type(term[1]) is not str or term[1] not in operators
                    or entry(term[0], "p").get("owner") not in path):
                raise ValueError("invalid_anchor")
            conditions.append(dict(field=term[0], op=term[1]))
        prior = {c["field"] for c in conditions}
        if any(type(k) is not str or k not in prior for k in item.replace):
            raise ValueError("invalid_anchor")
        if any(entry(k, "p").get("owner") not in path for k in item.fields):
            raise ValueError("invalid_anchor")
        for key in item.focus:
            if type(key) is str and key in roles:
                continue
            ref = entry(key, "po")
            if key.startswith("o"):
                if not item.definition or not item.definition.startswith("f") or ref.get("owner") != item.definition:
                    raise ValueError("invalid_anchor")
            elif ref.get("owner") not in path:
                raise ValueError("invalid_anchor")
        # 逐项列出可外发字段，避免将服务端后续新增的私有材料一同序列化。
        row = dict(owner=owner, start=item.start, **item.sources(index))
        for key in ("via", "fields", "definition", "focus", "replace"):
            if value := getattr(item, key):
                row[key] = value
        if conditions:
            row["conditions"] = conditions
        result.append(row)
    return result
