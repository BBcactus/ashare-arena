"""渠道凭据的对称加密（设计 `docs/design/channel-config-surface.md` §5.2）。

- 算法：Fernet（AES-128-CBC + HMAC），`cryptography` 已在依赖里；
- 存储格式：`v1:` + URL-safe base64 token；版本前缀留给主密钥轮换；
- 主密钥 `CHANNEL_SECRET_KEY` 只进 env；缺失时 `encrypt()` **拒绝写入**，
  `decrypt()` 抛 `ChannelAppSecretMissing`，绝不降级明文。

密钥派生：允许直接填 Fernet key（44 字符 base64），也允许随便一个长口令——
后者用 SHA-256 派生 32 字节密钥。运维不用先跑一段 Python 生成 key，
但口令长度仍是安全边界（建议 ≥32 字符）。

模块只处理字符串，不打印、不落日志；调用方也不许把返回值写进审计 detail。
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings
from app.notification.domain.channels import ChannelAppSecretMissing

__all__ = ["CIPHERTEXT_PREFIX", "SecretBoxError", "decrypt", "encrypt", "is_configured"]

#: 密文版本前缀；没有前缀的值一律视为「不是本模块写的」。
CIPHERTEXT_PREFIX = "v1:"


class SecretBoxError(ValueError):
    """密文损坏 / 主密钥不匹配。不携带密文，避免异常链把密钥材料带进日志。"""


def _resolve_key(key: str | None) -> str:
    value = (key if key is not None else settings.channel_secret_key).strip()
    if not value:
        raise ChannelAppSecretMissing("缺少渠道凭据主密钥 CHANNEL_SECRET_KEY")
    return value


def _fernet(key: str | None) -> Fernet:
    raw = _resolve_key(key).encode("utf-8")
    try:
        # 44 字符的 urlsafe base64 是标准 Fernet key，直接用
        candidate = raw.decode("ascii")
        if len(candidate) == 44:
            return Fernet(candidate.encode("ascii"))
    except UnicodeDecodeError:
        pass
    derived = base64.urlsafe_b64encode(hashlib.sha256(raw).digest())
    return Fernet(derived)


def is_configured(key: str | None = None) -> bool:
    """主密钥是否已配置；空串/空白都算没配。"""
    return bool((key if key is not None else settings.channel_secret_key).strip())


def encrypt(plaintext: str, *, key: str | None = None) -> str:
    """明文字段 → `v1:<token>`；空串原样返回（未设置的字段不加密空值）。"""
    value = (plaintext or "").strip()
    if not value:
        return ""
    token = _fernet(key).encrypt(value.encode("utf-8")).decode("ascii")
    return f"{CIPHERTEXT_PREFIX}{token}"


def decrypt(ciphertext: str, *, key: str | None = None) -> str:
    """`v1:<token>` → 明文；空串原样返回。

    - 没有 `v1:` 前缀：视为历史脏数据，抛 `SecretBoxError`（不猜明文）；
    - 主密钥缺失：抛 `ChannelAppSecretMissing`（写/读两条路都不降级）；
    - token 损坏或密钥不匹配：抛 `SecretBoxError`，**不带密文内容**。
    """
    value = (ciphertext or "").strip()
    if not value:
        return ""
    if not value.startswith(CIPHERTEXT_PREFIX):
        raise SecretBoxError("渠道凭据密文缺少 v1: 版本前缀")
    token = value[len(CIPHERTEXT_PREFIX) :].encode("ascii", errors="ignore")
    try:
        return _fernet(key).decrypt(token).decode("utf-8")
    except InvalidToken as exc:
        raise SecretBoxError("渠道凭据无法解密（主密钥不匹配或密文损坏）") from exc
