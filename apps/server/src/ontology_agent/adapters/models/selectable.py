"""把本轮可执行的动作声明为事实选项。只在核验副本中展开目标和共同范围。"""

from collections.abc import Mapping
from dataclasses import dataclass

from . import inline


@dataclass(frozen=True, slots=True)
class RouteOptions:
    """第三十八版的本表整码。via 为 None 时改用逐路声明，空表表示没有相容的单路。"""

    direct: Mapping[str, tuple[int, str]]
    included: Mapping[str, tuple[int, str]]
    via: Mapping[str, tuple[str, str]] | None


def fact_codes(actions: dict, roles: Mapping[int, str] | None) -> dict:
    """声明与还原共用完整选项，不剥掉前缀猜编号。量对已有整码，旧版单项仍用裸号。"""
    return {
        (f"{roles[code]}/{code}" if roles is not None and type(code) is int else str(code)): (op, code)
        for op, fields in actions.items() if "followups" in fields
        for code in fields[op]["enum"]
    }


def _by_origin(fields: dict, routes: Mapping) -> dict:
    """仅从已声明的同起同终路线对还原起点。过宽时交回逐路选择，不截断组合。"""
    groups = {}
    if "left" in fields:
        return groups
    for code in fields["compare"]["enum"]:
        left = code.split(":")[1].split("|")[0]
        start, _ = routes[left]
        groups.setdefault(f"from_{start}", []).append(code)
    return groups


def declared_pairs(defs: dict, candidates: Mapping[str, tuple[str, str]]) -> tuple[str, ...]:
    """从实际声明恢复整对或逐路菜单，调用方再按本轮拓扑重建并核对完整声明。"""
    for branch in defs["_Goal"]["anyOf"]:
        if "compare" not in branch["properties"]:
            continue
        compare = branch["properties"]["compare"]
        if "anyOf" in compare:
            return tuple(
                code for group in compare["anyOf"] for targets in group["properties"].values()
                for code in targets["items"]["properties"]["routes"]["enum"]
            )
        # 逐路声明只透露哪些方向能参选，不能据此推定任意两路在真实目录中可对齐。
        routes = defs["_CompareRoute" if "_CompareRoute" in defs else "_Route"]["enum"]
        return tuple(code for code, (left, right) in candidates.items() if left in routes and right in routes)
    return ()


def declared_outputs(defs: dict) -> tuple[int, ...]:
    """离线解析只认实际出站的筛选枚举。普通判断仍可选时，也可能没有筛选分支。"""
    for branch in defs["_Goal"]["anyOf"]:
        if "match" in branch["properties"]:
            return tuple(branch["properties"]["match"]["items"]["properties"]["output"]["enum"])
    return ()


def declared_quantities(defs: dict) -> tuple[str, ...]:
    """口径对照与双原值在声明中分组列出。按数值恢复签发顺序，再由调用方核对整份声明。"""
    codes = (code.removeprefix("pair/") for code in defs.get("_Fact", {}).get("enum", ()) if ":" in code)
    return tuple(sorted(codes, key=lambda code: tuple(map(int, code.split(":")))))


def _obj(**fields) -> dict:
    return dict(type="object", additionalProperties=False, properties=fields, required=list(fields))


def _ref(name: str) -> dict:
    return {"$ref": f"#/$defs/{name}"}


def _options(codes: list[str]) -> dict:
    return dict(type="string", enum=codes)


def offers_collection(actions: dict) -> bool:
    """同一轮至少一个主项能再列集合，声明和收包才允许这种跟进。"""
    return any(fields.get("include", {}).get("maxItems") for fields in actions.values())


