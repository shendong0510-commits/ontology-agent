"""为显式准备命令开启一次只读工作集。保留原对象集的范围、授权、页组、行数和复核预算。"""

from collections.abc import Callable
from dataclasses import asdict

from ontology_agent.adapters.platform import Condition, ReadAccess
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.adapters.platform.query import _can_filter
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .first_lookup import FirstLookup
from .grounding import InitialTask
from .measure_lookup import check_water
from .object_sets import ObjectSet, ObjectSets
from .published_event import EventIntent
from .read_result import column_key
from .run_creation import RunCreation, RunPrincipal
from .set_scope import plan_set

type ActionPolicy = Callable[[DeliveryAccess], frozenset[DefinitionRef]]


class DraftFailure(Exception):
    """只用固定分类报告失败，不在异常中包含输入、内部键或平台原文。"""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def need(condition, code="invalid_definition"):
    """未核实的事实一律不能当成已通过，调用方决定整次停止还是提示当前输入。"""
    if not condition:
        raise DraftFailure(code)


def checked(value):
    """原取证端以停因字符串表示未知。空集合仍是一份可核实的结果。"""
    if isinstance(value, str):
        raise DraftFailure(value)
    return value


class ActionSets(ObjectSets):
    """无写权限的单轮工作集。授权和目录只在本次访问生效，不能作为草稿的一部分保存。"""

    approved: frozenset[DefinitionRef]
    may_measure: Callable[[], bool]
    version: int
    claimed = False

    def claim(self):
        """每个命令、回看和派发前核实各用一份独立连接，旧引用不能延续到下一次。"""
        need(not self.claimed and self.session.access.data_snapshot is None, "stale")
        self.claimed = True
        self.guard()

    def ref(self, kind, name) -> DefinitionRef:
        """同一目录中每类 API 名只允许一个可用版本。"""
        ref = self.session.access._directory.refs.get((kind, name))
        need(ref and DefinitionRef(*ref) in self._refs)
        return DefinitionRef(*ref)

    def doc(self, kind, name):
        return self._rows[self.ref(kind, name)]

    def key(self, owner, raw):
        """按目录还原对象参数，拒绝空键和冒充整数的布尔值。"""
        primary = self.doc("objectType", owner)["primaryKey"]["property"]
        value = key_value(self.doc("property", primary)["baseType"], raw)
        need(value is not None and str(value).strip(), "invalid_object")
        return value

    def identity(self) -> dict:
        """供受保护任务记录逐次比较。单轮读取额度和新清单不属于原问题条件。"""
        return dict(access=asdict(self.access), release=self.session.access.release, context=dict(self.scope.context),
                    terms=asdict(self.intent.terms()), source=self.scope.source, scopeVersion=self.scope.version,
                    zone=self.session.access.time_zone, snapshots=[asdict(s) for s in self.scope.snapshots])

    def guard(self):
        """跨过异步等待后重核任务、范围和本轮已经签发的读取许可。"""
        checked(self.check())
        for source in self._issued.values():
            checked(self._source(source))

    async def direct(
        self, owner: str, fields=(), *, keys=None, text: str | None = None, equals=None,
    ) -> ObjectSet:
        """点查只接收服务端已定位的键。手选只搜获准的业务标题，查空只用已绑定的外键和原分区。"""
        ref = self.ref("objectType", owner)
        need(sum(v is not None for v in (keys, text, equals)) == 1, "invalid_selection")
        title = self.doc("objectType", owner).get("displayProperty")
        primary = self.doc("objectType", owner)["primaryKey"]["property"]
        select = list(dict.fromkeys(fields))
        if equals:
            select.append(equals[0])
        if title and title != primary:
            right = self.path_policy and self.path_policy(self.access, ref)
            display = self.ref("property", title)
            if right and (display in right.display or self.allow_column and self.allow_column(self.access, display)):
                select.append(title)
        columns = tuple(dict.fromkeys(self.ref("property", name) for name in select))
        plan = plan_set(
            self.session, self._catalog, self._rows, self.access, self.intent, self.scope, self.path_policy,
            self.value_policy, self.allow_column, ref, columns, (), linked=False,
        )
        checked(await self.verify(tuple(dict.fromkeys(self._refs[r] for r in plan.required()))))
        docs = {DefinitionRef(*r): d for r, d in self.session.details.items()}
        obj, props, terms = plan.bind(self.session, docs)
        labels = [d for d in props if d.ref.ref != primary and d.definition["baseType"] == "string"
                  and (d.ref.ref == title or DefinitionRef(*d.ref) in plan.display)]
        if text is not None:
            need(labels and text.strip(), "missing_title")
            # 没有索引时只在已核定且有预算的范围内查全再筛，不把输入原文传作主键。
            if len(labels) == 1 and _can_filter(labels[0].definition, "contains"):
                terms += (Condition(labels[0], "contains", text),)
        if equals:
            column = docs[self.ref("property", equals[0])]
            need(_can_filter(column.definition, "eq"), "incomplete")
            terms += (Condition(column, "eq", equals[1]),)
        need(keys or terms, "missing_scope")
        checked(self._current(None, (plan.permit,)))
        group = checked(await self.query(obj, keys=keys, select=props, where=terms or None))
        checked(self._current(None, (plan.permit,)))
        rows, gaps = self._collect(None, plan, group)
        if keys is not None:
            need(len(keys) == len(rows) and set(keys) == {r.key for r in rows}, "wrong_origin")
        found = self._issue(ObjectSet(obj, props, rows, (group,), None, None, tuple(labels), (), terms, gaps,
                                      (plan.permit,)))
        if text is None:
            return found
        matches = tuple(r.key for r in rows if any(
            text.casefold() in (r.properties[column_key(d)] or "").casefold() for d in labels
        ))
        return checked(self.subset(found, matches))

    async def candidates(self, spec, origin) -> tuple[tuple[dict, ...], dict]:
        """原选择只给服务端实键。每次重列完整候选并点查范围，使用新票据，不沿用旧票据。"""
        from ontology_agent.adapters.platform.actions import list_action_candidates

        owner = spec.objects[spec.candidate]
        owners = {owner}
        if spec.start:
            need(origin is not None, "missing_origin")
            owners.add(spec.objects[spec.start])
        else:
            need(origin is None, "invalid_origin")
        pages, count = self.limits()
        need(pages, "budget")
        ref = self._refs[spec.ref]
        result = await list_action_candidates(self.session.access, ref, origin=origin, max_pages=pages, max_rows=count)
        self.charge(len(result), sum(len(p["items"]) for p in result))
        self.guard()
        items = {}
        for page in result:
            need(page["parameter"] == spec.candidate and page["version"] == int(spec.ref.version)
                 and not page["withheld"] and not page["issues"]
                 and page["dataSnapshot"] == self._snapshot, "stale_candidate")
            for name, entries in (("rowScope", page["rowScope"]), ("freshness", page["freshness"])):
                need(len(entries) == len(owners) and {e["objectType"] for e in entries} == owners, "scope_mismatch")
                for e in entries:
                    obj = e["objectType"]
                    if name == "rowScope":
                        right = self.path_policy and self.path_policy(self.access, self.ref("objectType", obj))
                        need(right and (e["rows"] == "all" if right.global_rows else
                             e["rows"] == "plants" and e.get("plants") == [self.intent.plant]), "scope_mismatch")
                    else:
                        check_water(e, self.intent, live_types=self.live_types)
            for row in page["items"]:
                key = self.key(owner, row["key"])
                need(row["objectType"] == owner and key not in items, "stale_candidate")
                items[key] = row
        need(result and result[0]["total"] == len(items), "stale_candidate")
        return result, items


