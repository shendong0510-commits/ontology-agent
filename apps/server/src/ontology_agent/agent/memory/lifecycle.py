"""从服务端复核结果中筛选可沿用的稳定引用。这里不保存对话、数值或权限。"""

from collections.abc import Callable

from ontology_agent.domain.reading import ReviewedRef, Scope


def reusable_ref(previous: ReviewedRef | None, current: Scope) -> str | None:
    """拒绝未确认或已变化的引用。切换清单后由服务端重新复核并构造新视图。"""
    if previous and previous.scope == current:
        if previous.access == "allowed" and previous.status == "unchanged":
            return previous.ref
    return None


def while_current(check: Callable[[], bool]) -> Callable[[], bool]:
    """仅供一次接续使用。核权失效或抛错即永久收回，重新受理或补答须从原件重新签发。"""
    valid = True

    def current() -> bool:
        nonlocal valid
        if valid:
            valid = False
            try:
                valid = check() is True
            except Exception:
                return False
        return valid

    return current
