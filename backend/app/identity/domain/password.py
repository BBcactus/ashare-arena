"""口令哈希：PBKDF2-HMAC-SHA256，不引第三方加密库。

格式 `pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`——迭代次数跟着哈希一起存，
将来调高迭代数时老口令仍可校验（校验用存的那份次数），不需要强制改密。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

ALGORITHM = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 240_000
SALT_BYTES = 16


def hash_password(password: str, *, iterations: int = DEFAULT_ITERATIONS) -> str:
    if not password:
        raise ValueError("口令不能为空")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """格式不对一律 False——脏数据不能变成「口令正确」。"""
    try:
        algorithm, iterations, salt_hex, hash_hex = stored.split("$")
        if algorithm != ALGORITHM:
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(digest.hex(), hash_hex)


_DUMMY_SALT = b"\x00" * SALT_BYTES
_DUMMY_HASH = (
    f"{ALGORITHM}${DEFAULT_ITERATIONS}${_DUMMY_SALT.hex()}${'00' * 32}"
)


def verify_password_constant_work(password: str, stored: str | None) -> bool:
    """口令校验的恒定成本入口（VULN-05 时序枚举收敛）。

    账号不存在（`stored is None` 或空）时也跑一次同算法同默认迭代数的
    PBKDF2-HMAC-SHA256，避免「不存在的用户名明显更快」的时序通道；
    返回 False 表示校验不通过（不存在的账号永远 False）。
    """
    return verify_password(password, stored or _DUMMY_HASH)
