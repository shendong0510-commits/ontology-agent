"""只在首问的完整原话足以判定时结束寒暄。每次查看按新访问核准可介绍的业务名称。"""

import re
from collections.abc import Callable
from enum import StrEnum
from typing import TYPE_CHECKING

from ontology_agent.agent.grounding import usable
from ontology_agent.domain.selection import DefinitionRef

from .event_delivery import DeliveryAccess
from .measure_goals import MeasureCatalog, discover_measures
from .object_plan import ValueAccess
from .path_plan import PathAccess
from .read_catalog import build_read_catalog
from .workspace_scope import ScopeGrant

if TYPE_CHECKING:
    from .property_workspace import PropertyVisit
    from .run_creation import RunCreation


class GuideKind(StrEnum):
    """服务端只登记种类，目录和回复文本都不跨访问保留。"""

    GREETING = "greeting"
    CAPABILITIES = "capabilities"
    OUT_OF_SCOPE = "out_of_scope"


_PUNCTUATION = "，,。.!！?？~～…;；"
_HELLO = re.compile(
    r"(?:(?:(?:你好|您好|你们好|大家好|嗨|嘿|哈[喽啰罗]|早(?:上好|安)?|上午好|中午好|下午好|晚上好|在吗|在不在)"
    r"[呀啊哇吗]?|(?:(?:hello|hi)(?: there)?|hey|how are you|good (?:morning|afternoon|evening))(?![a-z]))"
    rf"[ {_PUNCTUATION}]*+)++"
)
_COURTESY = re.compile(r"^(?:(?:我?想请?|请)问(?:一下)?|请[你您]?|麻烦[你您]?|please\b)")
_ABOUT = re.compile(
    r"(?:"
    r"[你您](?:是谁|叫什么(?:名字)?|是(?:做|干)什么的|(?:都)?(?:能|可以|会)(?:帮我|为我)?"
    r"(?:(?:做|干|查|查询|回答)?些?什么(?:事(?:情)?|问题|忙)?|做哪些事(?:情)?|回答哪些问题|干嘛)"
    r"|(?:都)?有(?:哪些|什么)(?:能力|功能|用途))"
    r"|[你您]的(?:能力|功能|用途)(?:有哪些|是什么)|怎么称呼[你您]"
    r"|(?:简单)?(?:介绍(?:一下|下)?[你您]?自己|自我介绍(?:一下|下)?)"
    r"|我(?:能|可以)问[你您]?些?什么(?:问题)?"
    r")[呢呀啊吗吧]?"
    r"|who are you|what(?:'s| is) your name|introduce yourself|what are your capabilities"
    r"|what (?:do you do|can you do(?: for me)?|can you help(?: me)? with|can i ask you)"
    r"|how can you help(?: me)?"
)
_CASUAL = re.compile(
    r"(?:(?:给我|帮我|为我)?(?:(?:讲|说)一?个(?:笑话|故事)|写一?首诗|写一?个故事)"
    r"|(?:陪我|和我|我们)?(?:聊聊天|聊会儿天|闲聊(?:一下)?))[吧呀吗]?"
    r"|tell me a (?:joke|story)|write (?:me )?a (?:poem|story)|let's chat"
)


def guide_kind(question: str) -> GuideKind | None:
    """只消费开头的寒暄和礼貌用语。余下各句须完整匹配，未识别的限定一律留给业务读取。"""
    if type(question) is not str:
        return None
    text = " ".join(question.lower().split()).strip(" " + _PUNCTUATION)
    if hello := _HELLO.match(text):
        text = text[hello.end():]
        if not text:
            return GuideKind.GREETING
    text = _COURTESY.sub("", text).lstrip(" " + _PUNCTUATION)
    if _CASUAL.fullmatch(text):
        return GuideKind.OUT_OF_SCOPE
    if all(_ABOUT.fullmatch(part.strip()) for part in re.split(rf"[{_PUNCTUATION}]+", text)):
        return GuideKind.CAPABILITIES
    return None


_INTRO = {
    GuideKind.GREETING: "你好！我是你的业务助手。",
    GuideKind.CAPABILITIES: "我是 Ontology Agent，你的业务助手。",
    GuideKind.OUT_OF_SCOPE: "我主要负责业务查询。",
}


def fallback_text(kind: GuideKind) -> str:
    """没有可核实的名称时，仅说明提问方式，不猜测本体或可用能力。"""
    return _INTRO[kind] + "你可以直接说想查什么，有名称或编号也可以一起告诉我。"


def _public(name: object, private: set[str]) -> bool:
    """示例只用简短的显示名。整项省略可疑或过长的名称，避免截断后改意。"""
    return (
        type(name) is str and name not in private and name == name.strip()
        and re.fullmatch(r"[^\W_](?:[^\W_]|[ ·/＆&＋+%％()（）-]){0,47}", name) is not None
        and any(c.isalpha() for c in name)
    )


