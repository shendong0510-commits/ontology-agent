"""交付与待答底稿共用的 JSON 边界。各自的业务类型和恢复条件由对应入口核对。"""

import json
from hashlib import sha256

from pydantic import TypeAdapter
from pydantic_core import PydanticSerializationError

from ontology_agent.agent.delivery import same_record
from ontology_agent.agent.delivery.answer_generation import _local_ref as local_id


DATA_ERRORS = (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError, PydanticSerializationError)


def _unique(pairs: list[tuple[str, object]]) -> dict:
    """在 JSON 文本变成字典前拒绝同一对象内的重名字段。"""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _canonical(body: dict) -> bytes:
    """对象键顺序可被 jsonb 改写。原页、行、引用及核权组的数组顺序保持不变。"""
    # jsonb 不接受 U+0000，UTF-8 严格编码另会拒绝未配对的代理项。
    def check(value):
        if type(value) is str:
            if "\x00" in value:
                raise ValueError
        elif type(value) is dict:
            for key, item in value.items():
                if type(key) is not str:
                    raise ValueError
                check(key)
                check(item)
        elif type(value) is list:
            for item in value:
                check(item)
        elif type(value) not in (int, bool, type(None)):
            raise ValueError

    check(body)
    return json.dumps(body, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def seal(body: dict) -> dict:
    """摘要只用于发现存储损坏，不能证明任务归属或授予读权。"""
    return {**body, "digest": sha256(_canonical(body)).hexdigest()}


def decode[T](record: dict | str, schema: TypeAdapter[T]) -> T:
    """校验原始 JSON 及其严格往返，拒绝重复键、未知字段、隐式转换和丢失的值。"""
    raw = json.loads(record, object_pairs_hook=_unique) if type(record) is str else record
    if type(raw) is not dict:
        raise ValueError
    body = raw.copy()
    digest = body.pop("digest")
    encoded = _canonical(body)
    if type(digest) is not str or digest != sha256(encoded).hexdigest():
        raise ValueError
    data = schema.validate_json(encoded, strict=True, extra="forbid")
    if not same_record(body, schema.dump_python(data, mode="json", warnings="error")):
        raise ValueError
    return data
