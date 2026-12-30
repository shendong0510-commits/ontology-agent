"""显式装配单用户回环工作台。身份、应用范围和可选会话能力均由启动人提供。"""

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request, Response

from ontology_agent.application.object_links import ObjectLinks
from ontology_agent.application.property_workspace import PropertyWorkspace
from ontology_agent.application.workspace_sessions import TITLE_LIMIT, WorkspaceSessions
from ontology_agent.domain.event_window import event_instant

from .main import _create_app
from .reads import _problem
from .run_creation import _parse

if TYPE_CHECKING:
    from ontology_agent.application.action_session import ControlledActions


class _Index(HTMLParser):
    """只认可三项开关一并启用的构建。静态资源必须由该首页直接引用。"""

    def __init__(self):
        super().__init__()
        self.marker = 0
        self.actions = 0
        self.roots = 0
        self.files: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if len(fields) != len(attrs) or fields.get("id") == "oa-run-context" or tag == "base":
            raise ValueError("首页入口冲突")
        if fields.get("id") == "root":
            self.roots += 1
        if tag == "meta" and fields.get("name") in ("oa-sessions", "oa-object-template"):
            raise ValueError("会话能力和对象链接只能由同源宿主声明")
        if tag == "meta" and fields.get("name") == "oa-workspace":
            if fields.get("content") != "ask-answer-rehearsal-v1":
                raise ValueError("工作台标识不匹配")
            self.marker += 1
        if tag == "meta" and fields.get("name") == "oa-actions":
            if fields.get("content") != "controlled-actions-v1":
                raise ValueError("行动构建标识不匹配")
            self.actions += 1
        if tag not in ("link", "script"):
            return
        path = fields.get("src" if tag == "script" else "href") or ""
        role = fields.get("type" if tag == "script" else "rel")
        if tag == "link" and role == "icon" and path == "/mark.svg":
            self.files[path] = "image/svg+xml"
        elif tag == "link" and role == "stylesheet" and re.fullmatch(r"/assets/index-[\w-]+\.css", path):
            self.files[path] = "text/css"
        elif tag == "script" and role == "module" and re.fullmatch(r"/assets/index-[\w-]+\.js", path):
            self.files[path] = "text/javascript"
        else:
            raise ValueError("工作台资源不匹配")


def _build(
    dist: Path, context: dict[str, str], *, actions: bool = False, sessions: bool = False,
    object_links: ObjectLinks | None = None,
) -> dict[str, tuple[bytes, str]]:
    """启动时一次性读入核准文件。请求路径不参与磁盘寻址，也不会写回原构建。"""
    root = dist.resolve(strict=True)

    def read(relative: str) -> bytes:
        file = (root / relative).resolve(strict=True)
        if not file.is_relative_to(root) or not file.is_file() or not (data := file.read_bytes()):
            raise ValueError("工作台资源不可用")
        return data

    html = read("index.html").decode("utf-8")
    index = _Index()
    index.feed(html)
    index.close()
    if index.actions != int(actions):
        raise ValueError("行动构建与服务端装配不一致")
    if (
        index.marker != 1 or index.roots != 1 or html.count("</head>") != 1
        or set(index.files.values()) != {"text/javascript", "text/css", "image/svg+xml"}
    ):
        raise ValueError("需要启用首问、补答与演练的完整工作台构建")
    files = {path: (read(path[1:]), mime) for path, mime in index.files.items()}
    # 即使条件本身含有 </script>，也不能提前结束不可执行的 JSON 标签。
    data = json.dumps(context).replace("<", r"\u003c")
    tag = f'<script type="application/json" id="oa-run-context">{data}</script>'
    if sessions:
        tag += '<meta name="oa-sessions" content="workspace-sessions-v1">'
    if object_links is not None:
        # 只写入独立的受信模板，不作为问题条件传入会话或模型。
        tag += f'<meta name="oa-object-template" content="{object_links.template}">'
    files["/"] = html.replace("</head>", tag + "</head>").encode(), "text/html"
    return files


async def _consume(workspace: PropertyWorkspace, wake: asyncio.Event):
    """启动先盘点。清标记后才消费，执行期间到达的新命令不会被随后清掉。"""
    delay = 0.1
    while True:
        wake.clear()
        try:
            moved = await workspace.step()
        except Exception:
            # 领取也可能失败。只重新检查候选任务，绝不自己重发已派发请求。
            logging.warning("工作台推进暂时失败，稍后重新检查待办")
            await asyncio.sleep(delay)
            delay = min(2, delay * 2)
            continue
        delay = 0.1
        if moved:
            await asyncio.sleep(0)
        else:
            # False 还可能表示本次资格失效。定时盘点，避免其他待办一直等下一次提交。
            try:
                await asyncio.wait_for(wake.wait(), timeout=1)
            except TimeoutError:
                pass


async def _expire(workspace: PropertyWorkspace):
    """独立清理失联任务，不能被一次尚未返回的外部访问挡住。"""
    while True:
        try:
            if await asyncio.to_thread(workspace.expire_one):
                continue
        except Exception:
            logging.warning("工作台过期检查暂时失败")
        await asyncio.sleep(1)


async def _recover_actions(session):
    """受信宿主只接管初始主体的原账。失权可收回未用资格，不能换人继续提交。"""
    from ontology_agent.application.action_dispatch import recover
    from ontology_agent.application.action_state import expire_previews

    while True:
        try:
            await expire_previews(session)
            await recover(session)
        except Exception:
            logging.warning("行动登记恢复暂时失败")
        await asyncio.sleep(5)