def _objects(owners, fields, service, access, scope):
    """作用域为空仅限显式装配的离线目录。普通查询与快照各核各的授权，不相互补位。"""
    visible, shared = set(), set()
    for owner in owners:
        if scope is None:
            visible.add(owner.ref)
        elif stamp := scope.snapshot_for(owner.ref):
            grant = service.value_policy and service.value_policy(access, owner)
            if (type(grant) is ValueAccess and fields.get(stamp.property) == owner.ref
                    and fields.get(grant.plant) == owner.ref):
                visible.add(owner.ref)
        else:
            grant = service.path_policy and service.path_policy(access, owner)
            if (type(grant) is PathAccess and type(grant.global_rows) is bool
                    and (grant.plant is None or not grant.global_rows and fields.get(grant.plant) == owner.ref)):
                visible.add(owner.ref)
                # 现行核量和判断只支持同一分区内的来源，不可借快照或全域行权执行。
                if grant.global_rows is False:
                    shared.add(owner.ref)
    return visible, shared


async def prepare_guide(
    kind: GuideKind, visit: PropertyVisit, access: DeliveryAccess, service: RunCreation,
    scope: ScopeGrant | None, current: Callable[[], bool], ontology_label: str | None = None,
) -> Callable[[], str]:
    """仅列目录和必要口径。调用方退出独占访问后立即调用返回的函数，按最新许可选取示例。"""
    session, grant = visit.session, visit.grant
    sdk, kinds = session.access, grant.kinds
    allow_measure, allow_verdict = visit.allow_measure, visit.allow_verdict

    def check():
        if current() is not True or grant.kinds != kinds:
            raise PermissionError

    def fallback() -> str:
        check()
        return fallback_text(kind)

    def valid(stop: str | None = None) -> bool:
        check()
        stop = stop or session.check()
        if grant.task is not session.view or stop in ("invalidated", "unauthenticated", "forbidden", "state_conflict"):
            raise PermissionError
        return not stop and sdk.data_snapshot is None

    if not valid() or not valid(await session.open()):
        return fallback
    directory = session.directory
    tools = dict(sdk.catalog)
    if (
        not directory or directory.stop or not directory.items or not session.directory_zone(session.view.zone)
        or not {"objectType", "property"} <= set(kinds)
        or not {"list_definitions", "get_definitions", "query_objects"} <= tools.keys()
    ):
        return fallback
    rows = {
        ref: row for ref, row in zip(directory.refs, directory.items, strict=True)
        if ref.kind in kinds and usable(row.get("status"), False)
    }
    owners = tuple(DefinitionRef(*r) for r in rows if r.kind == "objectType")
    fields = {DefinitionRef(*r): row.get("objectType") for r, row in rows.items() if r.kind == "property"}
    visible, shared = _objects(owners, fields, service, access, scope)
    if not valid() or not visible:
        return fallback

    def can_measure():
        return (
            allow_measure and allow_measure() is True
            and service.allow_measure and service.allow_measure(access) is True
        )

    def can_judge():
        return (
            allow_verdict and allow_verdict() is True
            and service.allow_verdict and service.allow_verdict(access) is True
        )

    measures = MeasureCatalog("empty")
    capabilities = kind is GuideKind.CAPABILITIES
    if capabilities and shared and sdk.measure_tool and "query" in kinds and can_measure() and valid():
        result = await discover_measures(session, grant, kinds, retained=True)
        if isinstance(result, str):
            valid(result)
            return fallback
        if not valid() or not result.current(session):
            return fallback
        measures = result

    # 复用交互式目录的发布状态、表达式类型、度量依赖及名称校验。绝不借用别名或描述。
    book = build_read_catalog(rows, measures)
    private = {session.view.question, access.authorization, access.owner.ontology, access.owner.user,
               access.owner.application, access.owner.run_id, access.owner.session_id}
    private.update(ref.ref for ref in rows)
    labels = {
        book.refs[e["id"]]: e["name"] for e in book.view()["entries"]
        if e["id"] in book.refs and _public(e["name"], private)
    }
    # 退出委托可能再次等待。只携带本次名称及归属，渲染不再访问 SDK、口径正文或会话。
    names = {ref.ref: label for ref, label in labels.items() if ref.kind == "objectType" and ref.ref in visible}
    amounts = [
        (item.definition["measure"]["subject"], {r.ref for r in item.requires if r.kind == "objectType"},
         labels[item.ref])
        for item in measures.items if item.ref in labels
    ]
    rules = [
        (rows[ref]["objectType"], label) for ref, label in labels.items() if ref.kind == "function"
    ] if capabilities and {"get_rule", "call_function"} <= tools.keys() else []
    where = f"「{ontology_label}」里的" if _public(ontology_label, private) else ""

    def render() -> str:
        check()
        readable, ordinary = _objects(owners, fields, service, access, scope)
        objects = list(dict.fromkeys(names[r] for r in sorted(readable) if r in names))[:3]
        if not objects:
            return fallback()
        subjects = ordinary & shared & names.keys()
        examples = []
        if amounts and can_measure():
            for owner, required, label in amounts:
                if owner in subjects and required <= ordinary & shared:
                    examples.append(f"核算“{label}”")
                    break
        if rules and can_judge():
            for owner, label in rules:
                if owner in subjects:
                    examples.append(f"按“{label}”规则核对结果")
                    break
        check()
        items = "、".join(objects[:-1]) + "和" + objects[-1] if len(objects) > 1 else objects[0]
        more = "，也能" + "或".join(examples) if examples else ""
        return _INTRO[kind] + f"我可以帮你查{where}{items}{more}。你想了解什么？"

    return render if valid() and names else fallback
