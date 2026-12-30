"""查看单键判断时先重核当前可见的规则及依赖，再凭原回执重读历史结果。"""

import asyncio
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from secrets import token_urlsafe
from zoneinfo import ZoneInfo

from ontology_agent.adapters.platform import (
    ReadAccess, get_definitions, get_rule, list_definitions, reread_query, reread_verdict,
)
from ontology_agent.agent.delivery import same_record
from ontology_agent.domain.event_window import event_instant

from .bound_verdict import Background, approved
from .event_delivery import DeliveryAccess
from .historical_review import HistoricalReview
from .verdict import VerdictProof

type VerdictVisit = Callable[[DeliveryAccess], AbstractAsyncContextManager[ReadAccess]]


def _judgment(origin: str, title: str, answer: str) -> str:
    """只转换简单存在问句。“有效”中的“有”不表示存在，否定、复合及条件式也沿用原标签。"""
    match = re.fullmatch(r"是否有(?!效)([\u4e00-\u9fff]{2,})", title)
    if match and not re.search(r"[不否无没未非或且与及和并但有均都全若则除才]|同时|如果|至少|超过|少于", match[1]):
        verb = "有" if answer == "是" else "没有"
        return f"{origin} {verb}{match[1]}。"
    return f"{origin}，{title}：{answer}。"


def _comparison(proof: VerdictProof) -> tuple[str, str]:
    """分开列出实际先后和判断为真的条件。比较为假不等于当事人违反了要求。"""
    rule = proof.policy.rule
    inputs = proof.original.body["items"][0]["inputs"]
    props = {d.ref.ref: d.definition for d in proof.definitions if d.ref.kind == "property"}

    def name(key):
        if key == rule["appliesAt"]:
            return "观察时点"
        return props[rule["inputs"][key]["source"]["property"]]["name"]

    relations = {"lt": "早于", "le": "不晚于", "eq": "等于"}
    facts, conditions = [], []
    for left, right, op in proof.comparisons:
        a, b = (event_instant(inputs[key]["value"]) for key in (left, right))
        x, y = name(left), name(right)
        actual = f"{x}与{y}相同" if a == b else f"{x}{'早于' if a < b else '晚于'}{y}"
        facts.append(f"{actual}。")
        # 已核输出只接受单项比较或合取。同一时刻遇到严格边界和含端点边界，结论可能不同。
        conditions.append(f"{x}{relations[op]}{y}")
    return "".join(facts), "，且".join(conditions)


