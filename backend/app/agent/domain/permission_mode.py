"""逐 Agent 的 ACP 权限档位（provider-aware，不跨 provider 假定同义）。

所有本地 Agent 默认请求 **full**（用户自己的本地 Agent）：Claude 用 adapter 公开的
`bypassPermissions`，Codex 用 `agent-full-access`。服务端只存 owner 的显式覆盖值；
有效请求值由 `permission_mode_state` 统一给出。真正是否生效由 listener 在
`session/new|resume` 返回的 `modes.availableModes` 里校验并调用 `session/set_mode`：

- adapter 广告 full 且 `set_mode` 返回确认 → 真生效；
- 默认 full 未被广告（例如 adapter 本机设置禁用了 bypass）→ 只能降级到该 adapter
  广告的最宽模式，并如实标 `partial`，不伪装成 full；
- 显式选择的档位未被广告 → listener fail-closed；
- DSH ACP adapter 不广告任何权限模式，只能依赖 `request_permission` 选项里**明确
  存在**的 allow，才自动选最宽 allow（`partial`）；没有 allow 选项即取消，不伪造。

档位不是提示词：不写进 system prompt，不由 prompt 文本执行；也不越过服务端交易硬闸
（trading_enabled / 账户归属 / mandate / 风控 / autoexec）。
"""

from __future__ import annotations

from typing import Any

PERMISSION_MODE_CONFIG_KEY = "agent.permission_mode"
PERMISSION_MODE_DESCRIPTION = (
    "逐 agent 的 ACP 权限档位显式覆盖（provider 原生模式 id）；缺行 = 默认 full。"
    "运行时由 ACP adapter 广告的 availableModes 校验并 session/set_mode 生效。"
)
#: 各 provider 的 full 模式真实 option id（官方 adapter 公开 id，不跨 provider 换算）。
FULL_PERMISSION_MODES: dict[str, str] = {
    "claude": "bypassPermissions",
    "codex": "agent-full-access",
}


def _opt(value: str, label: str, description: str, risk: str) -> dict[str, str]:
    return {"value": value, "label": label, "description": description, "risk": risk}


#: provider 级公开模式目录。语义按 provider 分别描述，**不可互相换算**。
PROVIDER_MODES: dict[str, tuple[dict[str, str], ...]] = {
    "claude": (
        _opt("default", "Manual", "每次改动前询问", "ask"),
        _opt("acceptEdits", "Accept edits", "自动接受文件编辑", "edits"),
        _opt("plan", "Plan", "先给出计划再改动", "plan"),
        _opt("auto", "Auto", "由 Claude 判断权限决定（受 adapter 设置约束）", "auto"),
        _opt(
            "bypassPermissions", "Bypass permissions", "接受全部权限（受 adapter 设置约束）", "full"
        ),
    ),
    "codex": (
        _opt("read-only", "Read-only", "只读沙箱；不写文件、不出网", "read"),
        _opt("workspace-write", "Workspace access", "可写工作区；工作区外/联网仍需询问", "edits"),
        _opt("agent", "Auto review", "仅对可能不安全的动作询问（自动审查）", "auto"),
        _opt(
            "agent-full-access", "Full access", "完整访问；不再询问（受 requirements 约束）", "full"
        ),
    ),
}
# DSH 显式无模式（不是「还没实现」）：只能依赖 request_permission 显式 allow。
PROVIDER_UNSUPPORTED_REASON = {
    "dsh": (
        "DSH ACP adapter (0.3.0-rc.3) 不广告权限模式（无 modes / set_mode）；"
        "工具授权仅在 request_permission 明确提供 allow 选项时自动选最宽 allow（partial）"
    ),
}
UNSUPPORTED_REASON = "该执行端没有可用的 ACP 权限模式"

#: provider 级权限生效方式（用于 Admin/设置页如实展示，不冒充模式）
PROVIDER_ENFORCEMENT: dict[str, str] = {
    "claude": "acp_session_mode",
    "codex": "acp_session_mode",
    "dsh": "acp_request_permission_widest_allow",
}
#: 无 mode provider 的真实能力等级：partial = 仅逐请求 allow，unsupported = 完全没有
PROVIDER_UNSUPPORTED_STATUS: dict[str, str] = {"dsh": "partial"}


