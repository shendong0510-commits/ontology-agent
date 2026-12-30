"""小型虚构目录与只读传输替身。保留 MCP 客户端、工具发现和平台回执校验，不连接网络。"""

from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import anyio
from mcp import ClientSession
import mcp_types as mt

from ontology_agent.adapters.platform import discover_tools
from ontology_agent.application.event_delivery import DeliveryAccess
from ontology_agent.application.property_evidence import PropertyEvidence, PropertySource
from ontology_agent.domain.event_window import EventReviewCutoff, event_instant


CUTOFF = EventReviewCutoff("2026-12-20T15:40:00+08:00", "入厂物流模拟数据", "v1")
_TYPE = dict(
    kind="objectType", id="TransportTrip", version="v1", name="运输车次", status="active",
    grain="一趟运输任务", primaryKey={"property": "TransportTrip.tripId"},
)
_FIELDS = [
    dict(kind="property", id=f"TransportTrip.{column}", objectType="TransportTrip", version="v1",
         status="recommended", name=name, baseType="string")
    for column, name in (("tripId", "编号"), ("tripNo", "车次名称"), ("tripStatus", "车次状态"))
]
_DIRECTORY = {(item["kind"], item["id"]): item for item in [_TYPE, *_FIELDS]}
# 只装入模拟车次的一份投影，不把源表历史行当成额外的车次。
_ROWS = json.loads(Path(__file__).with_name("trips.json").read_text(encoding="utf-8"))
_TOOLS = {
    name: {
        "input": {"type": "object", "required": ["ontology", *keys]},
        "output": {"type": "object", "required": ["application", "release", "request", "items"]},
    }
    for name, keys in (
        ("list_definitions", []), ("get_definitions", ["refs"]), ("query_objects", ["objectSet", "select"]),
    )
}


class LocalCatalog:
    """每个工作台独占一份回执。传输只接收 SDK 实发的工具名和参数，看不到用户问题。"""

    def __init__(self):
        self._records = {}

    def _call(self, access: DeliveryAccess, name: str, args: dict):
        request_id = str(uuid4())
        body = dict(application=access.owner.application, release=1, request=args)
        if name == "list_definitions":
            items = list(_DIRECTORY.values())
            body.update(items=items, page=1, timeZone="Asia/Shanghai", totalBytes=len(json.dumps(items)))
        elif name == "get_definitions":
            items = []
            for ref in args["refs"]:
                item = _DIRECTORY[ref["kind"], ref["id"]]
                items.append(dict(definition=dict(item, description=item["name"]), related=[],
                                  requires=[_TYPE] if item["kind"] == "property" else []))
            body.update(items=items, missing=[])
        elif name == "query_objects":
            # 本目录只提供一个类型的单键单列查询。按请求原值取列，缺行独立返回。
            owner = args["objectSet"]["objectType"]
            if owner != _TYPE["id"]:
                raise ValueError("未发布的类型")
            key, = args["objectSet"]["keys"]
            field, = args["select"]
            row = _ROWS.get(key)
            body.update(
                page=1, receipt=str(uuid4()), dataSnapshot=str(uuid4()), dataVersion="v1",
                items=[dict(objectType=owner, key=key, title=key, properties={field: row[field]})] if row else [],
                missingKeys=[] if row else [dict(key=key, reason="not_found")],
                rowScope=[dict(objectType=owner, rows="all")], withheld=[], issues=[],
                freshness=[dict(objectType=owner, stale=False, behind=False, coveredThrough=CUTOFF.cutoff)],
            )
            self._records[request_id] = access, deepcopy(body)
        else:
            raise ValueError("未发布的操作")
        return mt.CallToolResult(
            content=[mt.TextContent(type="text", text="本机演练")], structured_content=deepcopy(body),
            is_error=False, meta={"release": 1, "requestId": request_id},
        )

    @asynccontextmanager
    async def open(self, access: DeliveryAccess, budget: int):
        """每次新访问都重新发现工具。替换 SDK 的发包边界，保留请求构造和调用额度。"""
        async def send(request, *args, **kwargs):
            if request.method == "tools/list":
                return mt.ListToolsResult(tools=[
                    mt.Tool(name=name, input_schema=tool["input"], output_schema=tool["output"])
                    for name, tool in _TOOLS.items()
                ])
            if request.method != "tools/call":
                raise ValueError("仅演练只读工具")
            return self._call(access, request.params.name, request.params.arguments)

        writer, reader = anyio.create_memory_object_stream()
        with writer, reader:
            client = ClientSession(reader, writer, validate_tool_results=False)
            client.adopt(mt.DiscoverResult(
                supported_versions=["2026-07-28"], capabilities=mt.ServerCapabilities(tools=mt.ToolsCapability()),
            ))
            client.send_request = send
            sdk = await discover_tools(
                client, ontology=access.owner.ontology, application=access.owner.application,
                version="v1", artifacts=_TOOLS, max_requests=budget,
            )
            try:
                yield sdk
            finally:
                sdk.invalidate()

    def review(self, access: DeliveryAccess, proof: PropertyEvidence) -> PropertyEvidence | None:
        """从任务原回执独立重建单项依据。上层还会逐项核对它与交付时的原件。"""
        if len(proof.sources) != 1:
            return None
        request_id = proof.sources[0].request_id
        record = self._records.get(request_id)
        if not record or record[0] != access:
            return None
        body = record[1]
        request = body["request"]
        key, = request["objectSet"]["keys"]
        column, = request["select"]
        water, = body["freshness"]
        source = PropertySource(
            request_id=request_id, receipt=body["receipt"], page=body["page"], release=body["release"],
            data_snapshot=body["dataSnapshot"], data_version=body["dataVersion"],
            object_type=request["objectSet"]["objectType"], key=key, property_name=column, grain=_TYPE["grain"],
            row_scope=body["rowScope"][0]["rows"], plants=(), observed_at=event_instant(CUTOFF.cutoff),
            review_cutoff=CUTOFF, covered_through=water["coveredThrough"], stale=water["stale"],
            behind=water["behind"], matched=bool(body["items"]),
        )
        if not body["items"]:
            return PropertyEvidence(body["missingKeys"][0]["reason"], sources=(source,))
        row, = body["items"]
        if (row["objectType"], row["key"]) != (source.object_type, key):
            return None
        return PropertyEvidence("verified", row["properties"][column], (source,))
