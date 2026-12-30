"""复查同轮已绑定的依赖。目标引用只说明要核实哪项事实，不能代替签发的关系、列权或实际键。"""

from typing import TYPE_CHECKING

from ontology_agent.adapters.models.protocol import RELATED_VERSIONS

from .local_goals import valid_dependencies

if TYPE_CHECKING:
    from .name_proposal import NameBasis


def explicit_requests(basis: "NameBasis") -> bool:
    """新版只有明确选择的附属项才能补读。旧提议按原版本解释。"""
    return basis.version in RELATED_VERSIONS


def valid_requests(basis: "NameBasis") -> bool:
    """补答与首次执行都按稳定引用核实操作类型，不能把缺项、重复目标或错指的属性当作主项。"""
    if explicit_requests(basis):
        return valid_dependencies(basis.goals)
    return all(not g.intent and g.depends_on is None for g in basis.goals)
