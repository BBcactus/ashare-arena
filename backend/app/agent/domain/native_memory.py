"""原生记忆能力三态的纯归一化（不探测、不猜测、不读用户文件）。

客户端原生记忆（如 CLI 自带的本地记忆）是否**支持**与是否**实际启用**是两件事，
事实只能来自各传输/适配器的只读探测上报（`listener/native_memory_probe.py`）：

- `supported`：`supported` / `unsupported` / `unknown`；
- `enabled`：`enabled` / `disabled` / `unknown`。

没有上报、上报格式不合法或探测不到可验证信号时一律 `unknown`——**不能按客户端名称推断**。
`reason` 只写短原因，不回传本机配置值、路径或凭据。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

NATIVE_MEMORY_SUPPORT_STATES = frozenset({"supported", "unsupported", "unknown"})
NATIVE_MEMORY_ENABLED_STATES = frozenset({"enabled", "disabled", "unknown"})
UNKNOWN_NATIVE_MEMORY_REASON = "客户端原生记忆没有适配器上报的事实，不能从客户端名称推断"
MAX_NATIVE_MEMORY_REASON_CHARS = 160


def unknown_native_memory(reason: str | None = None) -> dict[str, str]:
    """默认未知三态；可带一句不涉隐私的原因。"""
    text = " ".join((reason or UNKNOWN_NATIVE_MEMORY_REASON).split())
    return {
        "supported": "unknown",
        "enabled": "unknown",
        "reason": text[:MAX_NATIVE_MEMORY_REASON_CHARS],
    }


def normalize_native_memory(observed: object | None = None) -> dict[str, str]:
    """把适配器上报的观察值收口为 `{supported, enabled, reason}`。

    非法/缺失字段逐项回落 `unknown`；`unsupported + enabled` 这种矛盾组合也算未知，
    不让「不支持却已启用」这样的自述进入管理端展示。
    """
    if not isinstance(observed, Mapping):
        return unknown_native_memory()
    raw_supported = observed.get("supported")
    raw_enabled = observed.get("enabled")
    supported = (
        raw_supported.strip().lower()
        if isinstance(raw_supported, str) and raw_supported.strip()
        else "unknown"
    )
    enabled = (
        raw_enabled.strip().lower()
        if isinstance(raw_enabled, str) and raw_enabled.strip()
        else "unknown"
    )
    if supported not in NATIVE_MEMORY_SUPPORT_STATES:
        supported = "unknown"
    if enabled not in NATIVE_MEMORY_ENABLED_STATES:
        enabled = "unknown"
    if supported == "unsupported" and enabled == "enabled":
        supported = "unknown"
        enabled = "unknown"

    raw_reason: Any = observed.get("reason")
    reason = " ".join(raw_reason.split()) if isinstance(raw_reason, str) else ""
    if not reason:
        reason = (
            UNKNOWN_NATIVE_MEMORY_REASON
            if supported == "unknown" and enabled == "unknown"
            else "适配器未提供原因"
        )
    return {
        "supported": supported,
        "enabled": enabled,
        "reason": reason[:MAX_NATIVE_MEMORY_REASON_CHARS],
    }