@dataclass(frozen=True, repr=False)
class VerdictReport:
    """单进程工作台登记的独立判断。对外只使用本次任务签发的引用。"""

    access: DeliveryAccess
    proof: VerdictProof
    reason: str = field(default="delivered", init=False)
    goal: str = field(default_factory=lambda: token_urlsafe(16))
    claim: str = field(default_factory=lambda: token_urlsafe(16))
    ref: str = field(default_factory=lambda: token_urlsafe(16))
    revised: bool = False
    lookup_ref: str = field(default_factory=lambda: token_urlsafe(16))
    linked_ref: str = field(default_factory=lambda: token_urlsafe(16))

    async def _definitions(self, visit: VerdictVisit, current: Callable[[], bool]) -> bool:
        """同名、同版也要核对内容。新访问只能读取定义，不能用再算一次代替历史回执。"""
        proof, owner = self.proof, self.access.owner
        async with visit(self.access) as access:
            if (
                not current() or access._application != owner.application or access._ontology != owner.ontology
                or access.directory_id is not None or dict(access.catalog).get("call_function") != proof.signature
            ):
                return False
            directory = await list_definitions(access, max_bytes=proof.max_bytes)
            if (
                directory.stop or not current() or directory.release != proof.original.body["release"]
                or directory.time_zone != proof.zone
            ):
                return False
            expected = {d.ref: d for d in proof.definitions}
            refs = []
            for ref, row in zip(directory.refs, directory.items, strict=True):
                if ref in expected:
                    doc = expected[ref].definition
                    if not same_record(row, {k: v for k, v in doc.items() if k != "description" or k in row}):
                        return False
                    refs.append(ref)
            if len(refs) != len(expected):
                return False
            result = await get_definitions(access, refs, max_definitions=len(expected))
            if result.stop or not current():
                return False
            details = {d.ref: d for d in result.items}
            if details.keys() != expected.keys() or any(
                not same_record(item.definition, expected[ref].definition)
                or set(item.requires) != set(expected[ref].requires) for ref, item in details.items()
            ):
                return False
            policy = await get_rule(access, details[proof.policy.function.ref])
            return (
                not policy.stop and current() and access.stop is None and access.release == directory.release
                and same_record(policy.rule, proof.policy.rule)
            )
        return False

    def _checked(self, visit: VerdictVisit, history: HistoricalReview, current: Callable[[], bool]) -> bool:
        """在 HTTP 读取工作线程中领取两份当前委托，任何一份失效都撤下整项结论。"""
        original = self.proof.original
        groups = self.proof.chain.groups() if self.proof.chain else ()
        remaining = history.max_requests
        try:
            if type(remaining) is not int or remaining < 2 + sum(len(group.pages) + 1 for group in groups):
                return False
            if not current() or not asyncio.run(self._definitions(visit, current)) or not current():
                return False
            with history.delegate(self.access) as token:
                if not current() or type(token) is not str or not token:
                    return False
                # 只读原回执。前一组的末页失效也不得继续，函数不能另起一份预算。
                for i, group in enumerate(groups):
                    cost = len(group.pages) + 1
                    result = reread_query(
                        group, linked=i == 1, application=self.access.owner.application, url=history.url, token=token,
                        max_requests=cost, max_bytes=history.max_bytes, timeout=history.timeout,
                    )
                    if (
                        result.stop or result.requests != cost or result.request_ids != group.request_ids
                        or not same_record(result.row_scope, group.pages[-1].row_scope) or not current()
                    ):
                        return False
                    remaining -= cost
                result = reread_verdict(
                    original, application=self.access.owner.application, url=history.url, token=token,
                    max_requests=remaining, max_bytes=history.max_bytes, timeout=history.timeout,
                )
            return (
                result.stop is None and result.requests == 2 and result.request_ids == original.request_ids
                and same_record(result.row_scope, tuple(original.body["rowScope"])) and current()
            )
        except Exception:
            return False

    def _coverage(self) -> str:
        """两种判断均核过原函数回执。只在水位与本项观察时点完全相同时省去重复报时。"""
        through = self.proof.original.body["freshness"][0]["coveredThrough"]
        observed = event_instant(self.proof.as_of)
        if observed is not None and event_instant(through) == observed:
            return "记录已覆盖至观察时点。"
        return f"记录覆盖至 {through}。"

    def read(
        self, access: DeliveryAccess, ref: dict, claim: str | None, visit: VerdictVisit,
        history: HistoricalReview, current: Callable[[], bool], *, background: Background | None = None,
    ) -> dict | None:
        """快照与直接详情分别重核。失效时不透露原名称、结果、输入和引用。"""
        if (
            self.access != access or (ref["version"], ref["lastEventId"]) != ((2, 5) if self.revised else (1, 2))
            or claim is not None and claim != self.claim
        ):
            return None
        checked = self._checked(visit, history, current)
        if not current():
            return None
        goal = {"goalId": self.goal, "kind": "fact", "coverage": "unknown"}
        if not checked:
            if claim is not None:
                return None
            goal["gap"] = "暂时无法复核原规则或记录，已隐藏原判断。"
            return {**ref, "readOnly": True, "endReason": "insufficient_evidence", "goals": [goal], "claims": []}

        proof = self.proof
        if proof.chain:
            return self._bound(ref, goal, claim, background, current)
        verdict = proof.verdict
        owner = proof.owner.detail.definition["name"]
        key = proof.owner.primary_key.definition["name"]
        rule = proof.policy.function.definition["name"]
        label = f"{owner}（{key} {proof.key}）的{rule}"
        answer = "是" if verdict.value else "否"
        if claim is None:
            goal["coverage"] = "complete"
            statement = {
                "goalId": self.goal, "kind": "fact", "claimId": self.claim, "asOf": proof.as_of,
                "text": f"{label}：{answer}。", "evidenceRefs": [self.ref],
            }
            return {**ref, "readOnly": True, "endReason": self.reason, "goals": [goal], "claims": [statement]}

        # asOf 就是规则的观察参数。实际参与比较的业务输入保留原名和原值，即使与参数同刻。
        formula, condition = _comparison(proof)
        values = [(key, str(proof.key)), *verdict.facts, ("判断为“是”的条件", condition), (rule, answer)]
        source = {
            "ref": self.ref, "state": "verified", "label": label,
            "coverage": self._coverage(),
            "values": [{"name": name, "value": value} for name, value in values],
        }
        return {"claimId": claim, "items": [source], "formula": formula, "limitations": []}

    def _bound(
        self, ref: dict, goal: dict, claim: str | None,
        background: Background | None, current: Callable[[], bool],
    ) -> dict | None:
        """按业务顺序展示范围、可选关联和判断。背景列与比较事实分开，每次查看重新核显示权。"""
        proof = self.proof
        chain, verdict = proof.chain, proof.verdict
        title = proof.policy.rule["outputs"][proof.output]["label"]
        answer = "是" if verdict.value else "否"
        owner = proof.owner.detail.definition["name"]
        origin = f"{chain.start} {chain.word}"
        extras = [v for v in chain.background if approved(background, self.access, v.ref, v.role, "display")]
        if not current():
            return None
        if claim is None:
            # 仅将已参与复算的时刻写作判断依据。背景不能代替实际输入。
            def clock(raw: str) -> str:
                local = event_instant(raw).astimezone(ZoneInfo(proof.zone))
                value = local.time().isoformat(timespec="auto" if local.second or local.microsecond else "minutes")
                return value if local.date().isoformat() == chain.day else f"{local.date()} {value}"

            facts = "，".join(f"{name} {clock(value)}" for name, value in verdict.facts)
            zone = "" if proof.zone == "Asia/Shanghai" else f"（{proof.zone}）"
            # 观察时点另由 asOf 展示。与它同刻的业务事实仍保留各自的名称和时间。
            text = _judgment(origin, title, answer) + f"{chain.day}{zone}，{facts}。"
            if extras:
                text += "，".join(
                    f"{v.name} {clock(v.value)}" if v.role == "plannedTime" else f"{v.name}为{v.value}"
                    for v in extras
                ) + "。"
            refs = [self.lookup_ref, *([self.linked_ref] if chain.linked else []), self.ref]
            statement = {
                "goalId": self.goal, "kind": "fact", "claimId": self.claim, "asOf": proof.as_of,
                "text": text, "evidenceRefs": refs,
            }
            return {**ref, "readOnly": True, "endReason": self.reason,
                    "goals": [{**goal, "coverage": "complete"}], "claims": [statement]}

        def item(source: str, label: str, coverage: str, values: list) -> dict:
            return {"ref": source, "state": "verified", "label": label, "coverage": coverage,
                    "values": [{"name": name, "value": str(value)} for name, value in values]}

        # 该入口核准了原问中的简称和关系，未单独签发两端主键的展示许可。
        items = [item(self.lookup_ref, origin, "该业务日和厂区只有一笔记录符合编号。", [
            ("业务日", chain.day), ("厂区", chain.plant),
        ])]
        if chain.linked:
            items.append(item(self.linked_ref, chain.relation, "已核实唯一对应的记录。", [
                ("关联方向", f"{origin} → {owner}"),
                *((f"记录背景 · {v.name}", v.value) for v in extras),
            ]))
        formula, condition = _comparison(proof)
        items.append(item(self.ref, title, self._coverage(), [
            ("规则", proof.policy.function.definition["name"]), *verdict.facts,
            ("判断为“是”的条件", condition), (title, answer),
        ]))
        return {"claimId": claim, "items": items, "formula": formula, "limitations": []}
