"""受信宿主可为已复核的单个对象提供公开别名。没有独立授权时不生成地址。"""

import re
from asyncio import CancelledError
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from ontology_agent.adapters.platform import CatalogRef

from .event_delivery import DeliveryAccess


type ObjectLookup = Callable[[DeliveryAccess, CatalogRef, str | int], str | None]
# 路径固定，别名只占末段。排除账号、转义路径、查询和片段，避免二次解释。
OBJECT_URL = (
    r"^https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
    r"(?::[1-9][0-9]{0,4})?/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]{1,128}$"
)


@dataclass(frozen=True, repr=False)
class ObjectLinks:
    """模板来自部署。lookup 仅在本机逐条核准公开别名，不访问外部服务或读取原件字段。"""

    template: str
    lookup: ObjectLookup

    def __post_init__(self) -> None:
        if (not callable(self.lookup) or type(self.template) is not str or not self.template.endswith("/{locator}")
                or not re.fullmatch(OBJECT_URL, self.template.removesuffix("{locator}") + "x")):
            raise ValueError("需要固定的 HTTPS 对象地址模板和公开别名授权")
        # 与浏览器规范地址逐字核对，省略默认端口。读取 port 时同时检查端口上界。
        if urlsplit(self.template).port == 443:
            raise ValueError("HTTPS 默认端口请省略")

    def bind(self, token: str) -> ObjectLookup:
        """只允许返回安全的单段别名。授权撤回、异常或误传原键不能妨碍阅读原有证据。"""
        def link(access: DeliveryAccess, owner: CatalogRef, key: str | int) -> str | None:
            try:
                alias = self.lookup(access, owner, key)
            except (Exception, CancelledError):
                return None
            if type(alias) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", alias):
                return None
            if alias.casefold() == str(key).casefold():
                return None
            url = self.template.replace("{locator}", alias)
            return url if token not in url else None

        return link
