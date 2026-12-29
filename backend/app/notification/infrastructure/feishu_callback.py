"""飞书事件回调适配器：验签 / 解密 / 归一化成 `InboundMessage`（S2 入站）。

**为什么手写而不引 lark-oapi**（任务要求先调研，结论同步进 `docs/changelog.md`）：
飞书事件订阅（v2.0）的协议只有两段，且都是稳定公开的：

1. 验签：`X-Lark-Signature = sha256(timestamp + nonce + encrypt_key + raw_body)`
   （请求头 `X-Lark-Request-Timestamp` / `X-Lark-Request-Nonce`，与 lark-oapi 的
   `EventDispatcherHandler._verify_signature` 同一段拼接，无分隔符）；
2. 解密（Encrypt Key 开启时，body 形如 `{"encrypt": "<base64>"}`）：
   `key = sha256(encrypt_key)`，AES-256-CBC，`iv = 密文前 16 字节`，PKCS#7 去填充。

两段合计约 40 行、可完全单测（不需要真调飞书）；引 SDK 会连带 requests/websockets
一整条依赖树，而本仓只需要「收事件」这一侧（出站是 S3）。所以纯标准库 `hashlib` +
`cryptography`（已在依赖里显式声明）手写，不引 SDK。

这里只做**协议层**：验签失败/载荷损坏抛 `ChannelSignatureRejected`（401），
未配置凭证抛 `ChannelNotConfigured`（503）；业务判定（绑定/身份）在
`application/feishu_inbound.py`。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.notification.domain.channels import (
    TEXT_MESSAGE_TYPE,
    ChannelNotConfigured,
    ChannelSignatureRejected,
    InboundMention,
    InboundMessage,
)

#: 飞书事件订阅的 HTTP 头（大小写不敏感，取小写后比较）
HEADER_TIMESTAMP = "x-lark-request-timestamp"
HEADER_NONCE = "x-lark-request-nonce"
HEADER_SIGNATURE = "x-lark-signature"

#: 收消息事件
IM_MESSAGE_RECEIVE = "im.message.receive_v1"


@dataclass(frozen=True, slots=True)
class FeishuAppConfig:
    """飞书应用凭证（全部来自 settings，本片不连真实飞书）。"""

    app_id: str = ""
    verification_token: str = ""
    encrypt_key: str = ""
    #: 时间戳允许的偏差（秒）；超过即拒，防重放
    signature_tolerance_seconds: int = 300

    @property
    def configured(self) -> bool:
        """至少要有一个能验的东西：Verification Token 或 Encrypt Key。"""
        return bool(self.verification_token or self.encrypt_key)


@dataclass(frozen=True, slots=True)
class FeishuChallenge:
    """URL 校验（配置回调地址时飞书发一次）：原样回 challenge，不落库。"""

    challenge: str


@dataclass(frozen=True, slots=True)
class FeishuIgnored:
    """收到了，但不是「人发的文本消息」：回 200，不处理。"""

    reason: str


type FeishuDecoded = FeishuChallenge | FeishuIgnored | InboundMessage


def _header(headers: Mapping[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name:
            return value or ""
    return ""


def _reject(reason: str) -> ChannelSignatureRejected:
    return ChannelSignatureRejected("飞书回调验签失败", detail={"reason": reason})


def signature_of(*, timestamp: str, nonce: str, encrypt_key: str, body: str) -> str:
    """飞书签名：`sha256(timestamp + nonce + encrypt_key + body)`（无分隔符）。"""
    return hashlib.sha256(f"{timestamp}{nonce}{encrypt_key}{body}".encode()).hexdigest()


def decrypt_payload(encrypt_key: str, encrypted: str) -> str:
    """AES-256-CBC 解密（key = sha256(encrypt_key)，iv = 密文前 16 字节，PKCS#7）。"""
    try:
        raw = base64.b64decode(encrypted)
    except (binascii.Error, ValueError) as exc:
        raise _reject("encrypt_not_base64") from exc
    if len(raw) <= 16 or len(raw) % 16 != 0:
        raise _reject("encrypt_bad_length")
    key = hashlib.sha256(encrypt_key.encode()).digest()
    decryptor = Cipher(algorithms.AES(key), modes.CBC(raw[:16])).decryptor()
    plain = decryptor.update(raw[16:]) + decryptor.finalize()
    if not plain:
        raise _reject("encrypt_empty")
    padding = plain[-1]
    if padding < 1 or padding > 16 or plain[-padding:] != bytes([padding]) * padding:
        raise _reject("encrypt_bad_padding")
    try:
        return plain[:-padding].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _reject("encrypt_not_utf8") from exc


