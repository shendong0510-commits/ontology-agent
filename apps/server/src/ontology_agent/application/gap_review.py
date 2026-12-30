"""一次查看只签发一批口径。先核主项，再在原委托内按依赖和剩余额度核查上级与补充对象。"""

from dataclasses import dataclass, field, replace
from functools import cache

from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.evidence.anchored_quantity import QuantityGap
from ontology_agent.domain.selection import DefinitionRef

from .batch_review import BatchReport
from .gap_plan import GapPlan, comparison_columns
from .gap_reads import GapRecords, compare, linked, pending_keys, positive, sources, target_keys
from .group_review import directory_signature
from .measure_binding import current_measure
from .path_plan import PathAccess
from .resource_context import located_names, references, resources
from .verified_context import ContextName, ContextResource


@dataclass
class Followup:
    """只在本次查看内传递当前可见的证据。复查不修改留档，也不发新业务请求。"""

    parents: dict = field(default_factory=dict)
    checked: dict = field(default_factory=dict)
    related: dict = field(default_factory=dict)
    stop: str | None = None
    comparison: bool = False
    context: dict[str, dict] = field(default_factory=dict)
    absent: dict[str, dict] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    names: dict[str | int, ContextName] = field(default_factory=dict)
    resources: tuple[ContextResource, ...] = ()
    context_gaps: tuple[str, ...] = ()


def auxiliary(plan: GapPlan, rows: dict) -> dict:
    """主口径要求的列即使同时获准展示也不是可选定义。"""
    required = set(plan.batch.item.requires) | {p.plant for _, p in plan.batch.permissions if p.plant}
    optional = {c.ref for c in (*plan.parent, *plan.columns)}
    if plan.comparison:
        optional.add(plan.comparison.ref)
    if plan.extra:
        optional.update(c.ref for c in (plan.extra.link, plan.extra.target.detail, plan.extra.target.primary_key))
    for read in plan.reads:
        optional.update(c.ref for c in (
            read.link.link, read.link.target.detail, read.link.target.primary_key, *read.columns,
        ))
    for limit in plan.batch.upstream:
        required.update(c.ref for c in (
            limit.link.link, limit.link.target.detail, limit.link.target.primary_key, *limit.select,
        ))
    return {r: rows[r] for r in optional - required if r in rows}