def _followup_goals(
    actions: dict, facts: dict, defs: dict, scope: dict, paths: dict | None, unified_limit: int | None,
    routed: RouteOptions | None,
) -> list[dict]:
    """新版按整表选事实，实际占用和集合资格按选中项核对。旧版保留按首键分组的原声明。"""
    if unified_limit is not None:
        groups = {(unified_limit - 1, offers_collection(actions)): list(facts)}
    else:
        groups = {}
        for code, (op, _) in facts.items():
            fields = actions[op]
            slots = fields["followups"]["maxItems"]
            eligible = bool(fields.get("include", {}).get("maxItems"))
            groups.setdefault((slots, eligible), []).append(code)
    if not any(eligible for _, eligible in groups):
        defs.pop("_Include", None)

    goals = []
    for index, ((slots, eligible), codes) in enumerate(groups.items()):
        # 每个临时号只声明一次。显式选路和按定义核实路线共用一份枚举。
        key = "_Fact" if unified_limit is not None else f"_Fact{index}"
        defs[key] = _options(codes)
        fact = _ref(key)
        if paths and routed and routed.via is not None:
            if routed.via:
                # 多路中的限定可和主路共用起点，本身不经过目标。保留原顺序，整组交绑定核实。
                defs["_Via"] = _options(list(routed.via))
                choices = [fact, _obj(via=_ref("_Via"))]
                if paths["maxItems"] >= 2:
                    choices.append(_obj(paths=dict(paths, minItems=2), via=fact))
                fact = dict(anyOf=choices)
        elif paths:
            fact = dict(anyOf=[fact, _obj(via=fact, paths=paths)])
        item = _ref("_Followup")
        if eligible:
            item = dict(anyOf=[item, _ref("_Include")])
        followups = dict(type="array", items=item, maxItems=slots)
        goal = dict(fact=fact, focus=_ref("_Focus"), **scope, followups=followups)
        # 旧版最多四组。新版始终只有一个以 fact 开头的分支。
        first = ("fact", "focus", "support", "claims")[index]
        goals.append(_obj(**({first: goal[first]} | goal)))
    return goals


def definitions(
    actions: dict, defs: dict, routes: Mapping, limit: int, *, collection_followups: bool = False, unified: bool = False,
    roles: Mapping[int, str] | None = None, functions: Mapping[int, int] | None = None,
    routed: RouteOptions | None = None,
) -> dict:
    """同一个所求只列一次条件。分支首键互异，普通选择和需指明路径的选择共用编号。"""
    fragments = dict(type="array", items=_ref("_Fragment"), maxItems=limit)
    scope = dict(support=fragments, claims=fragments)
    focus = _ref("_Focus")
    goals = []
    facts = fact_codes(actions, roles)
    paths = dict(type="array", items=_ref("_Route"), maxItems=limit) if routes else None
    if facts and collection_followups:
        goals.extend(_followup_goals(actions, facts, defs, scope, paths, limit if unified else None, routed))
    elif facts:
        choices = [_ref("_Fact")]
        defs["_Fact"] = _options(list(facts))
        if paths:
            choices.append(_obj(via=_ref("_Fact"), paths=paths))
            # 能另查集合的编号单独声明，再从普通入口引用，避免重复枚举全部量对。
            eligible, ordinary = [], []
            for code, (op, _) in facts.items():
                group = eligible if actions[op].get("include", {}).get("maxItems") else ordinary
                group.append(code)
            if eligible:
                key = "_Fact"
                if ordinary:
                    key = "_CollectionFact"
                    defs[key] = _options(eligible)
                    defs["_Fact"] = dict(anyOf=[_options(ordinary), _ref(key)])
                members = dict(type="array", items=_ref("_Include"), minItems=1, maxItems=limit - 1)
                choices.append(_obj(with_collection=_ref(key), include=members, paths=paths))
            else:
                defs.pop("_Include", None)
        followups = dict(type="array", items=_ref("_Followup"), maxItems=limit - 1)
        fact = dict(anyOf=choices) if routes else choices[0]
        goals.append(_obj(fact=fact, focus=focus, **scope, followups=followups))
    elif "collect" not in actions and actions.get("compare", {}).get("left") != _ref("_Route"):
        # 仅有关系时，直接集合和逐路比较仍可引用完整路线表。
        defs.pop("_Route", None)
    if collection := actions.get("collect"):
        if routed:
            collection = dict(collect=_options(list(routed.direct)))
        goals.append(_obj(**collection, focus=focus, support=fragments))
    if functions:
        # 无关系时只允许空路线。期望值只描述用户的筛选要求，实际真值要从函数回执核实。
        term = _obj(output=dict(type="integer", enum=list(functions)), expected=dict(type="boolean"), focus=focus)
        goals.append(_obj(
            match=dict(type="array", items=term, minItems=1, maxItems=min(limit, len(functions))),
            match_combine=_options(["all", "any"]), support=fragments,
            paths=paths or dict(type="array", items=dict(type="string"), maxItems=0),
        ))
    if fields := actions.get("compare"):
        def endpoints(**item):
            return dict(type="array", minItems=1, maxItems=limit, items=_obj(**item, focus=focus))

        origins = _by_origin(fields, routes)
        if origins:
            compare = dict(anyOf=[
                _obj(**{key: endpoints(routes=_options(codes))}) for key, codes in origins.items()
            ])
        else:
            compare = endpoints(target=fields["compare"], left=fields["left"], right=fields["right"])
        goals.append(_obj(compare=compare, **scope))
    goals.append(_obj(unknown=actions["unknown"]["unknown"], focus=focus, **scope))
    defs["_Goal"] = dict(anyOf=goals)
    return defs


