"""在既有只读单图内准备、选择和核实行动。对外只交编辑区和安全提示，原件仅供图外受保护交接。"""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from secrets import token_urlsafe

from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.adapters.platform.actions import ActionFailure
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.graph.routing import ReadCycle, build_read_graph

from .action_definitions import ActionSpec, actions
from .action_history import original as _original, review_action_evidence, recheck_action, verify_evidence
from .action_parent import capture_action_parent, verify_parent
from .action_prefill import suggestions
from .action_preflight import Assessment, label
from .action_reads import ActionSets, DraftFailure, need, open_action_sets
from .filtered_property import _digest

__all__ = (
    "ActionModel", "DraftFailure", "capture_action_parent", "open_action_sets", "prepare_action_draft",
    "revise_action_draft", "recheck_action", "review_action_draft", "review_action_evidence",
)

_ISSUES = {
    "missing_input": "请补齐必填项和核查所需的输入。",
    "duplicate": "已存在匹配的记录，请先核对现有记录。",
    "not_related": "没有查到所选对象之间符合条件的关联。",
    "different_property": "记录与所选关联对象的字段值不一致。",
    "invalid_amount": "请输入大于 0 的数字。",
    "above_limit": "数量超过本次核实的上限。",
    "unit_mismatch": "缺少计量单位，或各笔使用的单位不一致。",
    "receipt_limit": "相关依据过多，超出单次核对上限。",
}


def _ref():
    return token_urlsafe(16)


def _kind(spec, name):
    if name in spec.objects:
        return "object"
    if name in spec.choices:
        return "choice"
    k = spec.params[name]["baseType"]
    return "text" if k == "string" else k


def _field(spec, name):
    param = spec.params[name]
    row = dict(parameterRef=_ref(), name=param["name"], kind=_kind(spec, name), required=param["required"])
    if "default" in param:
        row.update(hasDefault=True, hint="由平台按已核对象或发布缺省值补齐。")
    elif not param["required"] and spec.definition["template"] == "modifyObject":
        row.update(preservesOnOmit=True)
    if name == spec.candidate and spec.start:
        row["hint"] = f"先选择{spec.params[spec.start]['name']}，再核对可选对象。"
    if unit := param.get("unit", {}).get("fixed"):
        row["unit"] = unit
    return row


def _public(bindings, items):
    actions = [dict(actionRef=ref, name=b["name"], effect=b["effect"], parameters=list(b["params"].values()))
               for ref, b in bindings.items()]
    return dict(actions=actions, items=items)


def _seal(value):
    """检测受保护记录的意外变更。持久化认证和归属仍由图外服务负责。"""
    value["integrity"] = _digest(value)
    return deepcopy(value)


@dataclass(frozen=True, repr=False)
class ActionModel:
    """服务端批准的一次匿名提议。只有审核过的片段和闭集可选，模型不能提交标量或索取写工具。"""

    approve: Callable[[dict], bool]
    propose: Callable[[dict], Awaitable[dict]]
    fragments: tuple[str, ...] = ()