class FeishuCallbackAdapter:
    """验签 + 解密 + 归一化。一个进程一个实例即可（无状态）。"""

    def __init__(self, config: FeishuAppConfig) -> None:
        self.config = config

    # -- 入口 ---------------------------------------------------------------

    def receive(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, str],
        now: datetime | None = None,
    ) -> FeishuDecoded:
        payload = self.verify(raw_body=raw_body, headers=headers, now=now)
        return decode_callback(payload)

    def verify(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, str],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """验签 + 解密，返回明文事件体；任何一步失败都抛 401。"""
        if not self.config.configured:
            raise ChannelNotConfigured(
                "飞书回调未配置 verification_token / encrypt_key，拒绝接收无法验签的请求",
                detail={"reason": "feishu_not_configured"},
            )

        timestamp = _header(headers, HEADER_TIMESTAMP)
        nonce = _header(headers, HEADER_NONCE)
        signature = _header(headers, HEADER_SIGNATURE)
        body = raw_body.decode("utf-8", errors="strict")
        if self.config.encrypt_key:
            # 加密模式下签名是唯一可信来源，三个头一个都不能少
            if not (timestamp and nonce and signature):
                raise _reject("signature_headers_missing")
            expected = signature_of(
                timestamp=timestamp, nonce=nonce, encrypt_key=self.config.encrypt_key, body=body
            )
            if not hmac.compare_digest(expected, signature):
                raise _reject("signature_mismatch")
        if timestamp:
            self._check_skew(timestamp, now=now)

        payload = _loads(body)
        if "encrypt" in payload:
            if not self.config.encrypt_key:
                raise _reject("encrypt_key_missing")
            encrypted = payload.get("encrypt")
            if not isinstance(encrypted, str):
                raise _reject("encrypt_not_string")
            payload = _loads(decrypt_payload(self.config.encrypt_key, encrypted))

        token = payload.get("token") or (payload.get("header") or {}).get("token") or ""
        if self.config.verification_token and token != self.config.verification_token:
            raise _reject("verification_token_mismatch")
        app_id = (payload.get("header") or {}).get("app_id") or ""
        if self.config.app_id and app_id and app_id != self.config.app_id:
            raise _reject("app_id_mismatch")
        return payload

    def _check_skew(self, timestamp: str, *, now: datetime | None) -> None:
        try:
            issued = int(timestamp)
        except (TypeError, ValueError) as exc:
            raise _reject("timestamp_not_integer") from exc
        # 飞书给的是秒级时间戳
        current = (now or datetime.now(UTC)).timestamp()
        if abs(current - issued) > self.config.signature_tolerance_seconds:
            raise _reject("timestamp_expired")


def _loads(body: str) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise _reject("payload_not_json") from exc
    if not isinstance(payload, dict):
        raise _reject("payload_not_object")
    return payload


def decode_callback(payload: Mapping[str, Any]) -> FeishuDecoded:
    """明文事件体 → challenge / ignored / 归一化消息（纯函数，单测直接调）。"""
    if payload.get("type") == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            raise _reject("challenge_missing")
        return FeishuChallenge(challenge=challenge)

    header = payload.get("header") or {}
    if header.get("event_type") != IM_MESSAGE_RECEIVE:
        return FeishuIgnored(reason="unsupported_event_type")

    event = payload.get("event") or {}
    sender = event.get("sender") or {}
    sender_type = str(sender.get("sender_type") or "user")
    sender_id = sender.get("sender_id") or {}
    sender_open_id = str(sender_id.get("open_id") or "")
    if sender_type != "user":
        # bot / 应用自己发的：回 200 丢弃，防「agent 回复 → 又被当成新指令」的回环
        return FeishuIgnored(reason="bot_message")
    if not sender_open_id:
        return FeishuIgnored(reason="sender_without_open_id")

    message = event.get("message") or {}
    message_type = str(message.get("message_type") or "")
    if message_type != TEXT_MESSAGE_TYPE:
        return FeishuIgnored(
            reason="attachment_unsupported" if message_type else "unsupported_message_type"
        )
    message_id = str(message.get("message_id") or "")
    chat_id = str(message.get("chat_id") or "")
    if not message_id or not chat_id:
        return FeishuIgnored(reason="message_without_ids")
    chat_type = str(message.get("chat_type") or "")
    if chat_type not in ("p2p", "group"):
        return FeishuIgnored(reason="unsupported_chat_type")

    text = _text_of(message)
    text, mentions, is_all_mention = _rewrite_mentions(text, message.get("mentions") or [])
    if not text.strip():
        return FeishuIgnored(reason="empty_text")

    return InboundMessage(
        channel="feishu",
        external_message_id=message_id,
        chat_id=chat_id,
        chat_type=chat_type,  # type: ignore[arg-type]
        sender_external_id=sender_open_id,
        sender_type=sender_type,
        message_type=message_type,
        text=text,
        mentions=mentions,
        is_all_mention=is_all_mention,
        external_created_at=str(header.get("create_time") or "") or None,
    )


def _text_of(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if not isinstance(content, str):
        return ""
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    return str(parsed.get("text") or "")


def _rewrite_mentions(
    text: str, raw_mentions: Any
) -> tuple[str, tuple[InboundMention, ...], bool]:
    """把飞书占位符 `@_user_1` 换回可读的 `@名字`，并收集结构化 @ 信息。

    返回 `(text, mentions, is_all_mention)`。`@_all` 统一写成 `@all`，让下游
    `is_all_mention()` 与展示口径保持一致（设计 §3.4）。
    """
    mentions: list[InboundMention] = []
    is_all = False
    if not isinstance(raw_mentions, list):
        return text, (), False
    for item in raw_mentions:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        name = str(item.get("name") or "")
        identity = item.get("id") or {}
        open_id = str((identity or {}).get("open_id") or "")
        if open_id:
            mentions.append(InboundMention(external_user_id=open_id, name=name))
            if key and name:
                text = text.replace(key, f"@{name}")
            continue
        if key.lower() in ("@_all", "@all") or "all" in key.lower():
            is_all = True
            if key:
                text = text.replace(key, "@all")
    return text, tuple(mentions), is_all
