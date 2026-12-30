"""按稳定引用核对读法，交给运行服务复核已绑定的请求。"""

from ontology_agent.domain.reading import ReadRequest, ReadTarget, View

from .selection import available


def resolve(view: View, target: ReadTarget, choice: str | None) -> ReadRequest | None:
    """派发前以当前视图重新筛选，目标保留本次定位的出处。"""
    options, _ = available(view, target)
    for item in options:
        if item.ref == choice:
            return ReadRequest(view.revision, item.ref, target, item.operation, item.signature, item.grain)
    return None