def _fact(
    goal: dict, actions: dict, facts: dict, collection_followups: bool, routed: RouteOptions | None,
) -> dict | str:
    """只接受本表为该操作提供的附属集合。路径和引文交给原有逐项核验。"""
    code = goal["fact"]
    paths, members = [], []
    if type(code) is dict:
        if routed and routed.via is not None:
            if code.keys() == {"via"} and type(code["via"]) is str and code["via"] in routed.via:
                code, path = routed.via[code["via"]]
                paths = [path]
            elif (routed.via and code.keys() == {"via", "paths"} and type(code["paths"]) is list
                  and len(code["paths"]) >= 2):
                code, paths = code["via"], code["paths"]
            else:
                return inline.PATH
        elif code.keys() == {"via", "paths"}:
            code, paths = code["via"], code["paths"]
        elif not collection_followups and code.keys() == {"with_collection", "include", "paths"}:
            code, paths, members = code["with_collection"], code["paths"], code["include"]
            if type(members) is not list or not members:
                return inline.STRUCTURE
        else:
            return inline.STRUCTURE
    if type(code) is not str or code not in facts:
        return inline.OPERATION_TARGET
    op, value = facts[code]
    fields = actions[op]
    action = {op: value, "followups": goal["followups"]}
    if "paths" in fields:
        action["paths"] = paths
    elif type(goal["fact"]) is dict:
        return inline.PATH
    if "include" in fields:
        action["include"] = members
    elif members:
        return inline.OPERATION_ACTION
    return action


def _comparisons(value: object, fields: dict, routes: Mapping, limit: int) -> list | str:
    """核对组号与组内路线。逐路选项的同源性留给绑定，以便对声明内的错配反馈改选。"""
    origins = _by_origin(fields, routes)
    if origins:
        if type(value) is not dict or len(value) != 1:
            return inline.STRUCTURE
        key, value = next(iter(value.items()))
        if key not in origins:
            return inline.PATH
    if type(value) is not list or not 1 <= len(value) <= limit:
        return inline.STRUCTURE
    goals = []
    for item in value:
        if type(item) is not dict:
            return inline.STRUCTURE
        if origins:
            if item.keys() != {"routes", "focus"} or item["routes"] not in origins[key]:
                return inline.PATH
            action = dict(compare=item["routes"])
        else:
            if item.keys() != {"target", "left", "right", "focus"}:
                return inline.STRUCTURE
            action = dict(compare=item["target"], left=item["left"], right=item["right"])
        goals.append(dict(action=action, focus=item["focus"]))
    return goals


