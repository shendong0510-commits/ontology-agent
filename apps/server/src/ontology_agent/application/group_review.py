"""在新委托下核对原组定义及实际页。多条结论共享一次复核，不以一次成功替代下次授权。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import batched

from ontology_agent.adapters.platform import (
    CatalogRef, DefinitionDetail, RelatedVerdictResult, RuleResult, get_measure, get_rule, reread_query,
)
from ontology_agent.agent.delivery import same_record

from .anchored_quantity import QueryGroup
from .event_delivery import DeliveryAccess
from .filtered_property import _digest
from .first_lookup import FirstLookup
from .grounding import InitialTask
from .historical_review import HistoricalReview
from .measure_goals import MeasureCatalog
from .object_plan import ValuePolicy
from .verdict_review import VerdictVisit


def directory_signature(rows: dict) -> str:
    """按稳定引用排序。原值、口径或竞争关系即使同版改变，旧确认也不再说明当前目录中的唯一解释。"""
    return _digest([rows[ref] for ref in sorted(rows)])


def reread_groups(
    groups: tuple[QueryGroup, ...], history: HistoricalReview, access: DeliveryAccess, current: Callable[[], bool],
) -> int:
    """线性依赖只能使用从第一组起连续核实的原件。"""
    return len(reviewed_groups(groups, history, access, current))


def reviewed_groups(
    groups: tuple[QueryGroup, ...], history: HistoricalReview, access: DeliveryAccess, current: Callable[[], bool],
    *, eligible: Callable[[int, set[int]], bool] | None = None,
) -> set[int]:
    """同次委托逐组重读。分支依赖由调用方核准，全部结果仍以委托正常结束且未撤权为前提。"""
    cost = sum(len(g.result.pages) + 1 for g in groups)
    if not groups or type(history.max_requests) is not int or history.max_requests < cost or not current():
        return set()
    # 委托可能压下异常。必须正常经过循环终点或得到明确的页级失败。
    checked, finished = set(), False
    with history.delegate(access) as token:
        if type(token) is not str or not token:
            return set()
        for index, group in enumerate(groups):
            if not current():
                return set()
            if eligible and not eligible(index, checked):
                continue
            pages = group.result
            needed = len(pages.pages) + 1
            result = reread_query(
                pages, linked=group.around is not None, application=access.owner.application,
                url=history.url, token=token, max_requests=needed, max_bytes=history.max_bytes, timeout=history.timeout,
            )
            if result.stop == "denied" or not current() or result.stop == "scope_changed" and not eligible:
                return set()
            if (
                result.stop or result.requests != needed or result.request_ids != pages.request_ids
                or not same_record(result.row_scope, pages.pages[-1].row_scope)
            ):
                if not eligible or not index:
                    break
                continue
            checked.add(index)
        finished = True
    return checked if finished and current() else set()


@dataclass(frozen=True, repr=False)
class GroupReport:
    """只持有原任务的值依据。每次查看重开一个定义访问，再用相同签发结果核验实际页组。"""

    access: DeliveryAccess
    goal: str
    resumed: bool
    max_bytes: int
    zone: str
    definitions: tuple[DefinitionDetail, ...]
    catalog: MeasureCatalog
    directory: str
    # 仅供独立的数量对照使用。此口径撤回不能使已经签发的主体口径失效。
    optional_query = None

    def permits(self, policy: ValuePolicy | None) -> bool:
        """原核量只用已有任务授权。读取附加区分列的结论还须重核逐列许可。"""
        return True

    def review_definitions(self, rows: dict) -> tuple[DefinitionDetail, ...]:
        """默认整组目录都参与了消歧。只有明确记录独立依赖的结果才可收回部分定义。"""
        return self.definitions if directory_signature(rows) == self.directory else ()

    async def review_issued(self, session: FirstLookup, issued: dict, verify: Callable, current: Callable) -> int:
        """默认只需要当前定义。组合结果可在同一委托内核对多项度量和函数。"""
        return verify(session)

    def recheck(
        self, visit: VerdictVisit, history: HistoricalReview, current: Callable[[], bool],
        groups: tuple[QueryGroup | RelatedVerdictResult, ...], verify: Callable[..., int], *,
        query: CatalogRef | None = None, rule: RuleResult | None = None, required: int | None = None,
    ) -> int:
        """默认全部原组都必需。有独立后继时先保留主项额度，回调须从同一预算扣除每次附加复核。"""
        try:
            if required is not None and (type(required) is not int or required < 1):
                return 0
            needed = sum(1 + len(g.result.pages if isinstance(g, QueryGroup) else g.pages) for g in groups[:required])
            if (
                not groups or not isinstance(groups[0], QueryGroup) or type(history.max_requests) is not int
                or history.max_requests < needed or not current()
            ):
                return 0
            release = groups[0].result.pages[0].release
            result = asyncio.run(self._review(visit, current, release, verify, query, rule))
            return result if current() else 0
        except Exception:
            return 0

    async def _review(
        self, visit: VerdictVisit, current: Callable[[], bool], release: int, verify: Callable[..., int],
        query: CatalogRef | None, rule: RuleResult | None,
    ) -> int:
        owner = self.access.owner
        async with visit(self.access) as sdk:
            if (
                not current() or sdk._application != owner.application or sdk._ontology != owner.ontology
                or sdk.directory_id is not None or "query_objects" not in dict(sdk.catalog)
            ):
                return 0
            # 复核访问只签发定义，不授予业务读数或提议额度。
            task = InitialTask(owner.run_id, "review", "复核原件", self.access.authorization, sdk, 0, zone=self.zone)
            session = FirstLookup(
                sdk, lambda: task if current() else None, max_bytes=self.max_bytes,
                max_candidates=0, max_definitions=len(self.definitions),
            )
            if await session.open() or session.directory.stop or session.directory.release != release:
                return 0
            directory = session.directory
            rows = dict(zip(directory.refs, directory.items, strict=True))
            required = {d.ref: d for d in self.review_definitions(rows)}
            if not required:
                return 0
            expected = {item.ref: item.definition for item in self.catalog.items}
            queries = expected.keys() | set(self.catalog.missing)
            optional = {self.optional_query} if self.optional_query else set()
            if not queries - optional <= rows.keys():
                return 0
            issued = {}
            for batch in batched((r for r in directory.refs if r in queries), 32):
                if not current():
                    return 0
                fresh = await get_measure(sdk, batch)
                if fresh.stop or not current() or set(fresh.missing) - optional != set(batch) - expected.keys():
                    return 0
                for item in fresh.items:
                    if same_record(item.definition, expected[item.ref]):
                        issued[item.ref] = item
                    elif item.ref not in optional:
                        return 0
            for ref, original in required.items():
                row = rows.get(ref)
                if not row or not same_record(row, {
                    k: v for k, v in original.definition.items() if k != "description" or k in row
                }):
                    return 0
            batch = tuple(r for r in directory.refs if r in required)
            if await session.verify(batch) or session.details.keys() != required.keys():
                return 0
            if not all(
                same_record(replace(d, request_id=required[r].request_id), required[r])
                for r, d in session.details.items()
            ):
                return 0
            if not current():
                return 0
            if rule is not None:
                # 关联判断使用当前访问重新签发的规则。只核定义和历史回执，不重算函数替代旧证据。
                if "call_function" not in dict(sdk.catalog):
                    return 0
                fresh = await get_rule(sdk, session.details[rule.function.ref])
                if fresh.stop or not same_record(fresh.rule, rule.rule) or not current():
                    return 0
                if query is not None:
                    return verify(session, issued[query], fresh)
                return verify(session, fresh)
            # E13 复核须使用本次签发的口径原件，不能复制旧记录，也不再多取一次。
            if optional:
                return verify(session, issued[query], issued.get(self.optional_query))
            if query is not None:
                return verify(session, issued[query])
            return await self.review_issued(session, issued, verify, current)
        return 0
