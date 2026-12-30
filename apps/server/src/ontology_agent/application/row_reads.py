"""从原范围逐跳核准实键。每个终点只交付一次，保留全部有向来源及未能继续的分支。"""

from dataclasses import dataclass

from ontology_agent.adapters.platform.reread import _original
from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .anchored_quantity import QueryGroup
from .gap_reads import linked
from .measure_lookup import check_pages, key, matching, rows
from .object_values import candidates
from .path_presentation import distinct_labels
from .property_delivery import _value
from .property_evidence import PropertyEvidence, verified_value
from .published_event import EventIntent
from .row_plan import RowPlan
from .successor_reads import column


@dataclass(frozen=True, repr=False)
class RowName:
    """内部键只用于复核对应。可见身份必须另有获准的显示列。"""

    key: str | int
    label: str
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True, repr=False)
class RowFact:
    """同一对象的同行原值和全部来路。未关联的来路止于最后一个已核实的对象。"""

    routes: tuple[tuple[RowName, ...], ...]
    values: tuple[PropertyEvidence, ...] = ()
    gap: str = ""


def _values(plan: RowPlan, props: dict) -> tuple[PropertyEvidence, ...]:
    """每一列都在同一行上核实发布单位，不能借上一行的单位或把空值变成零。"""
    result = tuple(verified_value(field, props, ()) for field in plan.fields)
    for value in result:
        if value.reason not in ("verified", "null"):
            raise QuantityGap(value.reason)
    return result


def snapshot_rows(plan: RowPlan, groups: tuple[QueryGroup, ...]) -> tuple[RowFact, ...]:
    """快照绑定核验时点与页链。按最初命中键复核关联名称，不按两组返回顺序配对。"""
    base = plan.snapshot
    found = candidates(base, groups[0])
    related = groups[1] if len(groups) == 2 else None
    if len(groups) > 2 or bool(base.link and found) != bool(related) or related and (
        related.around != base.link or tuple(found) != related.keys or related.select != (base.upstream.column,)
    ):
        raise QuantityGap("values_link")
    if related:
        # 多条来源允许共用一个上游，但同一清单的同一键不能返回不同的名称。
        seen = {}
        for row in rows(related):
            pk = key(base.link.target, row["key"])
            if not same_record(seen.setdefault(pk, row["properties"]), row["properties"]):
                raise QuantityGap("conflict")
    selected = matching(base.upstream, found, related)
    result = []
    for row in selected.values():
        path = (RowName(row.key, "", ()),)
        if base.upstream:
            path += (RowName(row.upstream, row.name, ((base.upstream.column.definition["name"], row.name),)),)
        result.append(RowFact((path,), _values(plan, row.properties)))
    return tuple(result) or (RowFact((), gap="no_matches"),)


class RowReads:
    """起点先取全范围。到达多笔时一组只派发一批去重后的键，按来源保留每条对应。"""

    def __init__(self, plan: RowPlan, intent: EventIntent):
        self.plan, self.intent = plan, intent
        self.rights = {r.ref: p for r, p in plan.permissions}
        self.groups: list[QueryGroup] = []
        self.routes = {}
        self.records = {}
        self.missing = []
        self.due = (plan.owner, plan.select, None, None, plan.where)

    def _origin(self, group):
        """核准编号列所在的完整分区。零命中与漏页、编号缺失是不同结果。"""
        plan = self.plan
        if not same_record(group, QueryGroup(plan.owner, (), plan.select, group.result, None, plan.where)):
            raise QuantityGap("wrong_origin")
        try:
            _original(group.result, False)
        except (ValueError, KeyError, TypeError) as exc:
            raise QuantityGap("incomplete") from exc
        check_pages(group, self.intent)
        seen, found = set(), {}
        names = {column(d) for d in plan.select}
        for row in rows(group):
            pk = key(plan.owner, row["key"])
            props = row["properties"]
            if pk in seen or row["objectType"] != plan.owner.name or props.keys() != names:
                raise QuantityGap("incomplete")
            seen.add(pk)
            if plan.reference:
                code = props[column(plan.select[0])]
                if not isinstance(code, str) or not code.strip():
                    raise QuantityGap("incomplete")
                _, sep, last = code.rpartition(plan.separator)
                if not sep or last != plan.reference:
                    continue
            found[pk] = props
        return found

    def _names(self, owner, records):
        """只用可展示列区分记录，不把回执中的标题和内部主键当作业务名称。"""
        plan = self.plan
        projected = {d.ref for f in plan.fields for d in (f.attribute, f.unit_property) if d}
        shown = [d for d in plan.columns[owner.name] if DefinitionRef(*d.ref) in self.rights[owner.name].display
                 and (d.ref not in projected or d.definition.get("role") in ("name", "code"))]
        fields = {
            pk: [(d.definition["name"], _value(props[column(d)])) for d in shown
                 if props[column(d)] is not None and str(props[column(d)]).strip()]
            for pk, props in records.items()
        }
        labels = distinct_labels(fields)
        if len(labels) > 1 and not all(labels.values()):
            # 来源同样需要可区分的身份，不能把两笔不同的中间记录在转述时混成同一条。
            raise QuantityGap("values_distinction")
        return {pk: RowName(pk, labels[pk], tuple(values)) for pk, values in fields.items()}

    def accept(self, group: QueryGroup) -> None:
        """首读和历史重建共用。未关联只影响该来源；缺键、漏页或同键冲突不能交付完整名单。"""
        if self.due is None:
            raise QuantityGap("wrong_origin")
        start, select, keys, link, where = self.due
        if not link:
            owner = start
            self.records = self._origin(group)
            self.routes = {k: [(name,)] for k, name in self._names(owner, self.records).items()}
        else:
            owner = link.target
            hits = linked(group, (start, select, keys, link), self.intent, self.rights, self.groups, where=where)
            self.records = {pk: props for targets in hits.values() for pk, props in targets.items()}
            labels, previous = self._names(owner, self.records), self.routes
            self.routes = {}
            gaps = {key(start, m["key"]): m["reason"] for p in group.result.pages for m in p.unlinked}
            for source, paths in previous.items():
                if source in gaps:
                    self.missing.append(RowFact(tuple(paths), gap=gaps[source]))
                for pk in hits.get(source, ()):
                    self.routes.setdefault(pk, []).extend((*path, labels[pk]) for path in paths)
        self.groups.append(group)
        depth = len(self.groups) - 1
        self.due = None
        if depth < len(self.plan.steps) and self.routes:
            if len(self.routes) > 500:
                raise QuantityGap("budget")
            step = self.plan.steps[depth]
            self.due = (owner, self.plan.columns[step.target.name], tuple(self.routes), step,
                        self.plan.where if not depth else None)

    def outcomes(self) -> tuple[RowFact, ...]:
        """按终点键成组。即使终点重名，也不能用名称去重或拿首个命中替代未核的对象。"""
        if self.due or not self.groups:
            raise QuantityGap("incomplete")
        result = []
        for pk, routes in self.routes.items():
            if not routes[0][-1].label and not self.plan.fields:
                raise QuantityGap("values_distinction")
            result.append(RowFact(tuple(routes), _values(self.plan, self.records[pk])))
        return tuple(result + self.missing) or (RowFact((), gap="no_matches"),)