def _match(group: dict, fields: dict, functions: Mapping[int, int], limit: int) -> dict | str:
    """按原顺序展开同一函数的筛选条件。预期真值与每个输出一一对应，不能按编号重排。"""
    if group.keys() != {"match", "match_combine", "paths", "support"}:
        return inline.STRUCTURE
    terms, mode = group["match"], group["match_combine"]
    if type(terms) is not list or not 1 <= len(terms) <= min(limit, len(functions)) or mode not in ("all", "any"):
        return inline.STRUCTURE
    if "paths" not in fields and group["paths"] != []:
        return inline.PATH
    goals, expected = [], {}
    for part in terms:
        if (type(part) is not dict or part.keys() != {"output", "expected", "focus"}
                or type(part["expected"]) is not bool):
            return inline.STRUCTURE
        output = part["output"]
        if type(output) is not int or output not in functions:
            return inline.OPERATION_TARGET
        if output in expected:
            return inline.OPERATION_COMBINE
        expected[output] = part["expected"]
        action = dict(judge=output, followups=[])
        if "paths" in fields:
            action["paths"] = group["paths"]
        if "include" in fields:
            action["include"] = []
        goals.append(dict(action=action, focus=part["focus"], support=group["support"], claims=[]))
    if len({functions[n] for n in expected}) != 1:
        return inline.OPERATION_COMBINE
    return dict(goals=goals, combine="separate", match=(mode, tuple(expected.values())))


def expand(
    batch: dict, actions: dict, routes: Mapping, limit: int, *, collection_followups: bool = False,
    roles: Mapping[int, str] | None = None, defer_total: bool = False, functions: Mapping[int, int] | None = None,
    routed: RouteOptions | None = None,
) -> dict | str:
    """保留原件。只展开已声明的选项，之后仍须按整批核对引用、方向和实际目标数。"""
    goals, facts = [], fact_codes(actions, roles)
    for goal in batch["goals"]:
        if type(goal) is not dict:
            return inline.STRUCTURE
        if functions and "match" in goal:
            if len(batch["goals"]) != 1 or batch["combine"] != "separate":
                return inline.OPERATION_COMBINE
            return _match(goal, actions["judge"], functions, limit)
        if routed and "collect" in goal:
            if goal.keys() != {"collect", "focus", "support"}:
                return inline.STRUCTURE
            if type(goal["collect"]) is not str or goal["collect"] not in routed.direct:
                return inline.OPERATION_TARGET
            target, path = routed.direct[goal["collect"]]
            action = dict(collect=target, paths=[path])
            goals.append(dict(action=action, focus=goal["focus"], support=goal["support"], claims=[]))
            continue
        if "collect" in actions and goal.keys() == {"collect", "paths", "focus", "support"}:
            code = goal["collect"]
            if type(code) is not str or code not in actions["collect"]["collect"]["enum"]:
                return inline.OPERATION_TARGET
            action = dict(collect=int(code.split("/")[1]), paths=goal["paths"])
            goals.append(dict(action=action, focus=goal["focus"], support=goal["support"], claims=[]))
            continue
        if not {"support", "claims"} <= goal.keys():
            return inline.STRUCTURE
        scope = dict(support=goal["support"], claims=goal["claims"])
        keys = goal.keys() - scope.keys()
        if keys == {"compare"} and "compare" in actions:
            group = _comparisons(goal["compare"], actions["compare"], routes, limit)
            if isinstance(group, str):
                return group
            goals.extend(item | scope for item in group)
        elif keys == {"focus", "unknown"}:
            action = dict(unknown=goal["unknown"])
            if routes:
                action["paths"] = []
            goals.append(dict(focus=goal["focus"], action=action, **scope))
        elif keys == {"focus", "fact", "followups"}:
            action = _fact(goal, actions, facts, collection_followups, routed)
            if isinstance(action, str):
                return action
            goals.append(dict(focus=goal["focus"], action=action, **scope))
        else:
            return inline.STRUCTURE
        # 比较组的长度已逐组核对。新版要先核完后续各项，整批展开后的总额留给菜单检查。
        if not defer_total and len(goals) > limit:
            return inline.STRUCTURE
    return dict(goals=goals, combine=batch["combine"])
