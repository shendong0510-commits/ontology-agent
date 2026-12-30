"""接续一次已复核的父任务。只把本轮目录编号交给模型，实键和筛选来源留在当前领取内。"""

from collections.abc import Callable
from dataclasses import asdict

from ontology_agent.adapters.models.read_tools import ReadAnchor
from ontology_agent.adapters.platform._read import ReadFailure
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.agent.memory.lifecycle import while_current
from ontology_agent.domain.selection import DefinitionRef

from .fact_paths import directed_steps
from .filtered_property import _digest
from .group_review import directory_signature
from .local_names import OutputRef
from .object_sets import ObjectSets
from .read_catalog import ReadCatalog
from .session_conditions import SessionConditions
from .session_parent import Anchor, SessionParent
from .set_filters import SetFilter
from .set_scope import plan_set


class SessionRead:
    """补答另建实例。挂起时只比较本次签发依据的摘要，不能把旧实键或操作数写入选择。"""

    def __init__(self, parent: SessionParent):
        self._parent = parent
        self._current = parent.current
        self._sources: dict[str, tuple[Anchor, SessionConditions]] = {}
        self.anchors: tuple[ReadAnchor, ...] = ()
        self.inspect: set[str] = set()

    def current(self) -> bool:
        """签发后同时核对父绑定、领取和本轮读权。退出 SDK 后无需访问已关闭的连接。"""
        return self._current()

    @property
    def basis(self) -> str:
        return _digest([asdict(a) for a in (*self._parent.anchors, *self.anchors)])

    def bind(
        self, sets: ObjectSets, book: ReadCatalog, allow_measure: Callable[[], bool] | None,
        allow_verdict: Callable[[], bool] | None,
    ) -> bool:
        """原件经历史复核后，用本轮全目录核对发布及路径。任何已选引用失效都不能降为普通查询。"""
        parent, sdk = self._parent, sets.session.access
        if (self.anchors or not parent.current() or (sdk.release, sdk.time_zone) != (parent.release, parent.zone)
                or directory_signature(sets._catalog) != parent.directory):
            return False
        edges = {(h.start, h.relation): h.end for h in directed_steps(sets._rows)}
        outputs = {ref: token for token, ref in book.outputs.items()}
        permits, checks, anchors = [], [], []

        def token(ref):
            if isinstance(ref, OutputRef):
                return outputs[ref]
            if isinstance(ref, DefinitionRef):
                return book.ids[sets._refs[ref]]
            return ref

        try:
            for index, item in enumerate(parent.anchors, 1):
                path = [item.start]
                for link in item.via:
                    path.append(edges[path[-1], link])
                if path[-1] != item.owner:
                    return False
                # 复用实际读取的逐列、分区和单位校验，不为接续另开读取资格。
                for i, owner in enumerate(path):
                    terms = tuple(t for t in item.where if sets._rows[t.field]["objectType"] == owner.ref)
                    plan = plan_set(
                        sets.session, sets._catalog, sets._rows, sets.access, sets.intent, sets.scope, sets.path_policy,
                        sets.value_policy, sets.allow_column, owner, item.fields if owner == item.owner else (), terms,
                        linked=i != 0, inherited=terms,
                    )
                    permits.append(plan.permit)
                if item.definition:
                    checks.append(allow_measure if item.definition.kind == "query" else allow_verdict)
                conditions = SessionConditions(sets, book, item.where)
                anchor = ReadAnchor(
                    owner=token(item.owner), start=token(item.start), via=tuple(map(token, item.via)),
                    fields=tuple(map(token, item.fields)), definition=token(item.definition),
                    conditions=tuple((token(t.field), t.op) for t in item.where),
                    focus=tuple(map(token, item.focus)), members=not conditions.required, repeat=item.repeat,
                    replace=tuple(token(t.field) for t in conditions.required),
                )
                anchors.append(anchor)
                self.inspect.update(anchor.fields)
                self.inspect.update(field for field, _ in anchor.conditions)
                for source in anchor.sources(index).values():
                    self._sources[source] = item, conditions
        except (KeyError, ValueError, ReadFailure):
            return False

        def approved() -> bool:
            return (parent.current() and all(check and check() is True for check in checks)
                    and all(p.permits(sets.access, sets.scope, sets.path_policy, sets.value_policy, sets.allow_column)
                            for p in permits))

        self._current = while_current(approved)
        self.anchors = tuple(anchors)
        return self.current()

    def resolve(self, source: str, via: tuple[DefinitionRef, ...], terms: tuple[SetFilter, ...]):
        """模型只选择已签发的来源。原路径、实键和已核条件不写回模型提议及反馈。"""
        if source not in self._sources:
            raise QuantityGap("unknown_ref")
        item, conditions = self._sources[source]
        if source.startswith("b"):
            conditions.check_fixed(terms)
            return item.owner, via, item.keys, ()
        return item.start, (*item.via, *via), None, conditions.retained(terms)
