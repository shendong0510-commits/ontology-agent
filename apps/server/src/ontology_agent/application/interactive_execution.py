"""把本轮模型操作绑定到已发布定义和已核集合。模型不能传入业务键、公式、身份或工具实现。"""

import re
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace

from ontology_agent.adapters.models.read_tools import ReadCall, ReadPacket
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent.grounding.semantic_binding import _CLOCK, question_clocks
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .derive_facts import Compared, Derivations, Evaluated, Measured, Source
from .group_totals import missing_total, verified_total
from .interactive_observations import reused
from .object_sets import ObjectSet, ObjectSets, SetFilter
from .read_catalog import ReadCatalog
from .read_feedback import Projection, feedback_gap
from .read_result import (
    Finding, ResultSelection, chain, comparison_operands, comparison_source, relied_on, selectable,
)
from .session_read import SessionRead
from .set_scope import plan_set
from .workspace_progress import observing_tool


def competitors(sets, book, refs, *, allow_measure, allow_verdict):
    """模型指出哪几种解释有分歧。程序从完整目录复核候选的可用性、是否可替代以及显示差异。"""
    if sets.check():
        return ()
    ids = [book.ids[r] for ref in dict.fromkeys(refs)
           if (r := sets._refs.get(ref)) is not None and r in book.ids]
    if len(ids) < 2:
        return ()
    rows = {e["id"]: e for e in book.view(ids)["entries"]}
    access = sets.access

    def right(key):
        ref = DefinitionRef(*book.refs[key])
        policy = sets.value_policy if sets.scope.snapshot_for(ref.ref) else sets.path_policy
        return policy and policy(access, ref)

    def available(key):
        entry = rows[key]
        kind = book.refs[key].kind
        if kind == "objectType":
            return bool(right(key))
        if kind == "linkType":
            return bool(right(entry["from"]) and right(entry["to"]))
        grant = right(entry["owner"])
        if not grant:
            return False
        if kind == "function":
            return allow_verdict and allow_verdict() is True
        if kind == "query":
            return allow_measure and allow_measure() is True
        ref = DefinitionRef(*book.refs[key])
        return ref in grant.display or sets.allow_column and sets.allow_column(access, ref) is True

    selected = [i for i in ids if rows[i].get("name") and available(i)]
    if len(selected) < 2:
        return ()
    kinds = {book.refs[i].kind for i in selected}
    if kinds == {"linkType"}:
        endpoints = [{rows[i]["from"], rows[i]["to"]} for i in selected]
        if not set.intersection(*endpoints):
            return ()
    elif kinds == {"property"}:
        # 同类量可能来自不同主体。允许跨属主澄清，也允许同属主上相互竞争的时间用途。
        types = {rows[i].get("type") for i in selected}
        if len(types) > 1 and not types <= {"decimal", "integer"}:
            return ()
    elif len(kinds) > 1 and not kinds <= {"query", "property"}:
        return ()
    if kinds <= {"query", "property"} and "query" in kinds and any(
        book.refs[i].kind == "property" and rows[i].get("type") not in {"integer", "decimal"} for i in selected
    ):
        return ()
    labels = [rows[i]["name"] for i in selected]
    owners = {rows[i].get("owner") for i in selected}
    if len(owners) > 1 or len(set(labels)) < len(labels):
        labels = [" · ".join(filter(None, (rows.get(rows[i].get("owner"), {}).get("name"), rows[i]["name"])))
                  for i in selected]
    if len(set(labels)) < len(labels):
        return ()
    return tuple((DefinitionRef(*book.refs[i]), label) for i, label in zip(selected, labels, strict=True))


def _clock_fragment(question: str, value: str) -> bool:
    """同一数字另有独立出处时仍可用于编号等条件。只提示全部出处都落在钟点内的片段。"""
    if not value or value not in question:
        return False
    spans = [span for span, _ in question_clocks(question)]
    return bool(spans) and all(
        any((start, end) == hit.span() or value.isnumeric() and start <= hit.start() and hit.end() <= end
            for start, end in spans)
        for hit in re.finditer(re.escape(value), question)
    )


