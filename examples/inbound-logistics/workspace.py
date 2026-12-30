"""用同源宿主和只读装配工厂演练。目录与提议均在进程内模拟，没有外发凭据。"""

import argparse
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import sys

import uvicorn

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "apps/server/src"))

from local_catalog import CUTOFF, LocalCatalog
from ontology_agent.api.workspace_host import create_workspace_app
from ontology_agent.application.event_delivery import DeliveryAccess
from ontology_agent.application.property_workspace import PropertyWorkspace
from ontology_agent.application.run_creation import RunPrincipal
from ontology_agent.bootstrap import (
    ModelDispatch, ModelRequest, RecordedProposal, WorkspacePolicy, create_connected_workspace,
)


def _local_proposal(request: ModelRequest) -> RecordedProposal | None:
    """按可见名称识别显式编号和一个属性。由服务端核实提议和实际数据。"""
    data = json.loads(json.loads(request.body)["input"])
    text, names = data["question"], data["names"]
    keys = list(re.finditer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", text))
    subjects = [n for n in names if n["kind"] == "objectType" and n["name"] in text]
    if len(keys) != 1 or len(subjects) != 1:
        return None
    subject, key = subjects[0], keys[0]
    # 只识别标识之后明确提到的单个属性。目标不明时保留疑问原词，供用户改写。
    tail = text[key.end():].strip(" 的？?")
    columns = [n for n in names if n.get("owner") == subject["n"] and n["name"] in tail]
    if not tail or len(columns) > 1:
        return None
    focus = columns[0]["name"] if columns else tail
    target = columns[0]["n"] if columns else None
    return RecordedProposal(request, dict(
        items=[
            dict(role="subject", text=subject["name"], occurrence=None, candidates=[subject["n"]]),
            dict(role="reference", text=key[0], occurrence=None, candidates=[]),
            dict(role="focus", text=focus, occurrence=None, candidates=[target] if columns else []),
        ],
        goals=[dict(focus=3, support=[1, 2], operation="read" if columns else "unknown",
                    target=target, relation=None, gap="none" if columns else "unsupported")],
    ))


def demo_workspace(token: str, *, show_questions: bool = False) -> PropertyWorkspace:
    """为本机单用户提供独立的虚构身份、受信时点和短期 SDK 访问。"""
    catalog = LocalCatalog()
    user = RunPrincipal(
        "local-user", "sample", "inbound-logistics", "local-read", "v1",
        can_create=True, can_read=True, can_answer=True, context_fields={"asOf": "date-time"},
    )
    policy = WorkspacePolicy(
        release="1", zone="Asia/Shanghai", kinds=("objectType", "property"), review_cutoff=CUTOFF,
        max_requests=12, reads_left=1, model_calls=2,
    )

    def authorize(owner):
        if (owner.user, owner.application, owner.ontology) == user.subject:
            return DeliveryAccess(owner, user.authorization, user.revision)
        return None

    return create_connected_workspace(
        guide_demo=True,
        authenticate=lambda candidate: user if candidate == token else None, authorize=authorize,
        visible=lambda principal, access: principal == user and authorize(access.owner) == access,
        policy=lambda access, question: policy if question.as_of == CUTOFF.cutoff else None,
        open_read=catalog.open, review=catalog.review,
        restate=lambda access, prompt: authorize(access.owner) == access,
        **({"show_question": lambda access: authorize(access.owner) == access} if show_questions else {}),
        proposals=ModelDispatch(
            deployment="local-catalog", max_output_tokens=2048, replay=_local_proposal,
            allowed=lambda request: authorize(request.access.owner) == request.access
            and request.deployment == "local-catalog" and request.prompt_version == "mention-proposals.v6"
            and len(request.body) <= 16384,
        ),
    )


def main():
    """只在本机回环地址启动一个实例，关闭代理身份与访问日志。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    token = token_urlsafe(32)
    app = create_workspace_app(
        workspace=demo_workspace(token, show_questions=True), token=token, context={"asOf": CUTOFF.cutoff},
        dist=args.dist, port=args.port, enable_sessions=True, ontology_label="入厂物流",
    )
    uvicorn.run(
        app, host="127.0.0.1", port=args.port, workers=1, access_log=False, proxy_headers=False,
        ws="none", log_level="warning",
    )


if __name__ == "__main__":
    main()
