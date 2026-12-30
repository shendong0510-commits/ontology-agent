"""在一次持久任务查看内，合并原查询页的当前读权和独立核准的非页许可。"""

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from copy import deepcopy
from dataclasses import dataclass, replace

from ontology_agent.adapters.platform import RereadResult, reread_query
from ontology_agent.adapters.platform.reread import _original as check_query
from ontology_agent.agent.delivery import same_record

from .event_delivery import CurrentAccess, DeliveryAccess, EventOriginal, SourceCheck, SourceReview


@dataclass(frozen=True, repr=False)
class HistoricalReview:
    """装配受信 REST 地址和两个核权入口。委托由同步上下文按本次身份领取和释放。"""

    url: str
    delegate: Callable[[DeliveryAccess], AbstractContextManager[str | None]]
    non_page: Callable[[SourceCheck], SourceReview | None]
    max_requests: int
    max_bytes: int
    timeout: float

    def _supported(self, original: EventOriginal) -> bool:
        """两组均能复核且总额足够才领委托。历史底稿允许的旧水位不一定满足 REST 条件。"""
        if original.range_lookup is None or type(self.max_requests) is not int:
            return False
        if self.max_requests < len(original.lookup.pages) + len(original.linked.pages) + 2:
            return False
        try:
            check_query(original.lookup, False)
            check_query(original.linked, True)
        except (ValueError, TypeError, KeyError, RecursionError):
            return False
        return True

    def _pages(self, check: SourceCheck, current: CurrentAccess) -> dict[str, RereadResult] | None:
        """只有同一次委托下两组均成功，才能按原请求编号核准页权。只在调用期间持有令牌。"""
        groups = {}
        stack = ExitStack()
        access = deepcopy(check.access)
        try:
            token = stack.enter_context(self.delegate(access))
        except Exception:
            # 提供方的 SDK 故障不能把委托或错误原文带出本次查看。
            return None
        released = True
        try:
            if current() != check.access or not same_record(check.access, access) or type(token) is not str or not token:
                return None
            for kind, original in (("lookup", check.original.lookup), ("linked", check.original.linked)):
                cost = 1 + len(original.pages)
                result = reread_query(
                    original, linked=kind == "linked", application=check.access.owner.application,
                    url=self.url, token=token, max_requests=cost, max_bytes=self.max_bytes, timeout=self.timeout,
                )
                # 前一组结束的授权检查也是下一组开始的检查。任务不可见时不能再发出请求。
                if (
                    current() != check.access or result.stop is not None or result.requests != cost
                    or result.request_ids != original.request_ids
                    or not same_record(result.row_scope, original.pages[-1].row_scope)
                ):
                    return None
                groups[kind] = result
        finally:
            # 显式释放，不向委托方传递任务核权异常，也不允许清理失败掩盖任务服务不可用。
            try:
                stack.close()
            except Exception:
                released = False
        return groups if current() == check.access and released else None

    def _independent(self, check: SourceCheck) -> SourceReview | None:
        """给非页核权方独立的身份、原件和许可要求，拒绝替换请求、改写副本或自报页权。"""
        required = frozenset(pair for pair in check.required if pair[0] != "page")
        expected = replace(check, required=required)
        request = deepcopy(expected)
        try:
            result = self.non_page(request)
        except Exception:
            return None
        if (
            type(result) is not SourceReview or result.check is not request or not same_record(expected, request)
            or type(result.allowed) is not frozenset or not required <= result.allowed
            or any(type(pair) is not tuple or len(pair) != 2 or pair[0] == "page" for pair in result.allowed)
        ):
            return None
        # 非页核权不能提供实际行范围，连规则也只能保留本次所需的许可。
        return replace(result, check=check, allowed=required, row_plants=None)

    def bind(self, current: CurrentAccess) -> Callable[[SourceCheck], SourceReview | None]:
        """仅供一个请求内的一条登记。沿原投影依次核准定位、关联和规则，未知结论不会进入。"""
        groups: dict[str, RereadResult] | None = None

        def review(check: SourceCheck) -> SourceReview | None:
            nonlocal groups
            if check.kind == "lookup" and (groups is not None or not self._supported(check.original)):
                return None
            if current() != check.access:
                return None
            result = self._independent(check)
            if current() != check.access or result is None:
                return None
            if check.kind == "rule":
                return result
            if not same_record(result.plant_scope, check.original.claim.observation.request.target.plant_scope):
                return None
            if check.kind == "lookup":
                groups = self._pages(check, current)
            if not groups or check.kind not in groups:
                return None
            proof = groups[check.kind]
            allowed = result.allowed.union(("page", request_id) for request_id in proof.request_ids)
            # 交付层还会对照题目限定和起止类型，扩权到全域或多厂都不能证明原来的唯一性。
            plants = {row["objectType"]: tuple(row["plants"]) for row in proof.row_scope if row["rows"] == "plants"}
            return replace(result, allowed=allowed, row_plants=plants)

        return review
