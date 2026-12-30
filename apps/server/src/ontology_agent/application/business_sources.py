"""核对业务记录的展示许可和编号。只展示原授权与当前授权都允许、且本次复核过的原件值。"""

from dataclasses import replace

from ontology_agent.adapters.platform import DefinitionDetail, ObjectType
from ontology_agent.adapters.platform._objects import key_value
from ontology_agent.agent.grounding import usable
from ontology_agent.domain.selection import DefinitionRef

from .path_plan import PathAccess


def display_access(old: PathAccess, grant: PathAccess | None, *, check_parties: bool) -> PathAccess | None:
    """行权、分区和时间用途不可替换。关联方还须重核原先声明的名称用途，其他展示列可单独收回。"""
    if (
        type(grant) is not PathAccess or grant.global_rows is not old.global_rows
        or grant.plant != old.plant or grant.time_roles != old.time_roles
        or type(grant.display) is not tuple or any(type(c) is not DefinitionRef for c in grant.display)
        or check_parties and old.party_names and (
            grant.party_names != old.party_names or any(c not in grant.display for c, _ in old.party_names)
        )
    ):
        return None
    return replace(old, display=tuple(c for c in old.display if c in grant.display))


class BusinessSources:
    """一次查看内复用已核准的定义。没有业务编号时仍可按获准的普通展示列区分主体。"""

    def __init__(self, definitions: tuple[DefinitionDetail, ...], rights: dict[str, PathAccess]):
        self._issued = {d.ref: d for d in definitions}
        self._rights = rights

    def _approved(self, owner: ObjectType, column: DefinitionDetail) -> bool:
        """角色只说明用途。所属类型、属性及其版本必须与核过的原件和展示许可一致。"""
        grant = self._rights.get(owner.name)
        source, ref, doc = owner.detail, column.ref, column.definition
        if (
            not grant or DefinitionRef(*ref) not in grant.display
            or self._issued.get(source.ref) != source or self._issued.get(ref) != column
            or source.ref not in column.requires or doc.get("objectType") != owner.name
            or (doc.get("kind"), doc.get("id"), doc.get("version")) != ref
        ):
            return False
        if doc.get("role") != "code":
            return True
        name = doc.get("name")
        return (
            usable(doc.get("status"), False) and usable(source.definition.get("status"), False)
            and type(name) is str and bool(name) and name.isprintable() and name.strip() == name
            and name not in (ref.ref, ref.ref.partition(".")[2], doc.get("apiName"))
            and doc.get("baseType") in ("string", "integer")
        )

    def columns(self, owner: ObjectType, selected: tuple[DefinitionDetail, ...]) -> tuple[DefinitionDetail, ...]:
        """只有实际选过的附带列才能取原值。主键另按已核业务编号处理。"""
        return tuple(c for c in selected if c.ref != owner.primary_key.ref and self._approved(owner, c))

    def code(self, owner: ObjectType, key: str | int) -> tuple[str, str] | None:
        """只接受已复核定位或逐行核算的实键。平台对主键单独核列权，即使它未列在 select 中。"""
        column = owner.primary_key
        doc = column.definition
        if (
            doc.get("role") != "code" or not self._approved(owner, column)
            or owner.detail.definition.get("primaryKey", {}).get("property") != column.ref.ref
            or key is None or key_value(doc["baseType"], key) != key
        ):
            return None
        text = str(key)
        if text.strip() and text.isprintable():
            return doc["name"], text
        return None