def _permitted(request: Request, host: str) -> bool:
    """同站不同端口也不可信。浏览器直接打开与同源 GET 可以没有 Origin。"""
    headers = request.headers
    origin = f"http://{host}"
    return (
        headers.getlist("host") == [host]
        and headers.getlist("sec-fetch-site") in ([], ["same-origin"], ["none"])
        and (headers.getlist("origin") == [origin] or request.method == "GET" and "origin" not in headers)
        and all(value.startswith(origin + "/") for value in headers.getlist("referer"))
        and not any(value in ("iframe", "frame", "embed", "object") for value in headers.getlist("sec-fetch-dest"))
        and not any(
            name.startswith("x-") or name in ("authorization", "proxy-authorization", "forwarded", "cookie")
            for name in headers
        )
    )


def create_workspace_app(
    *, workspace: PropertyWorkspace, token: str, context: Mapping[str, str], dist: Path, port: int = 8765,
    actions: ControlledActions | None = None, enable_sessions: bool = False, ontology_label: str | None = None,
    object_links: ObjectLinks | None = None,
) -> FastAPI:
    """仅供显式绑定到 127.0.0.1 指定端口的单进程使用。未核准装配或构建时拒绝启动。"""
    if (
        type(port) is not int or not 1 <= port <= 65535 or not isinstance(workspace, PropertyWorkspace)
        or object_links is not None and type(object_links) is not ObjectLinks
        or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
        or not isinstance(context, Mapping) or not event_instant(context.get("asOf"))
    ):
        raise ValueError("工作台装配不完整")
    original = workspace.creation
    profiles = workspace._store.profiles
    if profiles and any(
        token in value for profile in profiles.items for value in (*profile.public().values(), profile.requested_model)
    ):
        raise ValueError("只读模型组合含有私密配置")
    if (
        type(enable_sessions) is not bool or enable_sessions and original.store is not workspace._store
        or ontology_label is not None and (
            not enable_sessions or type(ontology_label) is not str or not 0 < len(ontology_label) <= TITLE_LIMIT
            or not ontology_label.isprintable() or ontology_label != ontology_label.strip() or token in ontology_label
        )
    ):
        raise ValueError("会话装配或公开本体显示名无效")
    conditions = dict(context)
    try:
        bound = original.bind(token)
        if (
            bound is None or bound.principal.can_create is not True or bound.principal.can_read is not True
            or not callable(original.property_review)
        ):
            raise ValueError
        # 复用正式入口的声明和时间格式检查。整组条件另需来自应用的独立授权。
        _parse(json.dumps({"question": "核对装配", "context": conditions}).encode(), bound)
        grant = original.scope.freeze(bound.principal, conditions) if original.scope else None
    except Exception:
        raise ValueError("无法核准工作台身份和应用条件") from None
    files = _build(dist, conditions, actions=actions is not None, sessions=enable_sessions, object_links=object_links)
    # 构建产物或条件中意外夹带服务端凭据时也不能对外提供。
    if any(token.encode() in data for data, _ in files.values()):
        raise ValueError("工作台资源含有私密配置")
    host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"

    def authenticate(candidate: str):
        # 凭据若改绑身份，不能让仍打开原页面的浏览器接管新主体。
        if candidate == token and original.authenticate(candidate) == bound.principal:
            return bound.principal
        return None

    def homepage_allowed():
        return authenticate(token) and (
            original.scope is None or original.scope.expected(bound.principal, conditions) == grant
        )

    creation = replace(
        original, authenticate=authenticate, object_link=object_links.bind(token) if object_links else None,
    )
    sessions = None
    if enable_sessions:
        sessions = WorkspaceSessions(workspace._store, conditions, grant, ontology_label)

        def visible(principal, access):
            # 列表、刷新、补答和已登记命令查证始终只在本次宿主获准条件内进行。
            return sessions.store.matches(access, conditions, grant) and original.visible(principal, access) is True

        creation = replace(creation, visible=visible)
    app = _create_app(creation=creation, actions=actions, sessions=sessions)

    @asynccontextmanager
    async def lifespan(service: FastAPI):
        service.state.wake = asyncio.Event()
        workers = [asyncio.create_task(_consume(workspace, service.state.wake)), asyncio.create_task(_expire(workspace))]
        if actions is not None:
            workers.append(asyncio.create_task(_recover_actions(actions.bind(bound))))
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    app.router.lifespan_context = lifespan

    @app.middleware("http")
    async def local(request: Request, call_next):
        """先拒绝不可信来源，再为既有路由绑定身份。GET 不参与执行调度。"""
        path = request.scope["path"]
        try:
            if not _permitted(request, host):
                response = _problem(403)
            elif path.startswith("/api/"):
                request.scope["headers"] = [*request.scope["headers"], (b"authorization", f"Bearer {token}".encode())]
                response = await call_next(request)
                if request.method == "POST" and response.status_code == 202:
                    app.state.wake.set()
            elif (
                path not in files or request.method != "GET" or request.scope["query_string"]
                or request.scope.get("raw_path", path.encode()) != path.encode()
            ):
                response = _problem(404)
            elif path == "/" and not await asyncio.to_thread(homepage_allowed):
                response = _problem(403)
            else:
                body, mime = files[path]
                response = Response(body, media_type=mime)
        except Exception:
            response = _problem(500)
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            "Cross-Origin-Resource-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
        })
        return response

    return app
