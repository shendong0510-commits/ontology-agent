"""用已发布制品核对工具的双向签名，校验器只使用本地 Schema。"""

import json
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mcp_types import Tool
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

type Artifact = dict[str, dict[str, Any]]
_DIALECT = Draft202012Validator.META_SCHEMA["$id"]
_MAX_KEY_BYTES = 64 * 1024


@dataclass(frozen=True)
class Contract:
    """签名供读法筛选，两个校验器仅用于绑定的会话。"""

    signature: str
    input: Draft202012Validator
    output: Draft202012Validator


def _schemas(schema, resolver):
    """仅遍历 2020-12 的子 Schema，保留属性名及 default、enum 等实例值。"""
    if not isinstance(schema, bool) and schema.get("$schema", _DIALECT) != _DIALECT:
        raise ValueError("不支持其他 Schema 版本")
    yield schema, resolver
    for child in DRAFT202012.subresources_of(schema):
        yield from _schemas(child, resolver.in_subresource(DRAFT202012.create_resource(child)))


def _is_json(value: object) -> bool:
    """编码器会把整数键变成字符串、元组变成数组，这些转换不能用于证明同一份声明。"""
    if type(value) is dict:
        return all(type(k) is str and _is_json(v) for k, v in value.items())
    if type(value) is list:
        return all(map(_is_json, value))
    return value is None or type(value) in (str, int, float, bool)


def _raw(schema: dict | None) -> bytes:
    """只统一对象键顺序，保留原注解、数组顺序与标量类型。"""
    if type(schema) is not dict or not _is_json(schema):
        raise ValueError("缺少工具 Schema")
    return json.dumps(schema, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _canonical(raw: bytes) -> str:
    """只在独立副本中剔除注解和整理必填项，不改写后续校验器使用的制品。"""
    schema = json.loads(raw)
    Draft202012Validator.check_schema(schema)
    local = Registry().resolver_with_root(DRAFT202012.create_resource(schema))
    nodes = list(_schemas(schema, local))
    # JSON 指针也能指向枚举里的普通对象。只允许用作子 Schema 的对象和布尔 Schema。
    locations = {id(node) for node, _ in nodes if isinstance(node, dict)}
    for node, resolver in nodes:
        if isinstance(node, bool):
            continue
        for key in ("$ref", "$dynamicRef"):
            if key in node:
                ref = node[key]
                if not ref.startswith("#"):
                    raise ValueError("不支持制品外的引用")
                target = resolver.lookup(ref).contents
                if not isinstance(target, bool) and id(target) not in locations:
                    raise ValueError("引用必须指向当前制品内的 Schema")
        for key in ("description", "title", "$comment"):
            node.pop(key, None)
        # check_schema 已核实 required 为不含重复项的字符串数组。
        if "required" in node:
            node["required"].sort()
    return json.dumps(schema, sort_keys=True, allow_nan=False, separators=(",", ":"))


@lru_cache(maxsize=40)
def _trusted_canonical(name: str, version: str, direction: str, raw: bytes) -> str:
    """仅复用本地核验成功的规范串。含三项可选口径工具的十项双向制品可容纳两版。"""
    return _canonical(raw)


def verified_contract(tool: Tool, version: str, artifact: Artifact | None) -> Contract | None:
    """任一侧缺失、无法解析或不匹配时仅隔离当前操作，不能用在线声明生成校验器。"""
    if not artifact or type(version) is not str or not version.strip():
        return None
    trusted = {}
    source = []
    try:
        prefix_size = len(tool.name.encode()) + len(version.encode())
        for direction, remote in (("input", tool.input_schema), ("output", tool.output_schema)):
            raw = _raw(artifact[direction])
            if prefix_size + len(direction) + len(raw) <= _MAX_KEY_BYTES:
                canonical = _trusted_canonical(tool.name, version, direction, raw)
            else:
                canonical = _canonical(raw)
            # 远端声明只在本次比较。即使仅注解不同，也需先核实其格式合法。
            declared = _raw(remote)
            if declared != raw and _canonical(declared) != canonical:
                return None
            source.append(canonical)
            trusted[direction] = json.loads(raw)
    except (KeyError, ValueError, TypeError, SchemaError, Unresolvable, RecursionError):
        return None

    def validator(direction: str) -> Draft202012Validator:
        # 显式空注册表阻止默认的远程引用回退。制品内的引用仍由验证器解析。
        return Draft202012Validator(
            trusted[direction], registry=Registry(), format_checker=Draft202012Validator.FORMAT_CHECKER,
        )

    digest = sha256(json.dumps(source).encode()).hexdigest()
    return Contract(f"{version}:{tool.name}:{digest}", validator("input"), validator("output"))