class _Editor:
    """公开编号每轮重发。实键、参数名、授权代次和候选起点只存服务端。"""

    def __init__(self, sets, specs, catalog):
        self.sets, self.specs, self.catalog = sets, specs, catalog
        self.bindings, self.options, self.by_action = {}, {}, {}
        self.items, self.prefills, self.checks = [], [], []
        self.checked = None
        self.units = {}
        self.source = None
        for name, spec in specs.items():
            alias = self.by_action[name] = _ref()
            fields = {p: _field(spec, p) for p in spec.params}
            # 只把本次表单内的参数引用交给桌面。候选来源与起点实键不出服务端。
            for param in spec.objects:
                fields[param]["lookupAllowed"] = param != spec.candidate
            if spec.candidate and spec.start:
                fields[spec.candidate]["dependsOn"] = fields[spec.start]["parameterRef"]
            # 内容版本只留在受保护的绑定里。退回编辑后没有预检原件，离线排查仍须核对同一版授权。
            self.bindings[alias] = dict(
                id=name, version=spec.ref.version, name=spec.definition["name"], effect=spec.definition["effect"],
                definition=_digest(spec.definition), params=fields,
            )
            for p, choices in spec.choices.items():
                for c in choices:
                    self.option(spec, p, c["value"], c.get("label") or str(c["value"]))

    def field(self, spec, name):
        return self.bindings[self.by_action[spec.ref.ref]]["params"][name]

    def option(self, spec, name, key, title, *, start=None):
        """同一个参数可能因多个起点得到相同对象，不能跨起点复用选项。"""
        field = self.field(spec, name)
        value = dict(parameterRef=field["parameterRef"], key=key, start=start)
        for option in field.setdefault("options", []):
            ref = option["optionRef"]
            if self.options[ref] == value:
                return ref
        ref = _ref()
        self.options[ref] = value
        field["options"].append(dict(optionRef=ref, label=title))
        return ref

    def encode(self, spec, params, *, item=None):
        fields = []
        for name, value in params.items():
            param = self.field(spec, name)
            field = dict(parameterRef=param["parameterRef"])
            if name in spec.objects or name in spec.choices:
                start = params.get(spec.start) if name == spec.candidate else None
                exact = [o["optionRef"] for o in param.get("options", ()) if self.options[o["optionRef"]] ==
                         dict(parameterRef=field["parameterRef"], key=value, start=start)]
                need(len(exact) == 1, "invalid_selection")
                field["optionRef"] = exact[0]
            else:
                field["value"] = str(value) if type(value) is int else value
            fields.append(field)
        result = dict(actionRef=self.by_action[spec.ref.ref], fields=fields)
        if item:
            result["itemRef"] = item
        return result

    def _resolve(self, previous, alias):
        binding = previous["binding"].get(alias)
        need(binding, "invalid_selection")
        spec = self.specs.get(binding["id"])
        need(spec and _digest(spec.definition) == binding["definition"], "stale")
        reverse = {field["parameterRef"]: key for key, field in binding["params"].items()}
        return spec, reverse

    def decode(self, previous, item, mode):
        """只接受原版本参数和选项。切换起点时 select 清旧选项，preview 必须明确重新选择。"""
        need(type(item) is dict and {"actionRef", "fields"} <= item.keys() <= {"actionRef", "fields", "itemRef"}
             and type(item["fields"]) is list, "invalid_selection")
        spec, reverse = self._resolve(previous, item["actionRef"])
        params, origin = {}, None
        for field in item["fields"]:
            need(type(field) is dict and field.keys() in (
                {"parameterRef", "optionRef"}, {"parameterRef", "value"},
            ), "invalid_selection")
            ref = field["parameterRef"]
            name = reverse.get(ref)
            need(name and name not in params and "default" not in spec.params[name], "invalid_selection")
            if name in spec.objects or name in spec.choices:
                option = previous["options"].get(field.get("optionRef"))
                need(option and option["parameterRef"] == ref, "invalid_selection")
                params[name] = option["key"]
                if name == spec.candidate:
                    origin = option["start"]
            else:
                need("value" in field, "invalid_selection")
                params[name] = spec.scalar(name, field["value"])
        if spec.candidate in params and spec.start and origin != params.get(spec.start):
            need(mode == "select", "stale_candidate")
            del params[spec.candidate]
        return spec, params

    async def parent(self, source):
        """只有同一行动、同一目标和同一数量都唯一时才全填。多笔仅抽出公共核查起点。"""
        inputs = {}
        for row in source["rows"]:
            for spec in self.specs.values():
                for params, objects, title in await suggestions(self.sets, spec, self.catalog, row):
                    for name, node in objects:
                        self.option(spec, name, node.rows[0].key, label(node, node.rows[0]))
                    code = _digest([spec.ref.ref, params])
                    inputs[code] = (spec, params, title)
        for spec, params, title in inputs.values():
            self.prefills.append(dict(source=title, input=self.encode(spec, params)))
        if self.prefills:
            self.source = source
        if len(inputs) == 1:
            self.items.append(self.prefills[0]["input"])
        elif len(inputs) > 1:
            starts = {(spec.ref.ref, p[spec.origin]) for spec, p, _ in inputs.values()}
            if len(starts) == 1:
                action, value = starts.pop()
                spec = self.specs[action]
                self.items.append(self.encode(spec, {spec.origin: value}))
        need(self.sets.session.access.data_snapshot != source["dataSnapshot"], "stale")

    async def suggestion(self, model: ActionModel):
        """审核的仅是这份投影。不发原问、真实键、来源、回执、草稿值或选项票据。"""
        refs = {}
        for fragment in model.fragments:
            need(type(fragment) is str and fragment.strip() and fragment in self.sets.session.view.question,
                 "invalid_selection")
            refs[_ref()] = fragment
        actions = deepcopy(_public(self.bindings, [])["actions"])
        for action in actions:
            for field in action["parameters"]:
                if field["kind"] == "object":
                    field.pop("lookupAllowed", None)
                    field.pop("dependsOn", None)
                    for i, option in enumerate(field.get("options", ()), 1):
                        option["label"] = f"已核对象 {i}"
        packet = dict(tool="draft_action", actions=actions, fragments=refs)
        need(model.approve(deepcopy(packet)) is True, "not_authorized")
        self.sets.guard()
        response = await model.propose(deepcopy(packet))
        self.sets.guard()
        need(model.approve(deepcopy(packet)) is True, "not_authorized")
        need(type(response) is dict and response.keys() == {"tool", "input"} and response["tool"] == "draft_action",
             "invalid_selection")
        item = deepcopy(response["input"])
        need(type(item) is dict and item.keys() == {"actionRef", "fields"}, "invalid_selection")
        for field in item["fields"]:
            need(field.keys() in ({"parameterRef", "optionRef"}, {"parameterRef", "fragmentRef"}), "invalid_selection")
            if "fragmentRef" in field:
                field["value"] = refs[field.pop("fragmentRef")]
        spec, params = self.decode(dict(binding=self.bindings, options=self.options), item, "select")
        self.items.clear()
        await self.selected(spec, params)

    async def selected(self, spec, params, *, lookup=None, item=None, preview=False, offer=True):
        """手选和受限提议还原后使用相同的点查、关联、枚举与标量核对。"""
        assessment = Assessment(self.sets, spec, self.catalog)
        choices = await assessment.objects_for(params, offer=offer and not preview)
        for name, obj in assessment.objects.items():
            start = params.get(spec.start) if name == spec.candidate else None
            self.option(spec, name, obj["key"], obj["label"], start=start)
        if choices and offer and not preview:
            node = await self.sets.direct(spec.objects[spec.candidate], keys=tuple(choices))
            for row in node.rows:
                self.option(spec, spec.candidate, row.key, label(node, row), start=params.get(spec.start))
        if lookup:
            name, text = lookup
            need(name in spec.objects and name != spec.candidate, "invalid_selection")
            node = await self.sets.direct(spec.objects[name], text=text)
            for row in node.rows:
                self.option(spec, name, row.key, label(node, row))
        for check in spec.checks:
            if (name := check.rule.get("parameter")) and (unit := spec.unit(name, assessment.objects, params)):
                values = self.units.setdefault((spec.ref, name), set())
                values.add(unit)
                if len(values) == 1:
                    self.field(spec, name)["unit"] = unit
                else:
                    # 多项共用同一张参数说明。不同单位不能把最后一项的单位写到其他项旁边。
                    self.field(spec, name).pop("unit", None)
        encoded = self.encode(spec, params, item=item)
        self.items.append(encoded)
        outcome = dict(evidence=assessment.facts, missing=[self.field(spec, name)["name"] for name, p in
                       spec.params.items() if p["required"] and "default" not in p and name not in params])
        self.checks.append(outcome)
        if item:
            outcome["itemRef"] = item
        if preview:
            try:
                self.checked = await assessment.complete(params, item_ref=item)
                outcome["status"] = "verified"
            except DraftFailure as e:
                if e.code not in _ISSUES:
                    raise
                outcome.update(status="blocked", code=e.code, message=_ISSUES[e.code])

    async def command(self, draft, command):
        """只处理当前版本。多笔首次分配稳定项号，以后只允许更新运行端选定的那一笔。"""
        mode = command.get("mode")
        need(type(command.get("expectedVersion")) is int and command["expectedVersion"] == self.sets.version,
             "stale")
        need(mode in ("select", "preview", "edit") and command.keys() <= {
            "mode", "expectedVersion", "itemRef", "items", "lookup",
        } and ("lookup" not in command or mode == "select"), "invalid_selection")
        existing = draft["editor"]["items"]
        saved = {i["itemRef"]: i for i in existing if "itemRef" in i}
        if mode == "edit":
            need("items" not in command and command.get("itemRef") in saved, "invalid_selection")
            items = [saved[command["itemRef"]]]
        else:
            items = command.get("items")
            need(type(items) is list and items, "invalid_selection")
        if saved:
            need(len(items) == 1, "invalid_selection")
            active = items[0].get("itemRef", command.get("itemRef"))
            need(active in saved and command.get("itemRef", active) == active, "invalid_selection")
        else:
            need("itemRef" not in command and all("itemRef" not in v for v in items), "invalid_selection")
            active = None
        lookup = None
        if "lookup" in command:
            row = command["lookup"]
            need(len(items) == 1 and type(row) is dict and row.keys() == {"actionRef", "parameterRef", "text"}
                 and row["actionRef"] == items[0]["actionRef"] and type(row["text"]) is str
                 and row["text"].strip() and len(row["text"]) <= 200 and "\x00" not in row["text"], "invalid_selection")
            _, reverse = self._resolve(draft, row["actionRef"])
            lookup = reverse.get(row["parameterRef"]), row["text"]
        if saved:
            # 编辑命令只有当前项的替换权。其余项从受保护的原表单重发，不能借缺省、改号或换序删除。
            for ref, prior in saved.items():
                chosen = ref == active
                spec, params = self.decode(draft, items[0] if chosen else prior, mode if chosen else "edit")
                await self.selected(spec, params, lookup=lookup if chosen else None, item=ref,
                                    preview=chosen and mode == "preview", offer=chosen)
            return
        inputs = [self.decode(draft, item, mode) for item in items]
        for i, (spec, params) in enumerate(inputs):
            item = _ref() if mode == "preview" or len(inputs) > 1 else None
            await self.selected(spec, params, lookup=lookup, item=item, preview=mode == "preview" and i == 0,
                                offer=mode == "select")

    def result(self):
        """editor 是唯一可直接用于表单的投影。其余字段必须留在执行端。"""
        identity = self.sets.identity()
        # 目录时区已与本轮授权核对。只给桌面表单，模型提议和浏览器命令均不参与选区。
        editor = _public(self.bindings, self.items) | {"timeZone": identity["zone"]}
        if self.prefills:
            editor["prefills"] = self.prefills
        result = dict(identity=identity, binding=self.bindings, options=self.options, editor=editor,
                      checks=self.checks, checked=self.checked)
        if self.source:
            result["parent"] = self.source
        return _seal(result)

    def offered(self, draft):
        """重核预填时以实键、实参和原业务出处比对，忽略本轮重新分配的公开引用。"""
        result = []
        for entry in draft["editor"].get("prefills", []):
            spec, params = self.decode(draft, entry["input"], "select")
            result.append(_digest([spec.ref.ref, params, entry["source"]]))
        return sorted(result)


