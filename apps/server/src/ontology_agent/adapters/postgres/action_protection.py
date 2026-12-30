"""为行动账本分离加密和索引用途。库中密文只能在原身份、任务和用途下打开。"""

import hmac
import json
from secrets import token_bytes

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class LedgerError(Exception):
    """只向运行服务交付固定分类，避免把数据库诊断、解密内容或连接配置带出。"""

    def __init__(self, code: str = "unavailable"):
        self.code = code if code in ("conflict", "not_found") else "unavailable"
        super().__init__(self.code)


def encode(value: object) -> bytes:
    """保留类型和数组顺序，消除 JSON 对象成员顺序对重发和绑定的影响。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise LedgerError() from None


class Protection:
    """同一部署的进程共用库外密钥。认证索引和 AES-GCM 使用独立的派生密钥。"""

    __slots__ = ("_cipher", "_mac")

    def __init__(self, key: bytes):
        if type(key) is not bytes or len(key) != 32:
            raise LedgerError()
        material = HKDF(
            algorithm=hashes.SHA256(), length=64, salt=None, info=b"ontology-agent/action-ledger/v1",
        ).derive(key)
        self._cipher = AESGCM(material[:32])
        self._mac = material[32:]

    def digest(self, *parts: object) -> bytes:
        return hmac.digest(self._mac, encode(parts), "sha256")

    def verify(self, expected: bytes, *parts: object) -> None:
        if not hmac.compare_digest(expected, self.digest(*parts)):
            raise LedgerError()

    def seal(self, value: object, *binding: object) -> bytes:
        """每列每次写入独立取随机数，绑定信息不从密文自身读取。"""
        nonce = token_bytes(12)
        return nonce + self._cipher.encrypt(nonce, encode(value), encode(binding))

    def open(self, box: bytes, *binding: object):
        try:
            return json.loads(self._cipher.decrypt(box[:12], box[12:], encode(binding)))
        except (InvalidTag, TypeError, ValueError, RecursionError):
            raise LedgerError() from None
