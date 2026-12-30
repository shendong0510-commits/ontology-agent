"""把合格读法投影为一次选择可用的别名与说明。映射只在当前决策节点内使用。"""

from secrets import token_urlsafe

from ontology_agent.domain.property_reads import PropertyOption
from ontology_agent.domain.reading import ReadOption


class ReadChoices:
    """只接收已筛选的读法。对外提供 choices，稳定引用留在服务端。"""

    def __init__(self, options: tuple[ReadOption | PropertyOption, ...]):
        # 同一版本重入也要换别名，避免重排后把上次的序号指向另一个请求。
        nonce = token_urlsafe(12)
        reserved = {item.ref for item in options}
        self._refs: dict[str, str] = {}
        choices = []
        for index, item in enumerate(options, 1):
            alias = f"r_{nonce}_{index}"
            while alias in reserved:
                alias += "_"
            self._refs[alias] = item.ref
            choices.append((alias, item.description))
        self.choices = tuple(choices)

    def restore(self, proposal: object) -> str | None:
        """只接受完整的单个别名。不能从带额外参数的对象或列表中提取选择。"""
        return self._refs.get(proposal) if type(proposal) is str else None