def _parent_measures(sets, parent):
    if parent is None:
        return ()
    verify_parent(sets, parent)
    return tuple(row["basis"] for row in parent["rows"] if "basis" in row)


async def _graph(sets, *, parent=None, model=None, draft=None, command=None):
    """沿用单图 reason → read → verify。状态只携带固定进度，平台与模型结果均保存在本次领取内。"""
    editor = result = None

    async def reason(_):
        nonlocal editor
        sets.guard()
        extra = _parent_measures(sets, parent)
        if draft is not None:
            _original(sets, draft)
        specs, catalog = await actions(sets, extra)
        editor = _Editor(sets, specs, catalog)
        return {"status": "read"}

    async def execute(_):
        if draft is not None:
            await editor.command(draft, command)
        else:
            if parent:
                await editor.parent(parent)
            if model and not editor.prefills:
                await editor.suggestion(model)
        return {"status": "continue"}

    async def verify(_):
        nonlocal result
        sets.guard()
        result = editor.result()
        return {"status": "answered"}

    try:
        sets.claim()
        graph = build_read_graph(ReadCycle(reason, execute, verify), asynchronous=True)
        state = await graph.ainvoke({})
        need(state.get("status") == "answered" and result, "incomplete")
        sets.guard()
        return result
    except DraftFailure:
        raise
    except ActionFailure as error:
        raise DraftFailure(error.code) from None
    except ReadFailure as error:
        raise DraftFailure(error.stop) from None
    except QuantityGap as error:
        raise DraftFailure(str(error)) from None
    except Exception:
        raise DraftFailure("invalid_selection") from None


