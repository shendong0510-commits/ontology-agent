"""按本轮目录核对已签发的定义原件。绑定事件时只补取缺项，保留已核准的请求出处。"""

from collections.abc import Callable
from copy import deepcopy

from ontology_agent.adapters.platform import CatalogRef, DefinitionDetail, get_definitions
from ontology_agent.adapters.platform._objects import verified
from ontology_agent.adapters.platform._read import ReadFailure, same_value
from ontology_agent.agent.grounding import usable

from .first_lookup import FirstLookup
from .grounding import DefinitionSession
from .semantic_roles import SemanticBinding


def consistent_definitions(
    session: DefinitionSession, rows: dict[CatalogRef, dict], originals: dict[CatalogRef, DefinitionDetail],
) -> str | None:
    """核对完整目录和必要依赖。详情可补说明文字，不能改写目录声明。缓存是否仍指向原件由调用方核对。"""
    for ref, detail in originals.items():
        if ref not in rows or not set(detail.requires) <= originals.keys():
            return "incomplete"
        if detail.ref is not ref:
            return "stale"
        try:
            doc = verified(session.access, detail, ref.kind)
        except ReadFailure as error:
            return error.stop
        header = rows[ref]
        if not same_value(header, {k: v for k, v in doc.items() if k != "description" or k in header}):
            return "conflict"
        if not usable(doc.get("status"), session.allow_trial):
            return "inactive"
    return None


class BindingDefinitions:
    """调用前要求完整目录和已签发的一步关系。补读后由调用方核准具体用途再更新会话缓存。"""

    def __init__(self, session: FirstLookup, binding: SemanticBinding):
        self.session = session
        self.binding = binding
        self.directory = session.directory
        self.originals = dict(session.details)
        # 目录内的字典可变。等待期间不能撤下一条竞争项或更改属性声明。
        self.rows = dict(zip(self.directory.refs, deepcopy(self.directory.items), strict=True))
        self.request_ids = ()
        self.retryable = None

    def check(self) -> str | None:
        """只调用当前签发原件的核权回调。首问和末答使用同一判断，不依赖旧访问。"""
        session, binding = self.session, self.binding
        if binding is not session._semantic:
            return "stale"
        if stop := binding.check():
            return stop
        if session.directory is not self.directory or session.query is not None or session.access.data_snapshot is not None:
            return "stale"
        if any(session.details.get(ref) is not item for ref, item in self.originals.items()):
            return "stale"
        if not same_value(list(self.rows.values()), list(self.directory.items)):
            return "stale"
        if not session.owns_link(binding.link, binding.start, binding.target):
            return "stale"
        return consistent_definitions(self.session, self.rows, self.originals)

    async def complete(
        self, refs: tuple[CatalogRef, ...], owner: CatalogRef, check: Callable[[], str | None],
    ) -> str | None:
        """把缺项和必然随 requires 回读的所属对象放在同批。等候结束先重核本次许可。"""
        missing = tuple(ref for ref in dict.fromkeys(refs) if ref not in self.originals)
        if not missing:
            return None
        limit = self.session.max_definitions
        if len(self.originals) + len(missing) > limit:
            return "limit"
        result = await get_definitions(self.session.access, (*missing, owner), max_definitions=limit)
        self.request_ids, self.retryable = result.request_ids, result.retryable
        if stop := result.stop or check():
            return stop
        found = {item.ref: item for item in result.items}
        if len(self.originals.keys() | found.keys()) > limit:
            return "limit"
        for ref, item in found.items():
            # PA03 已核过同版内容与必要依赖。反向关联另核，不能覆盖另一项绑定仍需核验的原件。
            if ref in self.originals and set(item.related) != set(self.originals[ref].related):
                return "conflict"
            self.originals.setdefault(ref, item)
        return consistent_definitions(self.session, self.rows, self.originals)