async def open_action_sets(
    sdk: ReadAccess, access: DeliveryAccess, question: str, *, service: RunCreation, principal: RunPrincipal,
    context: dict[str, str], intent: EventIntent, release: int, zone: str, authorize: ActionPolicy,
    current: Callable[[], bool], version: int = 0, reads_left: int = 32, max_definitions: int = 256,
    directory_bytes: int = 1 << 20, allow_trial: bool = False,
) -> ActionSets:
    """在运行端已领取的独占只读连接内调用。每个命令和派发前重核各开一次，连接由调用方关闭。"""
    owner = access.owner
    need(principal.can_read is True and current() is True and principal.subject == (
        owner.user, owner.application, owner.ontology,
    ) and (access.authorization, access.revision) == (principal.authorization, principal.revision)
         and service.scope and service.historical and type(version) is int and version >= 0, "not_authorized")
    need(not sdk.stop and sdk.directory_id is None and sdk.data_snapshot is None and type(release) is int
         and sdk._application == owner.application and sdk._ontology == owner.ontology
         and {"list_definitions", "get_definitions", "query_objects", "describe_action"} <= dict(sdk.catalog).keys()
         and "submit_action" not in dict(sdk.catalog), "unavailable")
    scope = service.scope.expected(principal, dict(context))
    approved = authorize(access)
    need(scope and scope.same_terms(intent) and type(approved) is frozenset and approved
         and all(type(r) is DefinitionRef and r.kind == "actionType" for r in approved), "not_authorized")
    task = InitialTask(owner.run_id, access.revision, question, access.authorization, sdk, reads_left,
                       release=str(release), zone=zone)

    def valid():
        """授权一旦变化就废止这次访问。不会换成另一个已登录者继续查数。"""
        if not (current() is True and authorize(access) == approved
                and service.scope.expected(principal, dict(scope.context)) == scope):
            sdk.invalidate()
        return None if sdk.stop else task

    session = FirstLookup(sdk, valid, max_bytes=directory_bytes, max_candidates=0,
                          max_definitions=max_definitions, allow_trial=allow_trial)
    need(session.view is task, "not_authorized")
    checked(await session.open())
    need(not session.directory.stop, "incomplete")
    sets = ActionSets(session, access, intent, scope, service.path_policy, service.value_policy, session.check,
                      service.historical.max_requests, allow_column=service.allow_column)
    sets.approved, sets.version = approved, version
    sets.historical = service.historical
    sets.may_measure = lambda: bool(service.allow_measure and service.allow_measure(access) is True)
    sets.live_types = frozenset(sets._rows[r]["objectType"] for r in approved if r in sets._rows)
    sets.guard()
    return sets