async def prepare_action_draft(sets: ActionSets, *, parent: dict | None = None, model: ActionModel | None = None):
    """显式准备，缺省不外发模型。没有父来源时保持空白，让用户选择获准的行动。"""
    return await _graph(sets, parent=parent, model=model)


async def revise_action_draft(sets: ActionSets, draft: dict, command: dict):
    """按 ActionDraftCommand 受控编辑。preview 只核当前一项，不取得预检、提交或查证权限。"""
    return await _graph(sets, draft=draft, command=command)


async def review_action_draft(sets: ActionSets, draft: dict) -> dict:
    """用新连接重核本任务可见定义、对象标题、候选与已核依据。通过后只返回原表单，不换用新值。"""
    try:
        sets.claim()
        _original(sets, draft)
        parent = draft.get("parent")
        specs, catalog = await actions(sets, _parent_measures(sets, parent))
        editor = _Editor(sets, specs, catalog)
        if draft["editor"].get("prefills"):
            need(parent, "parent_unavailable")
            await editor.parent(parent)
            need(editor.offered(editor.result()) == editor.offered(draft), "parent_changed")
        if draft.get("checked"):
            await verify_evidence(sets, specs, catalog, draft["checked"])
        for alias, binding in draft["binding"].items():
            spec, _ = editor._resolve(draft, alias)
            for name, field in binding["params"].items():
                if name not in spec.objects or "options" not in field:
                    continue
                options = {o["optionRef"]: o["label"] for o in field["options"]}
                by_origin = {}
                for ref, title in options.items():
                    option = draft["options"][ref]
                    need(option["parameterRef"] == field["parameterRef"], "stale")
                    by_origin.setdefault(option["start"], {})[option["key"]] = title
                for start, titles in by_origin.items():
                    if name == spec.candidate:
                        if spec.start:
                            await sets.direct(spec.objects[spec.start], keys=(start,))
                        _, choices = await sets.candidates(spec, start)
                        need(titles.keys() <= choices.keys(), "stale_candidate")
                    node = await sets.direct(spec.objects[name], keys=tuple(titles))
                    need(all(label(node, row) == titles[row.key] for row in node.rows), "changed")
        sets.guard()
        # 旧稿只在受保护的身份中记录时区。原件及当前权限核对通过后再补入副本，原稿保持不变。
        return deepcopy(draft["editor"]) | {"timeZone": draft["identity"]["zone"]}
    except DraftFailure:
        raise
    except Exception:
        raise DraftFailure("unavailable") from None