class Investigation:
    """一次领取的工作集。查询资料、匿名号和已核实的临时结果随领取结束一起失效。"""

    def __init__(
        self, sets: ObjectSets, derivations: Derivations, book: ReadCatalog, *,
        allow_measure: Callable[[], bool] | None, allow_verdict: Callable[[], bool] | None,
        chosen: DefinitionRef | None = None, followup: SessionRead | None = None,
    ):
        self.sets, self.derive, self.book = sets, derivations, book
        self.allow_measure, self.allow_verdict = allow_measure, allow_verdict
        self.chosen = chosen
        self.followup = followup
        self.question = sets.session.view.question
        self.options: tuple[tuple[DefinitionRef, str], ...] = ()
        self.done = False
        self.stop = None
        self.facts: dict[str, Finding] = {}
        self._pending_origins: dict[str, Finding] = {}
        self.feedback: list[dict] = []
        self._history = []
        self._issued = None
        self.requested: tuple[str, ...] = ()
        self.focus: tuple[str, ...] = ()
        self.follow_ups: tuple = ()
        # 只在首批查询受理整体跟进。交付或澄清一经提出，即使引用失效也不能回到整组。
        self._follow_up_intent: bool | None = None
        self._partial = False
        self._projection = Projection(book)
        self._seen = set()
        self._next = 1
        self._queries = {}
        self._cache = {}
        self._last_empty = False
        self._final = False
        self._last_read = False
        # 小目录里的说明已经单独核准，第一次即可用。大目录按需展开。
        self._inspect = ({k for k in book.refs if k.startswith(("m", "f"))}
                         if book.view()["partial"] else set(book.refs))
        if followup:
            self._inspect.update(followup.inspect)
        if chosen:
            key = self._id(chosen)
            self._inspect.add(key)
            self.feedback.append(dict(tool="clarify", status="ok", refs=[key]))
        self._view = book.view(self._inspect)

    def _id(self, ref) -> str:
        return self.book.ids[self.sets._refs[ref]]

    def _permitted(self) -> bool:
        if self.sets.check():
            return False
        for finding in self.facts.values():
            value = finding.result
            if isinstance(value, ObjectSet) and not value.permits(
                self.sets.access, self.sets.scope, self.sets.path_policy, self.sets.value_policy, self.sets.allow_column,
            ):
                return False
            if isinstance(value, Measured) and not (self.allow_measure and self.allow_measure() is True):
                return False
            if isinstance(value, Evaluated) and not (self.allow_verdict and self.allow_verdict() is True):
                return False
        return True

    def packet(self, final: bool = False, *, last_read: bool = False) -> ReadPacket:
        """只有当前仍可查看的结果才能出现在下一轮。旧授权失效后停止派发。"""
        if self.done or not self._permitted():
            self.stop = "not_authorized"
            self.done = True
            raise PermissionError("not_authorized")
        self._final = final
        self._last_read = last_read
        self._view = self.book.view(self._inspect)
        more = self._view["partial"] or bool(self.book._notes.keys() - self._inspect)
        # 主号可在同批预引用。上游层号只有实际回传后才可用于取数、计算和交付。
        self.facts.update(self._pending_origins)
        self._pending_origins.clear()
        self._projection.disclose(self.feedback, self.facts, intent=self.sets.intent,
                                  zone=self.sets.session.access.time_zone, catalog=self.derive.catalog)
        self._issued = len(self.feedback), self._view
        return ReadPacket(self.question, self._view, tuple(self.feedback), final, self._starts(),
                          inspectable=more, deadline_inclusive=self.book.deadline_inclusive, last_read=last_read,
                          history=tuple(self._history), anchors=self.followup.anchors if self.followup else (),
                          can_request_follow_up=self._follow_up_intent is None)

    def _ref(self, token: str, kind: str | None = None):
        ref = self.book.refs.get(token)
        if not ref or token not in self._view.ids:
            raise QuantityGap("unknown_ref")
        if kind and ref.kind != kind:
            raise QuantityGap("wrong_owner")
        return ref

    def _fact(self, token: str) -> Finding:
        if token not in self.facts:
            raise QuantityGap("missing_source")
        finding = self.facts[token]
        # 上游集合自身只含前缀原页。发起新操作前还须核对决定它入选的终点原件。
        if finding.origin and (stop := self.sets._source(self.facts[finding.origin].result)):
            raise QuantityGap(stop)
        return finding

    def _column(self, token: str, fact: Finding):
        if not token:
            return None
        if token in self.book.outputs:
            return self.book.outputs[token]
        if token in ("total", "quantity", "baseline", "difference", "balance"):
            return token
        ref = self._ref(token)
        if ref.kind == "query" and isinstance(fact.result, Measured) and fact.result.definition.ref == ref:
            return "total"
        if isinstance(fact.result, ObjectSet):
            if fact.result.owner.primary_key.ref == ref:
                return None
            if not any(c.ref == ref for node in chain(fact.result) for c in node.columns):
                raise QuantityGap("missing_column")
        column = self.sets.session.details.get(ref)
        if ref.kind != "property" or not column:
            raise QuantityGap("missing_column")
        return column

    def _refs(self, args: dict) -> list[str]:
        """只回写可见编号。内部错误、未知输入、筛选原文和未经核实的名字一律留在服务端。"""
        tokens = [args.get(k) for k in ("source", "left", "field", "right", "other", "definition")]
        tokens.extend(args.get("via", ()))
        tokens.extend(args.get("select", ()))
        tokens.extend(w["field"] for w in args.get("where", ()))
        return list(dict.fromkeys(t for t in tokens if t in self._view.ids or t in self.facts))

    def _suggest(self, args: dict) -> list[str]:
        """归属错误时给出声明的类型和已取得的同型集合。选择哪个由模型自行判断。"""
        refs = self._refs(args)
        owners = {e["owner"] for e in self._view["entries"] if e["id"] in refs and "owner" in e}
        options = [key for key, f in self.facts.items() if isinstance(f.result, ObjectSet)
                   and self.book.ids[f.subject] in owners]
        return list(dict.fromkeys((*refs, *sorted(owners), *options)))

    def _origin_candidates(self, args: dict, issue: str, refs: list[str]) -> list[str]:
        """只提示本次用错的结果中已披露的来源。模型仍须自己选择起点和路径。"""
        sources = {args.get(k) for k in ("source", "left", "right")}
        options = [f for f in self.facts.values() if f.origin and f.origin in sources]
        if not options:
            return []
        if issue == "invalid_items":
            items = args.get("items")
            if type(items) is not list or not items or any(type(i) is not str for i in items):
                return []
            return [f.handle for f in options if self._projection.includes(f.handle, items)]
        owners = refs
        if issue == "wrong_direction" and args.get("via"):
            edge = next((e for e in self._view["entries"] if e["id"] == args["via"][0]), {})
            owners = {edge[side] for direction, side in (("forward", "from"), ("reverse", "to"))
                      if direction in edge}
        return [f.handle for f in options if self.book.ids[f.subject] in owners]

    def _conditions(self, args: dict) -> list[dict]:
        """将已核准的筛选条件与返回的行数放在一起，避免下一轮混淆多个同型集合。"""
        source = self.facts.get(args["source"])
        terms = []
        for term in args.get("where", ()):
            field, value = term["field"], term["value"]
            if field not in self._view.ids:
                continue
            if field.startswith("p") and term["op"] in {"present", "absent"}:
                if not value or term["op"] == "present" and value == "true":
                    terms.append(dict(term, value=""))
            elif field.startswith("p") and self._view.accepts_literal(field, term["op"], value, self.question):
                terms.append(dict(term))
            elif (field in self.book.outputs and source and selectable(source.result, self.book.outputs[field])
                  and term["op"] == "eq" and value in ("true", "false")):
                terms.append(dict(term))
        return terms

    def _attribute_counts(self, summary, finding, terms):
        """只报本次终点属性筛选的三组计数。补列、上游和规则另有范围，不能借终点条数推算。"""
        node = finding.result
        if finding.selection or not node.post_filters:
            return
        step = node.post_filters[-1]
        if not step.unknown or step.matched != node.keys:
            return
        current = {(t["field"], t["op"], t["value"]) for t in terms}
        if not all((self._id(t.field), t.op, t.value) in current for t in step.where):
            return
        summary["selection"] = dict(matched=len(step.matched), excluded=len(step.excluded), unknown=len(step.unknown))

    def _condition_gap(self, reply: dict, args: dict, reason: str):
        """按字段类型定位最小修正。不回显目录之外的值，也不替模型改查询。"""
        entries = {e["id"]: e for e in self._view["entries"]}
        reply.update(param="where", where=self._conditions(args))
        if reason == "invalid_range":
            # 范围相斥发生在多列合并后。不能一律指向最后一列，更不能回传实际授权范围。
            reply.update(gap="scope_conflict", fields=list(dict.fromkeys(
                t["field"] for t in args["where"]
                if t["op"] == "eq" and t["field"].startswith("p") and t["field"] in entries
            )), candidates=[e["suffixField"] for e in entries.values() if "suffixField" in e])
            return
        for term in args["where"]:
            field, word = term["field"], term["value"]
            column = entries.get(field, {})
            if not column or not field.startswith("p"):
                continue
            if term["op"] == "eq" and word in self._view.enums.get(field, ()):
                # 已声明的选项可能确实没有命中。其他条件仍要逐一核对。
                continue
            is_time = column.get("type") in {"timestamp", "date"}
            if not is_time and (_CLOCK.fullmatch(word) or word in ("today", "now")
                                or _clock_fragment(self.question, word)):
                reply.update(gap="use_time_field", fields=[field], candidates=[
                    i for i, e in entries.items() if e.get("owner") == column.get("owner")
                    and e.get("type") in {"timestamp", "date"}
                ])
                return
            if is_time and reason == "invalid_time":
                reply.update(gap="time_format", fields=[field])
            elif not is_time and word not in self.question:
                reply.update(gap="use_question_value", fields=[field])

    def _part_baselines(self, measured: Measured, parents: ObjectSet, token: str, owner: str) -> list[str]:
        """只建议沿本次分笔到同一明细的发布基准。按实际读取的列权和单位核对，不派发查询。"""
        from .derive_breakdown import _declaration

        parent = measured.definition.definition["measure"]["parent"]
        sets, candidates = self.sets, []
        for name, base in self._view.part_baselines(token, owner).items():
            field = DefinitionRef(*self.book.refs[base])
            try:
                item = _declaration(self.derive.catalog, parents, field)
                spec = item.definition["measure"]
                if (self.book.refs.get(name) is not item.ref or spec["subjectLink"] != parent["link"]
                        or spec["subjectForeignKey"] != parent["foreignKey"]):
                    continue
                plan = plan_set(sets.session, sets._catalog, sets._rows, sets.access, sets.intent, sets.scope,
                                sets.path_policy, sets.value_policy, sets.allow_column,
                                DefinitionRef(*self.book.refs[owner]), (field,), (), linked=True)
            except (QuantityGap, ReadFailure):
                continue
            if any(c.ref == spec["baseline"]["unit"] for c in plan.columns):
                candidates.append(base)
        return list(dict.fromkeys(candidates))

    def _breakdown_error(self, args: dict, reason: str) -> dict:
        """只为本次已核主量指出直接归属。选列可能来自多跳中间层，不能按列归属推荐上游子集。"""
        reply = dict(tool="compare", op="breakdown", status="invalid", gap=feedback_gap(reason), refs=self._refs(args))
        left, right = (self.facts.get(args[k]) for k in ("left", "right"))
        if not left or not isinstance(left.result, Measured) or reason not in {
            "wrong_origin", "wrong_owner", "missing_source", "different_scope", "unknown_ref", "missing_column",
            "missing_baseline",
        }:
            return reply
        measured = left.result
        rule = measured.binding.rule
        edge = rule.parent_owner_link
        token = self.book.ids.get(measured.definition.ref)
        parent = token and self._view.breakdown_parent(token)
        if (not parent or not edge or edge.direction != "forward"
                or self.book.refs.get(token) is not measured.definition.ref
                or self.book.refs.get(parent[0]) is not rule.subject.detail.ref
                or self.book.refs.get(parent[1]) is not edge.target.detail.ref
                or self.book.refs.get(parent[2]) is not edge.link.ref
                or not any(item is measured.definition for item in self.derive.catalog.items)
                or not self.derive.catalog.current(self.sets.session)):
            return reply
        # 参数校验可能早于分解器的重核。签发失效时不能借纠错重新暴露这条归属。
        try:
            self.derive.validate(measured.source)
            measured.current(self.derive)
        except (QuantityGap, ReadFailure):
            return reply
        _, owner, link = parent
        if (not right or not isinstance(right.result, ObjectSet) or right.result.via != edge
                or not right.result.parent or right.result.parent.owner != rule.subject
                or right.result.owner != edge.target):
            gap = reply["gap"] if reason in {"missing_source", "different_scope"} else "wrong_owner"
            reply.update(param="right", owner=owner, candidates=[link], gap=gap)
        elif reason == "different_scope" or set(right.result.parent.keys) != set(measured.source.keys):
            reply.update(param="right", owner=owner, candidates=[link], gap="different_scope")
        elif reason in {"missing_column", "missing_baseline", "wrong_owner", "unknown_ref"}:
            if args["field"] not in ("", "difference"):
                return dict(reply, param="field", gap="missing_input")
            candidates = self._part_baselines(measured, right.result, token, owner)
            if reason == "missing_column" and args["other"] in candidates:
                reply.update(gap="needs_column", fields=[args["other"]])
            elif reason != "unknown_ref":
                reply.update(gap="missing_input")
            reply.update(param="other", owner=owner, candidates=candidates)
        else:
            return reply
        reply["refs"].append(token)
        return reply

    def _error(self, name: str, args: dict, reason: str) -> dict:
        """用字段名和可见的替代编号说明错误，绝不把非法参数、底层异常或授权策略回传。"""
        if name == "compare" and args.get("op") == "breakdown":
            return self._breakdown_error(args, reason)
        issue = feedback_gap(reason)
        reply = dict(tool=name, status="invalid", gap=issue, refs=self._suggest(args))
        if name in {"evaluate", "measure"}:
            expected = "m" if name == "measure" else "f"
            token = args.get("definition", "")
            if issue == "unknown_ref":
                reply.update(param="definition", candidates=sorted(i for i in self._view.ids if i.startswith(expected)))
            elif issue in {"wrong_owner", "missing_source", "incomplete_origin"}:
                reply["param"] = "source"
                owner = next((e["owner"] for e in self._view["entries"] if e["id"] == token and "owner" in e), None)
                if owner:
                    reply["owner"] = owner
        elif name == "read_set":
            if reason == "change_source":
                reply.update(param="source", gap="different_scope")
            elif reason in {"wrong_output", "unknown_output", "invalid_output_condition"}:
                source = self.facts.get(args["source"])
                gap = {"wrong_output": "wrong_owner", "unknown_output": "unknown_ref",
                       "invalid_output_condition": "bad_value"}[reason]
                reply.update(param="where", gap=gap, candidates=[
                    token for token, ref in self.book.outputs.items()
                    if source and token in self._view.ids and selectable(source.result, ref)
                ])
            elif issue == "invalid_items":
                reply["param"] = "items"
            elif issue in {"no_unique_subject", "missing_source"}:
                reply["param"] = "source"
            elif reason == "missing_input":
                reply.update(param="where", gap="needs_anchor", candidates=list(self._starts()))
            elif issue == "bad_value":
                self._condition_gap(reply, args, reason)
            elif issue == "wrong_owner":
                reply["param"] = "select"
            elif issue == "wrong_direction":
                reply["param"] = "via"
            elif issue == "not_found" and self._conditions(args):
                self._condition_gap(reply, args, reason)
        elif name == "compare" and reason == "missing_column":
            reply.update(param="field", gap="needs_column")
        if issue in {"wrong_direction", "wrong_owner", "invalid_items"} and "candidates" not in reply:
            if options := self._origin_candidates(args, issue, reply["refs"]):
                reply["candidates"] = options
        return reply

    def _starts(self) -> tuple[str, ...]:
        """工具可直接起查的类型只给编号，实际授权和分区条件仍然在派发时注入并复核。"""
        ids = []
        for tag, ref in self.book.refs.items():
            if ref.kind != "objectType" or tag not in self._view.ids:
                continue
            policy = self.sets.value_policy if self.sets.scope.snapshot_for(ref.ref) else self.sets.path_policy
            right = policy and policy(self.sets.access, DefinitionRef(*ref))
            if right and right.plant:
                ids.append(tag)
        return tuple(ids)

    def _filters(self, args: dict, selected):
        """函数判断先限定起点。其余属性仍由集合读取按各自的归属层绑定。"""
        filters, outputs = [], []
        for term in args["where"]:
            field, op, value = term["field"], term["op"], term["value"]
            if not field.startswith("o"):
                filters.append(SetFilter(DefinitionRef(*self._ref(field, "property")), op, value,
                                         enum_values=self._view.enums.get(field, ())))
                continue
            if field not in self._view.ids or field not in self.book.outputs:
                raise QuantityGap("unknown_output")
            if op != "eq" or value not in ("true", "false"):
                raise QuantityGap("invalid_output_condition")
            outputs.append((self.book.outputs[field], value == "true"))
        if not outputs:
            return tuple(filters), None
        source = self.facts.get(args["source"])
        if not source or not isinstance(source.result, Evaluated):
            raise QuantityGap("wrong_output")
        return tuple(filters), ResultSelection.apply(source.result, tuple(dict.fromkeys(outputs)), selected)

    async def _read(self, args: dict, handle: str) -> Finding:
        token = args["source"]
        items = args.get("items", [])
        if type(items) is not list or any(type(i) is not str for i in items):
            raise QuantityGap("invalid_items")
        selected, subset = (), False
        anchored = token.startswith(("b", "c"))
        if token.startswith("h"):
            origin = self._fact(token)
            source = origin.original
            if source is None:
                raise QuantityGap("no_unique_subject")
            if isinstance(origin.result, (Measured, Evaluated)):
                try:
                    origin.result.current(self.derive)
                except ReadFailure as exc:
                    raise QuantityGap("stale") from exc
            count = len(origin.result.items) if isinstance(origin.result, Compared) else len(source.rows)
            # 混有共享池或未决归属时只允许明确点选可溯源行。不能悄悄缩成剩余的那几笔。
            if items:
                selected = self._projection.selected(token, items)
            elif count != len(source.rows):
                raise QuantityGap("no_unique_subject")
            subset = origin.subset or bool(selected and len(selected) < count)
            requires = (token,)
        else:
            if items:
                raise QuantityGap("invalid_items")
            if not anchored:
                source = DefinitionRef(*self._ref(token, "objectType"))
            requires = ()
        via = tuple(DefinitionRef(*self._ref(i, "linkType")) for i in args["via"])
        columns = tuple(dict.fromkeys(DefinitionRef(*self._ref(i, "property")) for i in args["select"]))
        terms, selection = self._filters(args, selected)
        root_keys, inherited = None, ()
        if anchored:
            if not self.followup:
                raise QuantityGap("unknown_ref")
            source, via, root_keys, inherited = self.followup.resolve(token, via, terms)
        # None 表示不缩小来源，空元组表示确实没有命中。两者不能共用缓存或退回全范围。
        keys = selection.matched if selection else selected or None
        # b、c 与普通类型可能起于同一处，但固定的键与继承的条件不同，不可共用结果。
        mark = (token if anchored else id(source) if requires else source, keys, via, frozenset(terms))
        if keys is not None and keys != source.keys:
            source = self.sets.subset(source, keys)
            if isinstance(source, str):
                raise QuantityGap(source)
        # 只复用同一签发来源、实键、路线和全部条件下已批准的请求列。筛选或行权用列没有展示资格。
        prior, approved = self._queries.get(mark, (None, frozenset()))
        if prior is not None and (stop := self.sets._source(prior)):
            raise QuantityGap(stop)
        if prior is not None and approved.issuperset(columns):
            reused()
            bound = prior
        elif prior is not None and prior.keys and all(
            c in approved or self.sets._rows.get(c, {}).get("objectType") == prior.owner.name for c in columns
        ) and sum(n.owner == prior.owner for n in chain(prior)[-len(via)-1:]) == 1:
            # 仅补终点列。路径上有重复类型时交原绑定器处理，不能借补列跳过归属核查。
            extra = tuple(c for c in columns if c not in approved)
            bound = await self.sets.read(prior, select=extra)
        else:
            bound = await self.sets.read(source, via, columns, terms, by_owner=True,
                                         keep_empty_origin=selection is not None,
                                         root_keys=root_keys, inherited=inherited)
            approved = frozenset()
            # 集合读取已核路线和列权。起点为空时保留这份名单，不伪造下游读取或无键查全表。
            if selection and not keys and bound in ("no_matches", "unlinked"):
                bound = source
        if isinstance(bound, str):
            raise QuantityGap(bound)
        if selection:
            selection = selection.restrict(origin.original, bound)
            if selection is None:
                raise QuantityGap("wrong_origin")
        self._queries[mark] = bound, approved.union(columns)
        return Finding(handle, bound, requires, columns, subset=subset, selected=selected, selection=selection)

    async def _breakdown(self, handle, left, right, args):
        """模型选择主量、分笔和基准，程序只核实已发布口径认可的对应关系。"""
        from .derive_breakdown import breakdown

        if not isinstance(left.result, Measured) or not right or not isinstance(right.result, ObjectSet):
            raise QuantityGap("wrong_origin")
        if right.subset or right.result.where:
            raise QuantityGap("different_scope")
        if args["field"] not in ("", "difference") or not args["other"]:
            raise QuantityGap("missing_column")
        baseline = DefinitionRef(*self._ref(args["other"], "property"))
        if baseline not in right.columns:
            raise QuantityGap("missing_column")
        result = await breakdown(self.derive, left.result, right.result, baseline)
        if isinstance(result, str):
            raise QuantityGap(result)
        return Finding(handle, right.result, (left.handle, right.handle), right.columns, subset=left.subset,
                       breakdown=result)

    async def _run(self, call: ReadCall, handle: str) -> Finding:
        args = call.arguments
        if call.name == "read_set":
            return await self._read(args, handle)
        if call.name == "compare":
            left = self._fact(args["left"])
            right = self._fact(args["right"]) if args["right"] else None
            if args["op"] == "breakdown":
                return await self._breakdown(handle, left, right, args)
            if args["op"] == "group_total":
                if right or left.kind != "read_set":
                    raise QuantityGap("wrong_owner")
                self.derive.current()
                if stop := self.sets._source(left.result):
                    raise QuantityGap(stop)
                fields = self._column(args["field"], left), self._column(args["other"], left)
                result = verified_total(left, fields, self.facts, self.derive.catalog)
                return Finding(handle, result, (left.handle,), operands=fields, subset=left.subset)
            keys = (left.handle,) + ((right.handle,) if right else ())
            operands = self._column(args["field"], left), self._column(args["other"], right) if right else None
            lhs, rhs = comparison_operands(left, right, operands, self.sets)
            result = self.derive.compare(lhs, operands[0], rhs, operands[1], args["op"])
            if isinstance(result, str):
                raise QuantityGap(result)
            return Finding(handle, result, keys, operands=operands,
                           subset=any(self.facts[k].subset for k in keys),
                           comparison_source=comparison_source(result, lhs, rhs, self.sets))
        ref = self._ref(args["definition"], "query" if call.name == "measure" else "function")
        origin = self._fact(args["source"])
        if not isinstance(origin.result, ObjectSet):
            raise QuantityGap("wrong_owner")
        declared = next((e["owner"] for e in self._view["entries"] if e["id"] == args["definition"]), None)
        if declared not in self.book.refs:
            raise QuantityGap("wrong_owner")
        source = Source.from_set(origin.level(self.book.refs[declared].ref, self.sets))
        if call.name == "measure":
            if self.allow_measure is None or self.allow_measure() is not True:
                raise PermissionError
            item = next((m for m in self.derive.catalog.items if m.ref == ref), None)
            if not item:
                raise QuantityGap("invalid_measure")
            if item.definition["measure"]["subject"] != source.owner.name:
                raise QuantityGap("wrong_origin")
            result = await self.derive.measure(source, item)
        else:
            if self.allow_verdict is None or self.allow_verdict() is not True:
                raise PermissionError
            result = await self.derive.evaluate(source, ref)
        if isinstance(result, str):
            raise QuantityGap(result)
        return Finding(handle, result, (origin.handle,), subset=origin.subset)

    def _ask(self, refs) -> bool:
        """只展示仍可用且有实际区别的候选。不能拿失效引用或相同显示名让人猜。"""
        if self.chosen or len(set(refs)) < 2:
            return False
        options = tuple(DefinitionRef(*self.book.refs[i]) for i in refs
                        if i in self._view.ids and i in self.book.refs)
        self.options = competitors(self.sets, self.book, options,
                                   allow_measure=self.allow_measure, allow_verdict=self.allow_verdict)
        if not self.options:
            return False
        self.done = True
        return True

    def _complete(self, args, mapping) -> bool:
        """模型只决定采用哪些依据。数值、文本和来源从这些原件生成。"""
        requested = tuple(dict.fromkeys(mapping.get(t, t) for t in args["refs"]))
        if not requested or not all(t in self.facts for t in requested):
            return False
        self.requested = requested
        focus = dict.fromkeys(args.get("focus", ()))
        options = args.get("follow_ups", [])
        self.follow_ups, rejected = self._projection.follow_ups(options, {h: self.facts[h] for h in requested}, mapping)
        # 发号时已阻断失败引用，未被选用的试算不能改变另一组原件的覆盖。额度不足仍按部分收尾。
        self._partial = rejected or any(row.get("gap") == "budget" for row in self.feedback)
        if self.follow_ups:
            focus.setdefault("follow_up")
        elif rejected:
            # 旧提议或明确空计划沿用默认建议。点选全无效时，不能退回给所有人建议。
            focus.pop("follow_up", None)
        # 全选可见属性没有区分主次，按普通业务列展示。保留用户关心的判断输出和建议。
        properties = {ref for ref in self._view.ids if ref.startswith("p")}
        if len(properties) > 1 and properties <= focus.keys():
            for ref in properties:
                del focus[ref]
        self.focus = tuple(focus)
        if (not self._final and not self._last_read and missing_total(self.facts, requested, focus)
                and not any(row.get("gap") == "needs_total" for row in self.feedback)):
            # 保留当前选择作保底。此次不关闭循环，也不把重点列猜成某一种计算。
            self.feedback.append(dict(tool="deliver", status="invalid", gap="needs_total", param="refs"))
            return True
        self.done = True
        return True

    @contextmanager
    def _activity(self, name: str):
        """每项最多追加一条反馈。只投影本项状态和缺口，不能把上一条或整份反馈交给观测端。"""
        with observing_tool(self.sets.access, name) as activity:
            before = len(self.feedback)
            yield activity
            if activity is not None:
                if len(self.feedback) > before:
                    row = self.feedback[-1]
                    activity.status, activity.gap = row.get("status"), row.get("gap")
                elif self.done and not self.stop:
                    activity.status = "selected"

    async def accept(self, calls: tuple[ReadCall, ...]) -> None:
        """同批按依赖保序提交。失败的占位不能被后续成功结果冒用，未受影响的操作可以继续。"""
        if self.done:
            return
        # 只有得到工具提议才形成新的轮次边界。退避时重建当前请求，不重复追加上轮反馈。
        if self._issued:
            self._history.append(self._issued)
            self._issued = None
        progress = False
        attempted = False
        names = {call.name for call in calls}
        first_read = self._follow_up_intent is None and "read_set" in names
        decision = bool(names & {"deliver", "clarify"})
        if first_read or decision:
            self._follow_up_intent = False
        # 预想的顺序只在本包有效。失败不占下轮编号，防止后项错误绑定到另一个结果。
        tentative, mapping = self._next, {}
        # 诊断只跟踪同批失败的预占号。成功项重排后的实号和下轮同名引用都不能接续这条因果。
        scope_slots: set[str] = set()
        for call in calls:
            if not self._permitted():
                self.stop, self.done = "not_authorized", True
                return
            name = call.name
            if self._final and (len(calls) != 1 or name not in ("deliver", "clarify")):
                break
            with self._activity(name) as activity:
                if name == "request_follow_up":
                    # 声明不产生事实、结果占位或进展，单独重复声明不能再开启一轮。
                    if first_read and call.arguments == {}:
                        self._follow_up_intent = not decision
                        first_read = False
                        self.feedback.append(dict(tool=name, status="ok"))
                    continue
                if name == "clarify" and len(calls) > 1:
                    # 首次混批给一次纠错机会。换候选不算新尝试，也不占用结果号或阻止同批交付。
                    marker = (name, "mixed_clarify")
                    attempted |= marker not in self._seen
                    self._seen.add(marker)
                    self.feedback.append(dict(tool=name, status="invalid", gap="mixed_clarify"))
                    continue
                args = dict(call.arguments)
                failed_input = False
                for key in ("source", "left", "right"):
                    if args.get(key) in mapping:
                        if activity is not None and args[key] in scope_slots:
                            activity.scope = "dependent"
                        args[key] = mapping[args[key]]
                        failed_input |= not args[key]
                if name in ("deliver", "clarify"):
                    if name == "clarify" and self._ask(args["refs"]):
                        return
                    # 同批失败的操作不占实际号。引用失败槽位仍须改选，其他结果可以带缺口交付。
                    if name == "deliver" and self._complete(args, mapping):
                        return
                    if name == "deliver" and activity is not None and not scope_slots.isdisjoint(args["refs"]):
                        activity.scope = "dependent"
                    self.feedback.append(dict(tool=name, status="invalid", gap="missing_source"))
                    continue
                marker = (name, repr(sorted(args.items())))
                attempted |= marker not in self._seen
                self._seen.add(marker)
                if name == "inspect":
                    requested = set(args["refs"])
                    if not requested or not requested <= self._view.ids:
                        self.feedback.append(dict(tool=name, status="invalid", gap="unknown_ref", param="refs"))
                        continue
                    progress |= bool(requested - self._inspect)
                    self._inspect.update(requested)
                    self.feedback.append(dict(tool=name, status="ok", refs=list(dict.fromkeys(args["refs"]))))
                    continue
                handle = f"h{self._next}"
                slot = f"h{tentative}"
                tentative += 1
                mapping[slot] = ""
                try:
                    if failed_input:
                        # 右侧引用失效也不是省略右侧。不能命中单侧试算的缓存。
                        raise QuantityGap("missing_source")
                    previous = self._cache.get(marker)
                    if previous:
                        reused()
                        finding = replace(previous, handle=handle)
                    else:
                        finding = await self._run(ReadCall(name, args), handle)
                        self._cache[marker] = finding
                        progress = True
                    origins = finding.origins(self.sets) if name == "read_set" else ()
                    self.facts[handle] = finding
                    self._pending_origins.update((f.handle, f) for f in origins)
                    refs = self._refs(args)
                    if finding.subject:
                        refs.append(self.book.ids[finding.subject])
                    summary = self._projection.summary(finding, self._view, list(dict.fromkeys(refs)), origins=origins)
                    if finding.subject:
                        summary["owner"] = self.book.ids[finding.subject]
                    if name == "read_set":
                        summary["fields"] = list(dict.fromkeys(args["select"]))
                        if terms := self._conditions(args):
                            summary["where"] = terms
                            self._attribute_counts(summary, finding, terms)
                            # 保留真实空集。仅在查空后指出可疑的钟点错列，不据此阻断可能合法的名称搜索。
                            if summary["status"] == "empty":
                                self._condition_gap(summary, args, "no_matches")
                    if name == "compare":
                        summary["op"] = args["op"]
                    self.feedback.append(summary)
                    mapping[slot] = handle
                    self._next += 1
                except QuantityGap as exc:
                    reason = str(exc)
                    if reason in {"not_authorized", "denied", "stale", "scope_mismatch", "missing_scope", "invalidated"}:
                        self.done, self.stop = True, "not_authorized"
                        return
                    self.feedback.append(self._error(name, args, reason))
                    if activity is not None and activity.scope:
                        scope_slots.add(slot)
                except PermissionError:
                    self.done, self.stop = True, "not_authorized"
                    return
        self.done = self._final or names <= {"request_follow_up"} or not (attempted or progress) and self._last_empty
        self._last_empty = not progress

    def finish(self, goal_id: str, resumed: bool, stop_reason: str | None = None):
        """不因后续操作失败丢掉已经成立的依据。没有完成交付选择时明确为部分回答。"""
        from .interactive_review import InteractiveReport

        if self.stop or not self._permitted():
            return self.stop or "not_authorized"
        selected = self.requested or tuple(h for h, f in self.facts.items() if not f.origin)
        if not selected:
            return "missing_input" if self.options else "unresolved_type"
        facts = relied_on(self.facts, selected)
        focus = self.focus
        if self._follow_up_intent and not self.requested and not self.done and stop_reason in ("budget", "output_limit"):
            # 只在提前收尾时收起中间输入。依赖仍保留作依据，已算出的判断、分解和独立集合照常交付。
            consumed = {ref for fact in facts for ref in fact.requires}
            selected = tuple(h for h in selected if h not in consumed or self.facts[h].kind != "read_set")
            focus = ("follow_up",)
        return InteractiveReport.issue(
            self.sets, self.derive.catalog, facts, selected, focus,
            self.book, goal_id, resumed, partial=not self.requested or self._partial, follow_ups=self.follow_ups,
            disclosed=self._history[-1][1] if self._history else None,
        )
