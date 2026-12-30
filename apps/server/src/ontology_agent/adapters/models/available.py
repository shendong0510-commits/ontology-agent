"""第十二版起只按本轮核准的小表声明操作、目标和方向，并将原始选择还原成内联提议。"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations, permutations
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from . import inline, selectable

if TYPE_CHECKING:
    from .protocol import CandidateLimits


RELATED_FACTS = "mention-proposals.v17"
CONCISE_GOALS = "mention-proposals.v18"
OPEN_DEFINITIONS = "mention-proposals.v19"
COMPLETE_GOALS = "mention-proposals.v20"
CONNECTED_CHOICES = "mention-proposals.v21"
PRIMARY_INTENT = "mention-proposals.v22"
EXECUTABLE_SELECTION = "mention-proposals.v23"
FACT_REQUESTS = "mention-proposals.v24"
FACT_ARGUMENTS = "mention-proposals.v25"
SELECTABLE_FACTS = "mention-proposals.v26"
FACT_FOLLOWUPS = "mention-proposals.v27"
UNIFIED_FACTS = "mention-proposals.v28"
FACT_ROLES = "mention-proposals.v29"
DECLARED_ROUTES = "mention-proposals.v30"
REQUESTED_RESULTS = "mention-proposals.v31"
MENU_INSTRUCTIONS = "mention-proposals.v32"
EXECUTABLE_COMPARISONS = "mention-proposals.v33"
OBJECT_SELECTIONS = "mention-proposals.v34"
ELIGIBLE_CHOICES = "mention-proposals.v35"
SEMANTIC_CHOICES = "mention-proposals.v36"
NARROW_EXPANSION = "mention-proposals.v37"
TYPED_ROUTES = "mention-proposals.v38"
NARROW_VERSIONS = (NARROW_EXPANSION, TYPED_ROUTES)
SEMANTIC_VERSIONS = (SEMANTIC_CHOICES, *NARROW_VERSIONS)
ELIGIBLE_VERSIONS = (ELIGIBLE_CHOICES, *SEMANTIC_VERSIONS)
OBJECT_VERSIONS = (OBJECT_SELECTIONS, *ELIGIBLE_VERSIONS)
COMPARISON_VERSIONS = (EXECUTABLE_COMPARISONS, *OBJECT_VERSIONS)
DECLARED_VERSIONS = (DECLARED_ROUTES, REQUESTED_RESULTS, MENU_INSTRUCTIONS, *COMPARISON_VERSIONS)
ROLE_VERSIONS = (FACT_ROLES, *DECLARED_VERSIONS)
UNIFIED_VERSIONS = (UNIFIED_FACTS, *ROLE_VERSIONS)
_COLLECTION_FOLLOWUPS = (FACT_FOLLOWUPS, *UNIFIED_VERSIONS)
SELECTABLE_VERSIONS = (SELECTABLE_FACTS, *_COLLECTION_FOLLOWUPS)
_ARGUMENT_VERSIONS = (FACT_ARGUMENTS, *SELECTABLE_VERSIONS)
FACT_VERSIONS = (FACT_REQUESTS, *_ARGUMENT_VERSIONS)
EXECUTABLE_VERSIONS = (EXECUTABLE_SELECTION, *FACT_VERSIONS)
PRIMARY_VERSIONS = (PRIMARY_INTENT, *EXECUTABLE_VERSIONS)
CHOICE_VERSIONS = (CONNECTED_CHOICES, *PRIMARY_VERSIONS)
COMPLETE_VERSIONS = (COMPLETE_GOALS, *CHOICE_VERSIONS)
OPEN_VERSIONS = (OPEN_DEFINITIONS, *COMPLETE_VERSIONS)
CONCISE_VERSIONS = (CONCISE_GOALS, *OPEN_VERSIONS)
RELATED_VERSIONS = (RELATED_FACTS, *CONCISE_VERSIONS)
_FOLLOWUPS = ("detail", "related")
_PAIR_ACTIONS = ("pair", "read_pair")
_PRIMARY_ACTIONS = ("read", "measure", "judge", "collect", *_PAIR_ACTIONS)
TARGET_KINDS = {
    "read": ("property",), "measure": ("measure", "result"), "judge": ("output",),
    "collect": ("objectType",), "compare": ("objectType",),
}
_ROUTE_LIMIT = 64
# 仅限制“事实与单路”整码的声明体积。超过时改用完整的逐路入口，候选和核验条件不变。
_VIA_LIMIT = 128
# 这些缺口的前提是每个字段、编号和整条路线均已在本轮声明内。
ROUTE_TARGET = "inline_route_target"
ROUTE_COMPARE = "inline_route_compare"
ROUTE_DUPLICATE = "inline_route_duplicate"
ROUTE_ISSUES = (ROUTE_TARGET, ROUTE_COMPARE, ROUTE_DUPLICATE)
_MISSING = tuple(gap for gap in inline.GAPS if gap != "none")


class RouteLimit(ValueError):
    """整张小表的路线超额，不能按枚举顺序只留下部分竞争路线。"""


def is_overview(names: list[dict], *, version: str | None, can_expand: bool) -> bool:
    """尚能打开定义且未见属性或关系才是概览。已列出的口径和判断仍能直接选择。"""
    return version in OPEN_VERSIONS and can_expand and not any(
        row["kind"] in ("property", "linkType") for row in names
    )


def _routes(names: list[dict]) -> dict[str, tuple[int, int]]:
    """按本次开放方向列出所有单跳和两跳。比较收窄时不能一并丢掉普通查询的路线。"""
    edges = {}
    for row in names:
        if row["kind"] != "linkType":
            continue
        n, start, end = row["n"], row["from"], row["to"]
        if start == end:
            continue
        # 端名为空时仍可查询，方向字段不存在才表示没有开放。
        if "forward" in row:
            edges[f"{n}F"] = start, end
        if "reverse" in row:
            edges[f"{n}R"] = end, start

    routes = edges.copy()
    for left, (start, via) in edges.items():
        for right, (source, end) in edges.items():
            if source == via and end != start:
                routes[f"{left}/{right}"] = start, end
                if len(routes) > _ROUTE_LIMIT:
                    raise RouteLimit("limit")

    return routes


def _pairs(routes: dict[str, tuple[int, int]]) -> dict[str, tuple[str, str]]:
    """同源同端的两条路线只有一个无序对，按临时表的原顺序编码。"""
    return {
        f"{routes[left][1]}:{left}|{right}": (left, right) for left, right in combinations(routes, 2)
        if routes[left] == routes[right]
    }


def candidate_pairs(names: list[dict]) -> dict[str, tuple[str, str]]:
    """给本地目录逐对核准，比较枚举的额度只在核准后应用。"""
    return _pairs(_routes(names))


def _approved_quantities(codes: tuple[str, ...] | None, ids: tuple[int, ...]) -> tuple[tuple[int, int], ...]:
    """只接受按表号排序的有向整码。空元组表示已核准且没有量对，不能用缺省值放开所有组合。"""
    if type(codes) is not tuple or any(type(code) is not str for code in codes):
        raise ValueError("invalid_quantity_pairs")
    if not codes:
        return ()
    allowed = set(codes)
    pairs = tuple((a, b) for a, b in permutations(ids, 2) if f"{a}:{b}" in allowed)
    if tuple(f"{a}:{b}" for a, b in pairs) != codes:
        raise ValueError("invalid_quantity_pairs")
    return pairs


def derive(
    names: list[dict], *, version: str | None = None, can_expand: bool = False,
    comparison_pairs: tuple[str, ...] | None = None, match_outputs: tuple[int, ...] | None = None,
    quantity_pairs: tuple[str, ...] | None = None,
) -> Menu:
    """输入须已通过本轮出站表校验。仅保存临时号、可用操作和拓扑，不保留任何原词或名称。"""
    routes = _routes(names)
    owners = {}
    for row in names:
        if row["kind"] != "linkType":
            # 结果经口径、输出经函数回到所属类型。归属行未必在当前行之前。
            owner = row.get("owner", row["n"])
            owners[row["n"]] = names[owner - 1].get("owner", owner)

    candidates = _pairs(routes)
    if version in COMPARISON_VERSIONS:
        # 空元组表示本表没有可执行比较。未核准、重复或不在当前拓扑的代码不能扩大选择范围。
        if type(comparison_pairs) is not tuple or any(type(code) is not str for code in comparison_pairs):
            raise ValueError("invalid_comparison_pairs")
        allowed = set(comparison_pairs)
        candidates = {code: pair for code, pair in candidates.items() if code in allowed}
        if len(candidates) != len(comparison_pairs):
            raise ValueError("invalid_comparison_pairs")
    elif comparison_pairs is not None:
        raise ValueError("invalid_comparison_pairs")
    # 枚举上限、共同起点、终点和逐路选项都取自同一组候选。过宽时保留全部能参选的路线。
    included = {route for pair in candidates.values() for route in pair}
    comparable = tuple(key for key in routes if key in included)
    pairs = Counter(routes[left][0] for left, _ in candidates.values())
    comparisons = tuple(candidates) if version in CHOICE_VERSIONS and len(candidates) <= _ROUTE_LIMIT else ()
    targets = {
        op: tuple(row["n"] for row in names if row["kind"] in kinds)
        for op, kinds in TARGET_KINDS.items() if op not in ("collect", "compare")
    }
    # 结果与口径共用核量操作，模型选项仍须区分两者。这里只保留本表的单项用途。
    roles = None
    if version in ROLE_VERSIONS:
        roles = MappingProxyType({
            n: "result" if names[n - 1]["kind"] == "result" else op
            for op, ids in targets.items() for n in ids
        })
    targets["collect"] = tuple(sorted({n for pair in routes.values() for n in pair}))
    targets["compare"] = tuple(sorted({routes[key][1] for key in comparable}))
    approved = None
    if version in ELIGIBLE_VERSIONS:
        # 量对只从服务端核准的组合中选，独立读取仍可使用全部原值、口径和结果。
        approved = _approved_quantities(quantity_pairs, tuple(sorted(targets["read"] + targets["measure"])))
        targets["pair"] = tuple(sorted({n for pair in approved for n in pair}))
    elif quantity_pairs is not None:
        raise ValueError("invalid_quantity_pairs")
    elif version in RELATED_VERSIONS:
        # 旧版对照可选择任意两项原值、口径或结果，按当时的声明回放。
        quantities = tuple(sorted(targets["read"] + targets["measure"]))
        targets["pair"] = quantities if len(quantities) > 1 else ()
        if version not in PRIMARY_VERSIONS:
            # 旧回包用独立动作指向主项。第二十二版起从所选主项取号，不再开放孤立的跟进动作。
            sources = tuple(sorted(quantities + targets["judge"] + targets["collect"]))
            targets.update(dict.fromkeys(_FOLLOWUPS, sources))
    unknown = _MISSING
    if is_overview(names, version=version, can_expand=can_expand):
        unknown = tuple(gap for gap in unknown if gap != "missing")
    functions = None
    if version in OBJECT_VERSIONS:
        # 筛选资格取自本轮正式声明，不能把所有判断都当成逐行筛选。按当前表序核对也排除了重复和表外号。
        if (
            type(match_outputs) is not tuple or any(type(n) is not int for n in match_outputs)
            or tuple(n for n in targets["judge"] if n in match_outputs) != match_outputs
        ):
            raise ValueError("invalid_match_outputs")
        functions = MappingProxyType({n: names[n - 1]["owner"] for n in match_outputs})
    elif match_outputs is not None:
        raise ValueError("invalid_match_outputs")
    return Menu(
        MappingProxyType(targets), MappingProxyType(owners), MappingProxyType(routes),
        comparable, any(count > 1 for count in pairs.values()), version, unknown, comparisons, roles,
        functions, approved,
    )


def _steps(key: str) -> list[dict]:
    """只解码已逐项核准的路线，不接受自填起点或自由拼接的步骤。"""
    return [
        dict(relation=int(step[:-1]), direction="forward" if step[-1] == "F" else "reverse")
        for step in key.split("/")
    ]


def _explicit_quantities(goals: list) -> set[int]:
    """主量可列在二元动作之后。这里只收集显式编号，每个动作仍须按本表核准。"""
    selected = set()
    for goal in goals:
        if type(goal) is dict and type(action := goal.get("action")) is dict:
            selected.update(action[op] for op in ("read", "measure") if type(action.get(op)) is int)
    return selected


def _followup(part: object) -> dict | None:
    """只还原跟进原词和缺口。主项的条件、猜测及路径留在主项，不能借跟进扩大读取范围。"""
    if type(part) is not dict or part.keys() != {"kind", "text", "occurrence"} or part["kind"] not in _FOLLOWUPS:
        return None
    focus = dict(text=part["text"], occurrence=part["occurrence"], alternatives=[])
    if not inline._quote_fields(focus, focus=True):
        return None
    return dict(focus=focus, operation="unknown", target=None, support=[], claims=[], paths=[], gap="missing")


def followup_refs(version: str, dependencies: tuple[tuple[int, str, int], ...]) -> dict[int, tuple[str, int]]:
    """还原和纠错共用跟进的判重依据。旧版仍按原词判重，双量本身已有不同目标号。"""
    if version not in PRIMARY_VERSIONS:
        return {}
    return {i: (kind, source) for i, kind, source in dependencies if kind in _FOLLOWUPS}


@dataclass(frozen=True, slots=True)
class Menu:
    """同一轮的结构声明与回包核验共用这份只读投影。"""

    _targets: Mapping[str, tuple[int, ...]]
    _owners: Mapping[int, int]
    _routes: Mapping[str, tuple[int, int]]
    _comparable: tuple[str, ...]
    _joint: bool
    _version: str | None = None
    _unknown: tuple[str, ...] = _MISSING
    _comparisons: tuple[str, ...] = ()
    _roles: Mapping[int, str] | None = None
    _functions: Mapping[int, int] | None = None
    _quantity_pairs: tuple[tuple[int, int], ...] | None = None

    @property
    def operations(self) -> tuple[str, ...]:
        """第二十三至三十三版只提供附属集合。第三十四版起另可沿本轮路线直接查对象。"""
        return tuple(
            op for op in (*inline.OPERATIONS, "pair", *_FOLLOWUPS)
            if (op == "unknown" or self._targets.get(op))
            and (op != "collect" or self._version not in EXECUTABLE_VERSIONS or self._version in OBJECT_VERSIONS)
        )

    def combinations(self, limit: int) -> tuple[str, ...]:
        """只有允许多个目标且有至少两组同源比较时，才能选任一或全部。"""
        return inline.COMBINATIONS if limit >= 2 and self._joint else ("separate",)

    @property
    def collection_exclusions(self) -> tuple[int, ...]:
        """独立名单只能按普通条件定位。布尔输出需要求值，不能当成已存的属性筛选。"""
        return self._targets["judge"] if self._version in SEMANTIC_VERSIONS and self._routes else ()

    @property
    def _comparison_key(self) -> str:
        """当全部路线都能参与比较时，左右两路直接引用原枚举。"""
        return "_Route" if len(self._comparable) == len(self._routes) else "_CompareRoute"

    @property
    def _collection_key(self) -> str:
        """原件中的具名集合按签发版本取号，不能同时接受两版字段。"""
        return "collect" if self._version in ROLE_VERSIONS else "target"

    def _fields(self, op: str, limit: int, pair_codes: list[str] | None = None) -> dict:
        """不同动作以不同的首键指明所选目标。没有路线时省去整个路径字段。"""
        if pair_codes is not None:
            fields = {op: dict(type="string", enum=pair_codes)}
        elif op == "unknown":
            fields = {op: dict(type="string", enum=list(self._unknown))}
        else:
            fields = {op: dict(type="integer", enum=list(self._targets[op]))}
        if op in _FOLLOWUPS:
            # 跟进只指明从哪个结果继续，尚未取得自己可执行的目标或路线。
            return fields
        if op == "pair" and pair_codes is None:
            fields["source"] = dict(type="integer", enum=list(self._targets[op]))
        if op == "compare":
            if self._comparisons:
                fields[op] = dict(type="string", enum=list(self._comparisons))
            else:
                ref = f"#/$defs/{self._comparison_key}"
                fields.update(left={"$ref": ref}, right={"$ref": ref})
        elif self._routes:
            # 第十九版起首条即主路线。原数组受提议额度约束，同一条路线可重复出现。
            grouped = self._version in OPEN_VERSIONS
            if op == "collect" and not grouped:
                fields["path"] = {"$ref": "#/$defs/_Route"}
            size = limit if grouped else min(limit, len(self._routes)) - int(op == "collect")
            fields["paths"] = dict(type="array", items={"$ref": "#/$defs/_Route"}, maxItems=size)
            if op == "collect" and grouped:
                fields["paths"]["minItems"] = 1
        if op != "unknown" and self._version not in FACT_VERSIONS:
            fields["gap"] = dict(type="string", enum=list(inline.GAPS))
        if self._version in PRIMARY_VERSIONS and op in _PRIMARY_ACTIONS:
            # 统一入口给所有事实声明相同的跟进数组。第三十版起先按原声明核验，双量多占的一项在整批展开后核算。
            reserved = 2 if op in _PAIR_ACTIONS and self._version not in DECLARED_VERSIONS else 1
            slots = max(0, limit - reserved)
            fields["followups"] = dict(type="array", items={"$ref": "#/$defs/_Followup"}, maxItems=slots)
            if self._version in EXECUTABLE_VERSIONS and self._routes and (
                op in ("judge", "measure") or op == "pair" and self._targets["measure"]
            ):
                fields["include"] = dict(type="array", items={"$ref": "#/$defs/_Include"}, maxItems=slots)
        return fields

    def _actions(self, limit: int) -> dict[str, dict]:
        """声明和收包共用本轮选项。两个原值的对照仍是 pair，但不能附带集合。"""
        actions = {}
        for op in self.operations:
            if op == "collect" and self._version in OBJECT_VERSIONS:
                # 直接集合只走一条完整路线。附属集合仍按原声明选两端之一和必要的辅助路线。
                ends = sorted({end for _, end in self._routes.values()})
                actions[op] = dict(
                    collect=dict(type="string", enum=[f"collect/{n}" for n in ends]),
                    paths=dict(type="array", items={"$ref": "#/$defs/_Route"}, minItems=1, maxItems=1),
                )
            elif op != "pair" or self._version not in _ARGUMENT_VERSIONS:
                actions[op] = self._fields(op, limit)
            elif limit >= 2:
                # 交换主次会改变跟进归属，不能为已批准的有序对擅自补上反向。
                codes = {key: [] for key in _PAIR_ACTIONS}
                reads = self._targets["read"]
                pairs = self._quantity_pairs
                prefix = "pair/" if self._version in SEMANTIC_VERSIONS else ""
                if pairs is None:
                    pairs = permutations(self._targets["pair"], 2)
                for source, other in pairs:
                    key = "read_pair" if source in reads and other in reads else "pair"
                    codes[key].append(f"{prefix}{source}:{other}")
                actions.update((key, self._fields(key, limit, group)) for key, group in codes.items() if group)
        return actions

    def _routed(self, actions: dict) -> selectable.RouteOptions | None:
        """只用本轮操作和有向路线签发整码。收包时也只查这些码，不从任意字符串推断目标。"""
        if self._version != TYPED_ROUTES or not self._routes:
            return None
        # 独立名单沿路径读取终点。附属集合还可从所求对象出发，走向限定它的另一端。
        direct = {f"collect/{end}@{path}": (end, path) for path, (_, end) in self._routes.items()}
        included = direct | {f"collect/{start}@{path}": (start, path) for path, (start, _) in self._routes.items()}
        via = {}
        for fact, (op, target) in selectable.fact_codes(actions, self._roles).items():
            paired = None
            if op in _PAIR_ACTIONS:
                paired, target = map(int, target.removeprefix("pair/").split(":"))
            for path in self._routes:
                if not self._route_issue(op, target, [path], paired):
                    via[f"{fact}@{path}"] = fact, path
                    if len(via) > _VIA_LIMIT:
                        return selectable.RouteOptions(direct, included, None)
        return selectable.RouteOptions(direct, included, via)

    def definitions(self, limit: int) -> dict:
        """比较直接选整对或逐路选择，声明只出现本表临时号与方向。"""
        def obj(fields):
            return dict(type="object", additionalProperties=False, properties=fields, required=list(fields))

        definitions = {}
        if self._routes:
            definitions["_Route"] = dict(type="string", enum=list(self._routes))
        if self._comparable and not self._comparisons and self._comparison_key != "_Route":
            definitions[self._comparison_key] = dict(type="string", enum=list(self._comparable))
        actions = self._actions(limit)
        routed = self._routed(actions)
        if any("followups" in fields for fields in actions.values()):
            quote = dict(
                text=dict(type="string", minLength=1),
                occurrence=dict(anyOf=[dict(type="integer", minimum=1), dict(type="null")]),
            )
            definitions["_Followup"] = obj(dict(kind=dict(type="string", enum=list(_FOLLOWUPS)), **quote))
            if any("include" in fields for fields in actions.values()):
                # 第二十五版起附属集合共用主项限定。旧版仍要求逐个集合明确给出限定。
                collection = self._fields("collect", limit)
                member = {self._collection_key: collection["collect"], "paths": collection["paths"], **quote}
                if routed:
                    member["collect"] = dict(type="string", enum=list(routed.included))
                    member["paths"] = dict(type="array", items={"$ref": "#/$defs/_Route"}, maxItems=limit - 1)
                if self._version not in _ARGUMENT_VERSIONS:
                    member["support"] = dict(type="array", items={"$ref": "#/$defs/_Fragment"}, maxItems=limit)
                definitions["_Include"] = obj(member)
        if self._version in SELECTABLE_VERSIONS:
            return selectable.definitions(
                actions, definitions, self._routes, limit,
                collection_followups=self._version in _COLLECTION_FOLLOWUPS, unified=self._version in UNIFIED_VERSIONS,
                roles=self._roles, functions=self._functions, routed=routed,
            )
        definitions["_Action"] = dict(anyOf=[obj(fields) for fields in actions.values()])
        return definitions

    def _declared_paths(self, op: str, action: dict, fields: dict, *, binding: bool = False) -> list[str] | None:
        """只认本操作声明的整条路线。即使稍后有等价的重复项，原数组也须先满足上限。"""
        if op == "compare":
            codes = [action["left"], action["right"]]
            allowed = self._comparable
        else:
            codes = action.get("paths", [])
            allowed = self._routes
            bounds = fields.get("paths", {})
            if type(codes) is not list or not bounds.get("minItems", 0) <= len(codes) <= bounds.get("maxItems", 0):
                return None
            if "path" in action:
                codes = [action["path"], *codes]
        if not all(type(code) is str and code in allowed for code in codes):
            return None
        # 先核准原始方向，再在副本中按序去重。旧版的独立主路线和比较的左右路线不能合并。
        if op != "compare" and (binding or self._version in OPEN_VERSIONS):
            primary = int("path" in action)
            return [*codes[:primary], *dict.fromkeys(codes[primary:])]
        return codes

    def _quantity_operation(self, target: int) -> str:
        """仅解码已核准的量。属性取原值，发布口径及其结果走核量。"""
        return "read" if target in self._targets["read"] else "measure"

    def _route_issue(
        self, op: str, target: int | None, codes: list[str], paired: int | None,
    ) -> str | None:
        """只核对显式选择的路线。未选路线时，读取端仍须按完整声明核准关系和方向。"""
        if len(set(codes)) != len(codes):
            return ROUTE_DUPLICATE
        if not codes or target is None:
            return None
        if paired is not None:
            # 合写的量可归属中间类型。每条已声明的有向路线都须经过至少一方，不能只核首尾。
            owners = {self._owners[target], self._owners[paired]}
            for code in codes:
                if all(owners.isdisjoint(self._routes[step]) for step in code.split("/")):
                    return ROUTE_TARGET
            return None
        endpoints = [self._routes[code] for code in codes]
        if op == "compare":
            return None if endpoints[0] == endpoints[1] and endpoints[0][1] == target else ROUTE_COMPARE
        owner = self._owners[target]
        if self._version in DECLARED_VERSIONS and op == "judge":
            # 判断可挂在两跳中间。这里只核归属，实际取证还要逐跳对照规则输入的正式角色。
            related = [any(owner in self._routes[step] for step in code.split("/")) for code in codes]
        else:
            related = [owner in pair for pair in endpoints]
        if not any(related) or op == "collect" and not related[0]:
            return ROUTE_TARGET
        # 主路线可走向目标，也可从目标走向限定。若另一条不经过目标，须限定同一批起点。
        if not all(related) and len({start for start, _ in endpoints}) != 1:
            return ROUTE_TARGET
        return None

    def _operation_failure(self, reason: str) -> str:
        """旧版本的回执仍按原有操作分类复核。"""
        return reason if self._version in CHOICE_VERSIONS else inline.OPERATION

    def _included(
        self, part: object, limit: int, routes: str, candidates: CandidateLimits | None, scope: list,
        routed: selectable.RouteOptions | None,
    ) -> dict | str:
        """附属集合沿用原来的方向核验和原词预算。它与主项是否同属一批对象由取证前的绑定核准。"""
        expected = {self._collection_key, "paths", "text", "occurrence"}
        if self._version not in _ARGUMENT_VERSIONS:
            expected.add("support")
        if type(part) is not dict or part.keys() != expected:
            return inline.STRUCTURE
        target = part[self._collection_key]
        if routed:
            if type(target) is not str or target not in routed.included:
                return inline.OPERATION_TARGET
            if type(part["paths"]) is not list or len(part["paths"]) >= limit:
                return inline.PATH
            target, first = routed.included[target]
            part = dict(part, paths=[first, *part["paths"]])
        if type(target) is not int or target not in self._targets["collect"]:
            return inline.OPERATION_TARGET
        codes = self._declared_paths("collect", part, self._fields("collect", limit))
        if codes is None:
            return inline.PATH
        if routes != "declared" and (issue := self._route_issue("collect", target, codes, None)):
            return issue if routes == "binding" else inline.PATH
        focus = dict(text=part["text"], occurrence=part["occurrence"], alternatives=[])
        part_goal = dict(focus=focus, support=part.get("support", scope), claims=[])
        words = inline.unique_references(part_goal, (target,), limit, candidates)
        if isinstance(words, str):
            return words
        return dict(**words, operation="collect", target=target, paths=[_steps(code) for code in codes], gap="none")

    def normalize(
        self, batch: dict, limit: int, *, routes: Literal["strict", "declared", "binding"] = "strict",
        candidates: CandidateLimits | None = None,
    ) -> dict | str:
        """先核对声明，绑定时再核对路线。第十八版起按合写动作实际选中的两个量还原依赖位置。"""
        if (
            type(limit) is not int or limit < 1 or type(batch) is not dict
            or batch.keys() != {"goals", "combine"} or batch["combine"] not in inline.COMBINATIONS
            or type(batch["goals"]) is not list or len(batch["goals"]) > limit
        ):
            return inline.STRUCTURE
        actions = self._actions(limit)
        routed = self._routed(actions)
        collection_followups = self._version in _COLLECTION_FOLLOWUPS
        if self._version in SELECTABLE_VERSIONS:
            # 只把本轮选中的事实展开到副本。先还原同组多项，再检查组合方式与整批预算。
            batch = selectable.expand(
                batch, actions, self._routes, limit, collection_followups=collection_followups, roles=self._roles,
                defer_total=self._version in DECLARED_VERSIONS, functions=self._functions, routed=routed,
            )
            if isinstance(batch, str):
                return batch
        combine = batch["combine"]
        joint = combine != "separate"
        if joint and (len(batch["goals"]) < 2 or combine not in self.combinations(limit)):
            return self._operation_failure(inline.OPERATION_COMBINE)
        concise = self._version in CONCISE_VERSIONS
        # 旧版允许分写两项。整对编码自带主量，不能借另一独立目标的同号主量替代本项范围。
        selected = _explicit_quantities(batch["goals"]) if concise and self._version not in _ARGUMENT_VERSIONS else set()
        goals, dependencies, pairs, starts = [], [], set(), set()
        for goal in batch["goals"]:
            if type(goal) is not dict or goal.keys() != {"focus", "support", "claims", "action"}:
                return inline.STRUCTURE
            action = goal["action"]
            if type(action) is not dict:
                return inline.STRUCTURE
            chosen = action.keys() & (self._targets.keys() | actions.keys())
            if len(chosen) != 1:
                return self._operation_failure(inline.OPERATION_ACTION)
            op, = chosen
            if op not in actions:
                return self._operation_failure(inline.OPERATION_ACTION)
            if joint and op != "compare":
                return self._operation_failure(inline.OPERATION_COMBINE)
            fields = actions[op]
            expected = fields.keys()
            if action.keys() != expected:
                missing = expected - action.keys()
                return inline.PATH if missing & {"left", "right", "paths", "path"} else inline.STRUCTURE
            if self._version in FACT_VERSIONS:
                # 只在核过原件字段后补标准提议所需的默认值。未解项的缺口仍由 unknown 明示。
                focus = goal["focus"]
                if type(focus) is not dict or "alternatives" in focus:
                    return inline.STRUCTURE
                goal = dict(goal, focus=dict(focus, alternatives=[]))
                if op != "unknown":
                    action = dict(action, gap="none")
            if self._version in _ARGUMENT_VERSIONS and op in _PAIR_ACTIONS:
                # 只拆解本次声明的整对临时号，后续沿用量对的方向、依赖与跟进核验。
                code = action.pop(op)
                if type(code) is not str or code not in fields[op]["enum"]:
                    return inline.OPERATION_TARGET
                action["source"], action["pair"] = map(int, code.removeprefix("pair/").split(":"))
                op = "pair"
            if op == "compare" and self._comparisons:
                # 整码须来自本轮枚举。只在副本中拆回两路，复用整批共起点与重复路线核验。
                choice = action[op]
                if type(choice) is not str or choice not in self._comparisons:
                    return inline.PATH
                end, pair = choice.split(":")
                left, right = pair.split("|")
                action = dict(compare=int(end), left=left, right=right, gap=action["gap"])
            intent, source, paired = op, None, None
            if op == "pair" or op in _FOLLOWUPS:
                # 只验证本表的可选号。主项是否已选且唯一由绑定层按整批核对，不能从前一项推断。
                source = action["source"] if op == "pair" else action[op]
                if type(source) is not int or source not in self._targets[op]:
                    return self._operation_failure(inline.OPERATION_SOURCE)
            if op in _FOLLOWUPS:
                op, target, gap = "unknown", None, "missing"
            elif op == "unknown":
                target, gap = None, action[op]
                if gap not in self._unknown:
                    return self._operation_failure(inline.OPERATION_GAP)
            else:
                target, gap = action[op], action["gap"]
                if type(target) is not int or target not in self._targets[op]:
                    return self._operation_failure(inline.OPERATION_TARGET)
                if gap not in inline.GAPS:
                    return self._operation_failure(inline.OPERATION_GAP)
                if op == "pair":
                    if concise and target == source:
                        return self._operation_failure(inline.OPERATION_SELF)
                    if concise and source not in selected:
                        paired = source
                    op = self._quantity_operation(target)
            codes = self._declared_paths(op, action, fields, binding=routes == "binding")
            if codes is None:
                return inline.PATH
            if routes != "declared":
                issue = self._route_issue(op, target, codes, paired)
                if op == "collect" and self._version in OBJECT_VERSIONS and self._routes[codes[0]][1] != target:
                    issue = ROUTE_TARGET
                if op == "compare" and not issue:
                    pair = frozenset(codes)
                    starts.add(self._routes[codes[0]][0])
                    if pair in pairs:
                        issue = ROUTE_DUPLICATE
                    elif (joint or self._version in SELECTABLE_VERSIONS) and len(starts) > 1:
                        # 第二十六版起按共同起点提交。逐路选择也不能靠 separate 混入另一组主体。
                        issue = ROUTE_COMPARE
                    pairs.add(pair)
                if issue:
                    return issue if routes == "binding" else inline.PATH
            if self._version in CHOICE_VERSIONS:
                # 合写量对共用一个焦点。分写时另一个目标的编号仍可能是本焦点真正的竞争项。
                chosen_refs = (target, paired, source if intent in _FOLLOWUPS else None)
                goal = inline.unique_references(goal, chosen_refs, limit, candidates)
                if isinstance(goal, str):
                    return goal
                # 附属集合在 _included 中复用主项限定，这里只核对直接选择的集合。
                if op == "collect" and any(
                    n in self.collection_exclusions for part in goal["support"] for n in part["candidates"]
                ):
                    return inline.OPERATION_TARGET
            item = dict(
                focus=goal["focus"], support=goal["support"], claims=goal["claims"],
                operation=op, target=target, paths=[_steps(code) for code in codes], gap=gap,
            )
            if paired is not None:
                goals.append(dict(item, operation=self._quantity_operation(paired), target=paired))
            if source is not None:
                dependencies.append((len(goals), intent, source))
            goals.append(item)
            if "include" in fields:
                included = action["include"]
                if type(included) is not list or len(included) > fields["include"]["maxItems"]:
                    return inline.STRUCTURE
                # 表中有口径不代表所选两量用了口径。两个普通原值的对照不能单独查集合。
                if included and intent == "pair" and op == "read" and source in self._targets["read"]:
                    return inline.OPERATION_ACTION
                for part in included:
                    collection = self._included(part, limit, routes, candidates, goal["support"], routed)
                    if isinstance(collection, str):
                        return collection
                    goals.append(collection)
            if "followups" in fields:
                followups = action["followups"]
                if type(followups) is not list or len(followups) > fields["followups"]["maxItems"]:
                    return inline.STRUCTURE
                # pair 的本项是另一量，跟进始终沿 source 主量，不能按数组里相邻的位置推断。
                primary = source if intent == "pair" else target
                for part in followups:
                    # 第二十七版按原次序逐项还原。集合占一项目标，不能让随后追问的下标指向集合。
                    if collection_followups and type(part) is dict and self._collection_key in part:
                        if "include" not in fields:
                            # 统一声明内可改选的错配也要核完原件。进入绑定时仍按选中项阻止无资格的集合。
                            if self._version not in UNIFIED_VERSIONS or not selectable.offers_collection(actions):
                                return inline.STRUCTURE
                            if routes != "declared":
                                return inline.OPERATION_ACTION
                        later = self._included(part, limit, routes, candidates, goal["support"], routed)
                        if isinstance(later, str):
                            return later
                    else:
                        later = _followup(part)
                        if later is None:
                            return inline.STRUCTURE
                        dependencies.append((len(goals), part["kind"], primary))
                    goals.append(later)
        if len(goals) > limit:
            if self._version not in DECLARED_VERSIONS:
                return inline.STRUCTURE
            # 收包和纠错须看完整提议。绑定前整批停止，不能从超额提议里选前几项取数。
            if routes != "declared":
                return inline.LIMIT
        result = dict(goals=goals, combine=combine)
        if dependencies:
            result["dependencies"] = tuple(dependencies)
        if "match" in batch:
            result["match"] = batch["match"]
        return result