def default_permission_mode(engine: str | None) -> str | None:
    """默认请求的 full 模式 id；无 mode 的 provider 返回 None（不虚构）。"""
    return FULL_PERMISSION_MODES.get(str(engine or ""))


def mode_catalog(engine: str | None) -> dict[str, Any]:
    """给 owner / Admin 的 provider-aware 选项（只读描述，不声称已强制）。"""
    key = str(engine or "")
    if key in PROVIDER_UNSUPPORTED_REASON:
        return {
            "supported": False,
            "provider": key,
            "options": [],
            "default_mode": None,
            "status": PROVIDER_UNSUPPORTED_STATUS.get(key, "unsupported"),
            "enforcement": PROVIDER_ENFORCEMENT.get(key, ""),
            "reason": PROVIDER_UNSUPPORTED_REASON[key],
        }
    options = PROVIDER_MODES.get(key)
    if not options:
        return {
            "supported": False,
            "provider": key,
            "options": [],
            "default_mode": None,
            "status": "unsupported",
            "enforcement": "",
            "reason": f"执行端 {key or '未指定'} 未登记 ACP 权限模式",
        }
    return {
        "supported": True,
        "provider": key,
        "options": list(options),
        "default_mode": default_permission_mode(key),
        "status": "supported",
        "enforcement": PROVIDER_ENFORCEMENT.get(key, "acp_session_mode"),
        "reason": "选项为 provider 原生模式；实际是否生效由 adapter 在会话建立时校验",
    }


def permission_mode_state(engine: str | None, mode: str | None) -> dict[str, Any]:
    """owner / Admin 读到的有效态：provider 目录 + 当前请求值 + 来源 + 由谁强制。

    `value` 是**有效请求值**：有显式配置取配置，否则取 provider 默认 full。
    真正是否生效由 listener 在会话建立时按 adapter `availableModes` 校验；
    这里不把「已选/默认」冒充「已由服务端强制」，所以同时给出 `source` 与 `status`。
    """
    catalog = mode_catalog(engine)
    supported = bool(catalog["supported"])
    explicit = (
        mode.strip()
        if isinstance(mode, str)
        and mode.strip()
        and supported
        and mode.strip() in allowed_mode_values(engine)
        else None
    )
    if supported:
        value = explicit or catalog["default_mode"]
        source = "agent" if explicit else "default"
        status = "configured" if explicit else "default"
    else:
        value = None
        source = "unsupported"
        status = str(catalog.get("status") or "unsupported")
    return {
        **catalog,
        "value": value,
        "configured": explicit is not None,
        "source": source,
        "status": status,
        # 是否真正生效只能由 listener 会话建立后确认；这里标注约定的生效通道。
        "enforced_by": "acp_adapter_session_mode" if supported else "",
    }


def allowed_mode_values(engine: str | None) -> frozenset[str]:
    return frozenset(o["value"] for o in (mode_catalog(engine).get("options") or ()))


def validate_permission_mode(engine: str | None, mode: str | None) -> str | None:
    """校验/归一 owner 的选择；`None/空串` 表示清除显式覆盖（回默认 full）。"""
    normalized = (mode or "").strip()
    if not normalized:
        return None
    catalog = mode_catalog(engine)
    if not catalog["supported"]:
        raise ValueError(catalog["reason"])
    if normalized not in allowed_mode_values(engine):
        allowed = ", ".join(sorted(allowed_mode_values(engine)))
        raise ValueError(f"模式 {normalized!r} 不在 {engine} 的可用档位内（{allowed}）")
    return normalized


__all__ = [
    "FULL_PERMISSION_MODES",
    "PERMISSION_MODE_CONFIG_KEY",
    "PERMISSION_MODE_DESCRIPTION",
    "PROVIDER_ENFORCEMENT",
    "PROVIDER_MODES",
    "PROVIDER_UNSUPPORTED_REASON",
    "PROVIDER_UNSUPPORTED_STATUS",
    "allowed_mode_values",
    "default_permission_mode",
    "mode_catalog",
    "permission_mode_state",
    "validate_permission_mode",
]
