"""在原访问内摘取核准事实。每次打开快照或单项依据都重核原件，只展示本次获准的字段。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from secrets import token_urlsafe

from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import EventReviewCutoff, event_instant

from .adaptive_reads import PropertyResult
from .event_delivery import DeliveryAccess
from .filtered_property import LinkedReview
from .property_evidence import PropertyEvidence
from .quantity_presentation import number


type PropertyReview = Callable[[DeliveryAccess, PropertyEvidence], PropertyEvidence | LinkedReview | None]

_CHANGED = "暂时无法复核这项依据，已隐藏原结论。"
_BUDGET = {"limit", "expansion_limit", "budget", "model_budget", "over_budget"}


def _gap(reason: str, *, bound: bool = False, proof: PropertyEvidence | None = None) -> str:
    """只把已知缺口翻译给用户。平台诊断、未核原文或模型输出都不能进入快照。"""
    if reason == "expansion_limit":
        return "这次涉及的对象和规则较多，还没开始查记录。请先问其中一项。"
    if reason in _BUDGET:
        return "本次核对额度不足，已停止查询。"
    if reason == "budget_unknown":
        return "暂时无法确认可用额度，已停止核对。"
    if reason in ("no_selector", "no_choice"):
        return "无法确定多项查询的核对顺序，请分开提问。"
    if reason == "unknown_watermark":
        return "记录覆盖时间未知，无法核实该属性。"
    if reason == "lagging":
        return "记录未及时更新，无法确认是否覆盖所问时点。"
    if reason == "pending_update":
        return "记录更新尚未完成，无法确认是否覆盖所问时点。"
    if reason in ("early_watermark", "late_watermark"):
        # 只引用实际触发缺口的页。含页信息的缺口和已核事实一样，查看时必须先复核原件。
        early = reason == "early_watermark"
        direction = "早于" if early else "晚于"
        for page in proof.sources if proof else ():
            through = event_instant(page.covered_through)
            if through and (through < page.observed_at if early else through > page.observed_at):
                return (f"数据截至 {page.covered_through}，"
                        f"{direction}所问时点 {page.observed_at.isoformat()}，无法核实该属性。")
        return f"记录覆盖时间{direction}所问时点，无法核实该属性。"
    if reason in ("unresolved", "partial_scope"):
        return "当前可见范围不足，无法判断是否有这条记录。"
    if reason == "not_found":
        return "未找到与所给标识相符的记录，请核对标识。"
    if reason == "no_match":
        return "没能确定要查的是哪类记录或哪项内容。"
    if reason == "unresolved_type":
        return "没能把问题对应到可核实的记录或业务口径。"
    if reason == "unsupported":
        return "这次没找到适用的查询方式。"
    if reason == "clarify":
        # 同名的多项和只匹配部分名称的单项都需要澄清，不能从原因推断候选数量。
        return "找到了相关名称。请说明要核对哪类记录或哪项内容。"
    if reason == "no_filter":
        return "现有条件无法保证查全，请补充一个可用于筛选的明确条件。"
    if reason == "invalid_clock":
        return "无法确定业务日期或准确时刻，请明确日期和钟点。"
    if reason in ("invalid_scope", "invalid_range", "invalid_day", "invalid_zone", "invalid_time"):
        return "暂时无法核实本次可查询的范围和观察时点。"
    if reason == "unscoped":
        return "这项查询无法限定在当前应用批准的范围内，已停止读取。"
    if reason == "scope_mismatch":
        return "返回记录的范围与获准查询的范围不一致，无法确定是否只匹配一笔。"
    if reason == "filter_conditions":
        return "没能确定如何筛选记录。请说明哪些记录应当保留。"
    if reason == "multiple_matches":
        return "有多笔记录符合条件，请补充能区分它们的条件。"
    if reason == "origin_changed":
        return "按原条件无法再次核实起点记录，已停止查询。"
    if reason == "missing_link_key":
        return "起点记录缺少指向关联记录的标识，无法确定所问属性。"
    if reason == "unlinked":
        return "没有可核实的关联记录，暂时无法得出结论。"
    if reason == "multiple_targets":
        return "关联结果不止一笔，请补充能区分它们的条件。"
    if reason == "no_matches":
        return "未找到同时符合这些条件的记录。"
    if reason == "uncertain_match":
        return "部分条件值无法核实，请补充其他能区分记录的属性。"
    if reason == "uncertain_measure":
        return "部分记录的数值或单位无法核实。请补充其他属性，或直接按记录中的计量单位筛选。"
    if reason == "measure_conditions":
        return "这次没能按所给条件核算。可以说明哪些记录应计入。"
    if reason == "snapshot_required":
        return "这次查询还不能同时核实各来源的快照时间，暂时无法给出结果。"
    if reason == "path_scope":
        return "还不能确定哪些记录在本业务日内实际发生，暂时无法核对变化。"
    if reason == "path_incomplete":
        return "部分记录的来源、可见范围或关联依据不完整，暂时无法核对变化。"
    if reason == "path_ambiguous":
        return "没能确定比较方式。请说明要比较哪两项，或以哪个时刻为准。"
    if reason == "path_conditions":
        return "部分条件还无法核实，请写明按什么事件、范围和关联核对变化。"
    if reason == "invalid_proposal":
        return "没能确定要查哪些记录或按什么关系核对。"
    if reason == "values_incomplete":
        return "部分记录的范围、覆盖时点或原值尚未核实，暂时无法列出完整结果。"
    if reason == "values_link":
        return "还有记录无法核实唯一的关联对象，暂时无法确定哪些记录符合条件。"
    if reason == "values_distinction":
        return "现有可见字段不足以区分每笔记录，暂时无法逐笔列出。"
    if reason == "measure_ambiguity":
        return "核算口径或范围有多个解释。请说明要算哪一项、哪些记录应计入。"
    if reason == "batch_scope":
        return "无法确定这批记录的业务日、分区或截止时刻，已停止核算。"
    if reason == "batch_identifier":
        return "在本次分区和业务日内无法唯一核实这个短号，请补充完整编号。"
    if reason == "batch_link":
        return "有记录缺少可核实的关联，无法确定哪些记录符合全部条件。"
    if reason == "batch_incomplete":
        return "这批记录的范围或来源不完整，无法确认哪些记录可以计入。"
    if reason == "measure_watermark":
        return "部分记录的覆盖时间与观察时点不符，暂不能核实合计。"
    if reason == "wrong_origin":
        return "无法核实每笔记录的归属，暂不能给出合计。"
    if reason == "measure_incomplete":
        return "核算口径或关联记录的依据不完整，暂不能核实合计。"
    if reason == "workspace_ambiguity":
        # 这里和比较方式的歧义都可能来自未通过核对的提议，不能据此断言有多个候选。
        return "没能确定本次核对应以什么为准。"
    if reason == "workspace_conditions":
        return "没能确定各项条件分别适用于哪些记录。"
    if reason in ("workspace_definitions", "invalid_field", "missing_key", "invalid_link"):
        return "当前定义不足以核实所问属性或规则。"
    if reason == "missing_unit":
        return "无法核实这笔记录的计量单位，暂不能给出数量。"
    if reason == "unit_conflict":
        return "记录的计量单位与所问单位不一致，无法按该单位给出数量。"
    if reason == "missing_scope":
        return "缺少可信的业务日期或厂区范围，暂时无法按编号核对这条规则。"
    if reason == "origin_ambiguous":
        return "这个编号可以指向多类对象，请说明指的是哪一类。"
    if reason == "origin_references":
        return "原问中有多个编号，请说明要核实哪一个。"
    if reason == "origin_relation":
        return "还不能确定该编号关联哪种记录，请说明要按哪种关联核实。"
    if reason == "origin_identifier":
        return "暂时无法按本次业务日和厂区核实这个编号，请说明它对应的对象类型。"
    if reason == "filter_clock":
        return "请说明用哪个时间字段来筛选当天的记录。"
    if reason == "filter_target":
        return "还不能确定筛选后要列出的关联对象。请写明对象全称和它与判断记录的关系。"
    if reason == "filter_limit":
        return "范围内超过 50 条记录，一次最多核实 50 条。请缩小范围。"
    if reason == "filter_budget":
        return "未能读完全部记录，无法核实整组结果。请缩小范围。"
    if reason == "verdict_conditions":
        return "还不能把原问中的编号和条件对应到同一项判断，请说明哪些条件适用于哪个对象。"
    if reason == "verdict_conflict":
        return "有多项判断或口径与原问相符，请说明要核实哪一项。"
    if reason == "verdict_unmatched":
        return "所问含义与当前规则给出的判断不一致，暂不能按这条规则作答。"
    if reason == "rule_unavailable":
        return "无法核实该编号适用的规则和关联记录。"
    if reason == "verdict_unavailable":
        return "当前无法读取或执行这项规则，暂不能判断。"
    if reason == "verdict_unsupported":
        return "暂时无法核实这项规则的适用时间、输入或比较方式。"
    if reason == "verdict_watermark":
        return "无法确认记录已覆盖所问时点，暂不能判断。"
    if reason == "missing_input":
        return "缺少规则所需的时间或核实结果，暂不能判断。"
    if reason == "missing_actual":
        return "缺少可核实的实际发生时刻，暂不能判断。"
    if reason == "future_actual":
        return "实际发生时刻晚于观察时点，不能据此判断当时的情况。"
    if reason == "verdict_mismatch":
        return "规则返回的判断与输入或比较条件不一致，暂不能确认。"
    if reason == "verdict_incomplete":
        return "规则或记录的依据不完整，暂不能确认这项判断。"
    if reason == "unknown_null":
        return "缺少可用于比较的实际时刻，无法判断是否在窗口内。"
    if reason == "declined":
        return "未采用建议的口径，没有查询业务记录。你可以重新说明想核实的内容。"
    if reason == "read_declined":
        return "未采用这些口径，已停止后续核对。"
    if reason == "meaning_changed":
        return "原来确认的口径或范围已无法核实，请重新说明要查的对象和判断依据。"
    if reason == "confirmation_required":
        return "改写后的查询范围或口径仍需确认。本次已结束，没有读取业务记录。"
    if reason == "restate_changed":
        return "无法沿用原任务的查询范围和时点，已停止核实。"
    if reason in ("contract", "data_issue", "incomplete"):
        return "返回记录不完整或不一致，无法核实所问属性。"
    if reason in ("not_authorized", "forbidden", "unauthenticated"):
        return "当前许可不足，无法继续核对。"
    if reason == "read_model_error":
        return "未能继续选择查询或整理结果，本次核对已停止。"
    if reason == "model_error":
        # 提议阶段尚未查记录。选路阶段可能已查到其他目标，甚至已找到本项的关联起点。
        if bound:
            return "未能确定下一步查询，这项结果尚未核实。"
        return "理解问题时中断，尚未查询业务记录。"
    if reason == "unavailable":
        return "当前无法使用所需的查询服务。"
    if reason in ("stale", "invalidated"):
        return "本次查询的访问已失效，无法继续核实。"
    # 未知原因不能说明执行到哪一步，也不能据此要求用户补填信息。
    return "这项结果未能核实。"


def _reason(reasons: set[str]) -> str:
    """只在每一项都核实后宣布全部完成。预算耗尽不能被前一项的缺口掩盖。"""
    if not reasons:
        return "delivered"
    if reasons & (_BUDGET | {"filter_budget", "filter_limit"}):
        return "budget_exhausted"
    if reasons & {"not_authorized", "forbidden", "unauthenticated"}:
        return "rejected"
    if reasons & {"unavailable", "stale", "contract", "invalidated", "model_error", "read_model_error", "budget_unknown"}:
        return "failed"
    return "insufficient_evidence"


def _value(value: str | int | bool | None) -> str:
    """原值不做数值转换。空串、空白、明确为空与未读到该列需分别说明。"""
    if value is None:
        return "无"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is str and not value.strip():
        return "留空" if not value else "仅有空白"
    return str(value)


def _answer_value(proof: PropertyEvidence) -> str:
    """单笔正文只精简核过计量声明的定点数。编号、无单位的值和依据仍用原字形。"""
    # 单位来源只给已核准的数值列签发，平台也已核对定点字形，无需转成浮点数。
    if proof.unit_source and proof.unit and type(proof.value) is str:
        return number(proof.value)
    return _value(proof.value)


@dataclass(frozen=True, repr=False)
class _Item:
    """每个目标独立保留来源。公开引用由运行服务分配，不暴露请求号或回执。"""

    goal: str
    label: str
    gap: str | None
    proof: PropertyEvidence | None = None
    claim: str | None = None
    refs: tuple[str, ...] = ()

    def checked(self, access: DeliveryAccess, review: PropertyReview) -> bool:
        """委托只收到副本，原登记始终留在服务内。逐字段核对类型、时间、范围和各页依据。"""
        if self.proof is None:
            return False
        copy = deepcopy(self.proof)
        try:
            answer = review(access, copy)
            if self.proof.linked:
                # 两组均须由本次查看重核。旧委托返回底稿副本或沿用另一次查看的结果都不放行。
                return type(answer) is LinkedReview and answer.proof is copy and same_record(self.proof, copy)
            # 仅核对原值的旧回调会原样沿用旧单位或整组依据，不能证明单位与唯一性仍有效。
            return (
                answer is not copy and answer is not self.proof and same_record(self.proof, answer)
                and (copy.unit_source is None or answer.unit_source is not copy.unit_source)
                and (copy.filtered is None or answer.filtered is not copy.filtered)
            )
        except Exception:
            return False

    def _business_day(self) -> str | None:
        """只有按业务日落实的时刻条件才补日期。其他时区仍须明示，避免当作北京时间。"""
        basis = self.proof.filtered
        if not basis or not basis.day:
            return None
        return basis.day if basis.zone == "Asia/Shanghai" else f"{basis.day}（{basis.zone}）"

    def scope(self) -> str:
        """只列本次实际筛选条件。分区限定起点，不代表关联对象也有相同的行权。"""
        if not self.proof or not (basis := self.proof.filtered):
            return ""
        conditions = []
        if day := self._business_day():
            conditions.append(f"业务日 {day}")
        if basis.plant:
            conditions.append(f"厂区 {basis.plant}")
        subject = f"{self.proof.linked.subject}的" if self.proof.linked else ""
        return f"{subject}{'，'.join(conditions)}。" if conditions else ""

    def detail(self, checked: bool, as_of: str) -> dict | None:
        """按本项结论的观察时点说明逐页覆盖。只有真实命中页才能显示属性值。"""
        if not checked:
            if self.proof.filtered:
                return None
            return {"claimId": self.claim, "items": [{"ref": ref, "state": "unverifiable"} for ref in self.refs]}
        basis, link = self.proof.filtered, self.proof.linked
        observed = event_instant(as_of)
        # 完整核对仍保留每份原件及其引用。未命中的部分只说明本身，不能否定其他来源。
        items = []
        for ref, source in zip(self.refs, self.proof.sources, strict=True):
            target = link is not None and source.object_type != self.proof.sources[0].object_type
            fields = []
            coverage = f"数据截至 {source.covered_through}。"
            if not source.matched:
                coverage += "这部分记录中没有符合条件的对象。"
            if source.key is not None:
                fields.append({"name": "记录标识", "value": str(source.key)})
            # 只有观察时点与本项结论不同时才另列。截止时点与属性原值均保留原始精度。
            same = observed is not None and source.observed_at == observed
            if not same:
                fields.append({"name": "观察时点", "value": source.observed_at.isoformat()})
            if basis and source.matched and not target:
                if basis.plant:
                    fields.append({"name": "厂区", "value": basis.plant})
                if day := self._business_day():
                    fields.append({"name": "业务日", "value": day})
                for term in basis.conditions:
                    fields.append({"name": f"筛选条件 · {term.label}", "value": term.original})
                    if term.unit_source:
                        origin = "同行属性" if term.unit_source.unit_property else "属性定义中的固定单位"
                        fields.append({"name": f"{term.label}的单位来源", "value": origin})
            if target and source.matched:
                fields.extend((
                    {"name": "关联关系", "value": link.label},
                    {"name": "关联方向", "value": f"{link.subject} {link.start_key} → {link.target} {link.target_key}"},
                ))
            if source.matched and (not link or target):
                fields.append({"name": "属性原值", "value": _value(self.proof.value)})
                if unit := self.proof.unit_source:
                    fields.append({"name": "计量单位", "value": self.proof.unit})
                    fields.append({"name": "单位来源", "value": "同行属性" if unit.unit_property else "属性定义中的固定单位"})
            label = self.label
            if link:
                label = link.target if target else link.subject
            # 按键查询的标题已含原问标识。按条件定位时，只有命中页可附上已核准的业务键。
            if basis and source.matched and source.key is not None:
                label = f"{label} · {source.key}"
            items.append({
                "ref": ref, "state": "verified", "label": label, "values": fields,
                "coverage": coverage,
            })
        formula = "直接读取原值"
        if link:
            formula = f"符合条件的{link.subject}只有一笔，通过“{link.label}”找到对应的{link.target}。"
        return {"claimId": self.claim, "items": items, "formula": formula, "limitations": []}


@dataclass(frozen=True, repr=False)
class PropertyReport:
    """单次访问内签发的独立底稿。不保存连接、许可回调、图状态或模型内容。"""

    access: DeliveryAccess
    reason: str
    as_of: str = ""
    items: tuple[_Item, ...] = ()
    rewritten: bool = False

    def revised(self, goal: str) -> PropertyReport:
        """改写后的首个目标沿用待答编号。新增的并列目标仍各有独立编号和依据。"""
        items = self.items
        if items:
            items = (replace(items[0], goal=goal), *items[1:])
        return replace(self, items=items, rewritten=True)

    @classmethod
    def gap(cls, access: DeliveryAccess, as_of: str, reason: str, *, goal_id: str | None = None) -> PropertyReport:
        """未形成可交付事实时，只保留用户可以理解的缺口，不登记候选、原话或技术细节。"""
        item = _Item(goal_id or token_urlsafe(16), "", _gap(reason))
        return cls(access, _reason({reason}), as_of, (item,))

    @classmethod
    def capture(
        cls, access: DeliveryAccess, as_of: str, cutoff: EventReviewCutoff | None, result: PropertyResult,
    ) -> PropertyReport:
        """离开访问前提取仍获准的目标。无已核目标时只登记通用缺口，不能签发待答。"""
        findings = result.current()
        if not findings:
            if result.status == "answered" or result.reason == "verified":
                raise ValueError("已签发的目标不再有效")
            # 选路中止时可能同时失去访问，已签发的部分结果也可能随后失效。两者均不能断言尚未读取。
            if result.reason == "model_error" and (result.status == "stale" or result._issued is not None):
                return cls.gap(access, as_of, "stale")
            # 没有进入对象读取的 unresolved 指原词未定位，不能误称可见范围不足。
            return cls.gap(access, as_of, "no_match" if result.reason == "unresolved" else result.reason)
        items, gaps = [], set()
        observed = event_instant(as_of)
        for finding in findings:
            goal = token_urlsafe(16)
            proof = result.evidence(finding.ref)
            if proof and (
                proof.reason != finding.reason or not same_record(proof.value, finding.value) or proof.unit != finding.unit
                or any(
                    not same_record(page.observed_at, observed) or not same_record(page.review_cutoff, cutoff)
                    for page in proof.sources
                )
            ):
                raise ValueError("目标与来源不一致")
            if finding.status == "gap":
                gaps.add(finding.reason)
                # 单位缺失时没有可交付的原值或行信息，仅保留公开缺口。
                evidence = deepcopy(proof) if proof and proof.sources and proof.reason != "missing_unit" else None
                items.append(_Item(goal, finding.label, _gap(finding.reason, bound=True, proof=evidence), evidence))
                continue
            if (
                not proof or proof.reason not in ("verified", "null")
                or sum(p.matched for p in proof.sources) != (2 if proof.linked else 1)
            ):
                raise ValueError("缺少唯一命中页")
            refs = tuple(token_urlsafe(16) for _ in proof.sources)
            items.append(_Item(goal, finding.label, None, deepcopy(proof), token_urlsafe(16), refs))
        if not result.current():
            raise ValueError("本次访问已失效")
        return cls(access, _reason(gaps), as_of, tuple(items))

    def read(
        self, access: DeliveryAccess, ref: dict, reason: str, claim: str | None, review: PropertyReview,
        current: Callable[[], bool],
    ) -> dict | None:
        """直接详情只复核所选结论。快照逐项撤下失效来源，独立成立的其他结论保留。"""
        # 只有改写后重新取得的底稿能在新位置交付。旧确认的公开缺口不含属性原件。
        expected = (2, 5) if self.rewritten else (1, 2)
        gap = (
            not self.rewritten and ref["version"] == 2 and ref["lastEventId"] in (4, 5)
            and all(item.gap and item.proof is None for item in self.items)
        )
        if self.access != access or not ((ref["version"], ref["lastEventId"]) == expected or gap) or reason != self.reason:
            return None
        goals, claims = [], []
        for item in self.items:
            if claim is not None and item.claim != claim:
                continue
            if not current():
                return None
            checked = item.checked(access, review)
            if not current():
                return None
            if claim is not None:
                return item.detail(checked, self.as_of)
            goal = {"goalId": item.goal, "kind": "fact", "coverage": "unknown"}
            if item.proof and not checked:
                goal["gap"] = _CHANGED
                if reason == "delivered":
                    reason = "insufficient_evidence"
            elif item.gap:
                goal["gap"] = f"{item.label}：{item.gap}{item.scope()}" if item.label else item.gap
            else:
                goal["coverage"] = "complete"
                suffix = f" {item.proof.unit}" if item.proof.value is not None and item.proof.unit else ""
                if item.proof.value is None:
                    value = "未填写"
                elif isinstance(item.proof.value, str) and not item.proof.value.strip():
                    value = _value(item.proof.value)
                else:
                    value = f"为{_answer_value(item.proof)}{suffix}"
                text = f"{item.label}{value}。{item.scope()}"
                claims.append({
                    "goalId": item.goal, "kind": "fact", "claimId": item.claim, "text": text,
                    "asOf": self.as_of, "evidenceRefs": list(item.refs),
                })
            goals.append(goal)
        if claim is not None or not current():
            return None
        return {**ref, "readOnly": True, "endReason": reason, "goals": goals, "claims": claims}
