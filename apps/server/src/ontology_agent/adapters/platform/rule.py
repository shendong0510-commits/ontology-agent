"""按本次目录已核准的表达式函数读取规则正文，只供受权程序复核。"""

from copy import deepcopy
from dataclasses import dataclass, field

from ._objects import verified
from ._read import ReadFailure, ReadStop, call, invalidate, same_value, valid_version
from .details import DefinitionDetail
from .discovery import ReadAccess

_DECLARATIONS = ("id", "version", "category", "objectType", "inputs", "validFrom", "validUntil", "appliesAt")
_SUMMARY = ("label", "type", "unit", "milliseconds", "metric")


@dataclass(frozen=True)
class RuleResult:
    """成功时保留函数详情原件和本次规则读取的独立副本。累计次数包括发现与目录读取。"""

    stop: ReadStop | None
    requests: int
    request_ids: tuple[str, ...] = field(default=(), repr=False)
    retryable: bool | None = None
    function: DefinitionDetail | None = field(default=None, repr=False)
    rule: dict | None = field(default=None, repr=False)


def _matches(rule: dict, definition: dict) -> bool:
    """与平台目录投影比较，选填项缺省不能被显式空值替换，分支正文不参与摘要。"""
    summary = {
        name: {key: output[key] for key in _SUMMARY if key in output}
        for name, output in rule["outputs"].items()
    }
    return same_value(summary, definition.get("outputs")) and same_value(
        {k: rule[k] for k in _DECLARATIONS if k in rule},
        {k: definition[k] for k in _DECLARATIONS if k in definition},
    )


async def get_rule(access: ReadAccess, function: DefinitionDetail) -> RuleResult:
    """只按本次详情派发一次，不解释表达式、不触发计算或开立数据清单。"""
    ids: list[str] = []
    try:
        definition = verified(access, function, "function")
        if (
            definition.get("status") not in ("active", "recommended")
            or definition.get("implementation") != {"kind": "expression"}
        ):
            raise ReadFailure("unavailable")
        if not valid_version(function.ref, access.release):
            raise ReadFailure("contract")

        def check(body: dict) -> None:
            # 等待期间可变详情可能被改写。原件和规则声明都通过才能核准本次调用。
            verified(access, function, "function")
            if not _matches(body["rule"], definition):
                invalidate(access)

        body = await call(
            access, "get_rule", ids, check_response=check, rule=function.ref.ref, version=function.ref.version,
        )
        result = RuleResult(None, access.requests, tuple(ids), function=function, rule=deepcopy(body["rule"]))
        # 正文含可变分支，保留同次目录签发的原件及独立底稿，重列时一起作废。
        if "call_function" in access._tools:
            access._directory.rules[id(result)] = result, deepcopy(result.rule)
        return result
    except ReadFailure as error:
        return RuleResult(error.stop, access.requests, tuple(ids), error.retryable)
