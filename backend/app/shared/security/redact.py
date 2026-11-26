"""出网调用的脱敏（S3）：审计里保留「去了哪」，不保留密钥。

两条路径：

- `redact_url()`：WebFetch 的 URL——query 里的敏感键（`api_key/token/secret/…`）
  改成 `***`，其余参数原样保留，排查时仍能看出打了哪个接口；
- `redact_text()`：WebSearch 的 query 或自由文本——把 `key=value` / `key: value` /
  `"key": "value"` 形态的敏感键值打码。

纯函数，无网络无 IO；审计与单测共用。
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

#: 敏感键（含子串匹配，`access_token` / `x-api-key` / `session_id` 都命中）。
_SENSITIVE_KEY = re.compile(
    r"(?i)(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token"
    r"|token|secret|password|passwd|pwd|authorization|auth|credential"
    r"|signature|sig|cookie|session[_-]?id|session)"
)

#: `key=value` / `key: value` / `"key": "value"` 里的值部分（不含空白与常见分隔符）。
_SENSITIVE_KV = re.compile(
    r"(?i)((?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token"
    r"|token|secret|password|passwd|pwd|authorization|auth|credential"
    r"|signature|sig|cookie|session[_-]?id|session)[\"']?\s*[:=]\s*[\"']?)"
    r"([^\s\"',}&]{1,})"
)

_MASK = "***"


def redact_text(text: str) -> str:
    """把文本里敏感键的值打码；没有敏感键时原样返回。"""
    if not text:
        return ""
    return _SENSITIVE_KV.sub(lambda match: f"{match.group(1)}{_MASK}", text)


def redact_url(url: str) -> str:
    """URL 脱敏：query 敏感键与 userinfo 密码打码，其余保持可读。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return redact_text(raw)

    query = ""
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        redacted = [
            (key, _MASK if _SENSITIVE_KEY.search(key) else value) for key, value in pairs
        ]
        query = urlencode(redacted, doseq=True)

    netloc = parts.netloc
    if parts.password:
        # `user:pass@host` → `user:***@host`
        userinfo, _, hostpart = netloc.rpartition("@")
        user = userinfo.split(":", 1)[0]
        netloc = f"{user}:{_MASK}@{hostpart}"

    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    # 兜底：URL 里可能夹着未编码的 `token=...` 文本
    return redact_text(rebuilt)


def egress_target(tool_input: object) -> str:
    """从工具入参里取「出网目标」并脱敏（URL 优先，其次 query）。"""
    if isinstance(tool_input, Mapping):
        url = tool_input.get("url") or tool_input.get("href")
        if isinstance(url, str) and url.strip():
            return redact_url(url)
        for key in ("query", "q", "search_query"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return redact_text(value)
    if isinstance(tool_input, str):
        return redact_text(tool_input)
    return ""


__all__ = ["egress_target", "redact_text", "redact_url"]