@dataclass(frozen=True, repr=False, kw_only=True)
class GapReport(BatchReport):
    """只有主项仍能证明正差额时才复查后继。辅助口径失效时保留主体原值与已计入的分笔。"""

    follow: GapPlan | None = None
    records: GapRecords | None = None
    auxiliary: dict = field(default_factory=dict)

    @property
    def separate_display(self):
        return self.follow is not None

    @property
    def optional_query(self):
        return self.follow.comparison.ref if self.follow and self.follow.comparison else None

    def review_definitions(self, rows):
        # 独立补查的列或端名发生变化时不再签发相应原件。主体仍核对完整的竞争目录。
        missing = {r for r, old in self.auxiliary.items() if not same_record(rows.get(r), old)}
        if directory_signature(rows | self.auxiliary) != self.directory:
            return ()
        return tuple(d for d in self.definitions if d.ref not in missing and missing.isdisjoint(d.requires))

    def _rights(self, policy, values=None):
        """快照只借用原委托和回查额度。复核时仍须单独取得当前快照的分区和展示许可。"""
        current = cache(policy)
        rights = super()._rights(current)
        if rights is None or not self.follow or not self.follow.materials:
            return rights
        owner = self.follow.materials[0].role.hop.end
        # 新声明若把名称用于个人或组织，只能按新角色重新核准，不能沿用普通参照名。
        if owner.ref in rights and current(self.access, owner).party_names:
            rights[owner.ref] = replace(rights[owner.ref], display=())
        resource = self.follow.resource
        if resource and values:
            grant = values(self.access, resource.role.hop.end)
            if grant == resource.permission:
                rights[resource.role.hop.end.ref] = PathAccess(grant.plant, grant.display)
        return rights

    def _review_more(self, session, evidence, rights, reread, budget, issued, location):
        """每张原回执和每页分别计入预算。某一独立补证失效只影响依赖那个键的事实。"""
        plan, data = self.follow, self.records
        if not plan or not data:
            return None
        result = Followup(stop=data.stop or data.skipped.get("related"), skipped=dict(data.skipped))
        items = positive(evidence)
        if not items:
            return result
        previous = list(self.groups)
        rule = self.plan.binding.rule

        def checked(group):
            nonlocal budget
            cost = 1 + len(group.result.pages)
            if cost > budget:
                result.stop = "budget"
                return False
            budget -= cost
            try:
                actual = reread(group.result, linked=group.around is not None)
            except Exception:
                actual = None
            if not actual or actual.stop:
                result.stop = actual.stop if actual else "unavailable"
                return False
            if (actual.requests != cost or actual.request_ids != group.result.request_ids
                    or not same_record(actual.row_scope, group.result.pages[-1].row_scope)):
                result.stop = "changed"
                return False
            return True

        def materials():
            """先保留主项与原请求的状态。按本次仍可见的正差额及其实际共同键复核名称与快照。"""
            shared = {}
            for read in plan.materials:
                role = read.role
                resource = plan.resource if role.kind == "resource" else None
                if resource and not shared:
                    return
                link = read.link
                expected = (link.link, link.target.detail, link.target.primary_key, *read.columns)
                right = rights.get(link.target.name)
                if not right or any(d.ref not in session.details for d in expected):
                    result.skipped[role.kind] = "denied"
                    return
                if not resource and role.columns[0] not in right.display:
                    result.skipped[role.kind] = "denied"
                    return
                if not resource and plan.reuse_name is not None:
                    facts = located_names(location, plan.reuse_name, items)
                else:
                    group = data.context.get(role.kind)
                    if not group:
                        return
                    saved = result.stop
                    if not checked(group):
                        result.skipped[role.kind], result.stop = result.stop, saved
                        return
                    stamp = (link.target.name, resource.at) if resource else None
                    facts = linked(group, read.request(group.keys), self.intent, rights, previous, snapshot=stamp)
                    previous.append(group)
                if resource:
                    result.resources, result.context_gaps = resources(
                        resource, read, facts, shared, result.names, self.intent.plant,
                    )
                else:
                    result.names, shared = references(read, items, facts)

        def progress():
            start = rule.subject
            if plan.parent:
                link = rule.parent_owner_link
                parent = link.target
                if parent.name not in rights or any(d.ref not in session.details for d in plan.parent):
                    result.stop = "denied"
                    return
                if not data.parent or not checked(data.parent):
                    return
                # 一笔主项撤回时整页仍是原来的键，不能剪页。只有本次可确认的键参与核算。
                facts = linked(data.parent, (start, plan.parent, data.parent.keys, link), self.intent, rights, previous)
                previous.append(data.parent)
                result.parents = {k: rows for k, rows in facts.items() if k in items}
                empty = set()
                for pk, proof in data.empty.items():
                    if pk in items and checked(proof):
                        empty.add(pk)
                        previous.append(proof)
                if issued and current_measure(session, issued):
                    cols = comparison_columns(issued, plan.parent)
                    result.comparison = all(DefinitionRef(*c.ref) in rights[parent.name].display for c in cols)
                result.checked = compare(plan, items, result.parents, empty, issued if result.comparison else None)
                start = parent
            if plan.context:
                # 单值端变更使两条子路径都失去起点。事件和组织各自核实，不相互占用或重开历史额度。
                pending = pending_keys(result.checked)
                for read in plan.context:
                    role = read.role
                    kind = role.kind
                    visible = pending if kind == "state" else target_keys(result.context.get("state", {}))
                    if not visible:
                        continue
                    link = read.link
                    expected = (link.link, link.target.detail, link.target.primary_key, *read.columns)
                    right = rights.get(link.target.name)
                    if not right or any(d.ref not in session.details for d in expected):
                        result.skipped[kind] = "denied"
                        continue
                    # 附带编号、地点可单独隐藏。确认所依赖的状态、时刻或组织名称仍须有展示授权。
                    required = {c for c, _ in role.clocks} | {
                        DefinitionRef(*c.ref) for c in read.columns
                        if kind == "organization" or c.definition.get("role") == "status"
                    }
                    if not required.issubset(right.display):
                        result.skipped[kind] = "denied"
                        continue
                    group = data.context.get(kind)
                    if not group:
                        continue
                    if not checked(group):
                        result.skipped[kind] = result.stop
                        continue
                    try:
                        # 重查整组原键，交付前再与当前可见的待核键求交。权限收紧后不扩大到别的分笔。
                        facts = linked(group, read.request(group.keys), self.intent, rights, previous)
                    except QuantityGap as error:
                        result.skipped[kind] = str(error)
                        continue
                    previous.append(group)
                    result.context[kind] = {k: facts[k] for k in visible if k in facts}
                    result.absent[kind] = {
                        row["key"]: row["reason"] for page in group.result.pages for row in page.unlinked
                        if row["key"] in visible
                    }
            if data.related and (visible := sources(plan, items, result.checked)):
                link = plan.extra
                expected = (link.link, link.target.detail, link.target.primary_key, *plan.columns)
                right = rights.get(link.target.name)
                if (not right or any(d.ref not in session.details for d in expected)
                        or not any(DefinitionRef(*c.ref) in right.display for c in plan.columns)):
                    result.stop = "denied"
                elif checked(data.related):
                    request = start, plan.columns, data.related.keys, link
                    facts = linked(data.related, request, self.intent, rights, previous)
                    previous.append(data.related)
                    result.related = {k: facts[k] for k in visible if k in facts}

        try:
            progress()
        except (QuantityGap, AttributeError, KeyError, TypeError, ValueError):
            result.stop = "changed"
        if plan.materials:
            try:
                materials()
            except (QuantityGap, AttributeError, KeyError, TypeError, ValueError):
                result.skipped["resource"] = "changed"
            if why := result.skipped.get("resource"):
                result.context_gaps = ({
                    "budget": "读取额度不足，未核实共用快照。",
                    "denied": "当前无权查看共用快照。",
                    "snapshot_time": "快照时点不符，无法对照共用量。",
                    "measure_watermark": "记录未更新到快照时刻，无法核实共用量。",
                    "conflict": "快照记录或归属有冲突，无法核实共用量。",
                }.get(why, "共用快照的原记录无法核实。"),)
        return result

    def _present(self, location, evidence, result, claim, rights, follow=None, *, dimension=None, quantities=None):
        from .gap_delivery import present

        # 先形成主项和完整的业务引用。隐藏的主体不能借后续结论重新出现。
        base = super()._present
        if claim and "_check_" not in claim:
            return base(location, evidence, result, claim, rights, dimension=dimension)
        details = {}
        primary = base(location, evidence, result, None, rights, details=details, dimension=dimension)
        # 只以核准的逐笔数量支持共享比较。补充状态或建议不能填补被隐藏的主体。
        if quantities is not None:
            quantities.extend(primary["claims"])
        if not self.follow:
            return None if claim else primary
        return present(self, location, evidence, primary, claim, rights, follow or Followup(), details)
