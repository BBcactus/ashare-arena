"""出网总闸（S3）：默认关，服务端一行打开。

`agent.local_tools_allowed`（item 242）管的是「本机能力」；web 不一样——它是**唯一能
把 workspace 内容送出去的通道**，所以从本地工具闸里单独拆出来，默认关。owner
2026-11-26 的口径：「WebSearch 默认关、安装时显式开」。

这个模块是纯领域常量与纯函数：服务端（`/agent/me`）、listener（ACP gate / CLI 参数）
与审计（tool_call 事件识别）读同一份键名、默认值与工具名，避免三处漂成三个开关。
为什么是全局而不是 per-agent：与 `local_tools_allowed` 同理，出网是部署/安全边界，
不是角色能力。
"""
from __future__ import annotations

import re

#: 配置中心的键（scope=global）。必须过 `app/system/domain/config.py` 的 `validate_key`。
WEB_CONFIG_KEY = "agent.allow_web"

#: 缺行时的默认值：关闭。配置表是「覆盖」，代码默认才是兜底。
WEB_CONFIG_DEFAULT = False

#: 配置中心页面上的说明（首次创建那一行时写进去）。
WEB_CONFIG_DESCRIPTION = (
    "agent 出网（WebSearch / WebFetch / codex web_search）的总开关："
    "false=关闭（默认），true=允许。关闭时本机读写/命令照常，只断出网；"
    "所有出网调用都会落审计。"
)

#: 关闭时给 agent/owner 看的明确指路（替代 adapter 的通用报错）。
WEB_DISABLED_HINT = (
    "出网能力已被服务端关闭（配置中心 agent.allow_web=false），不是工具坏了："
    "需要 WebSearch / WebFetch 时，请 owner 在管理端配置中心打开。"
)

#: 归一化后的 web 工具名（claude 的 WebSearch / WebFetch，小写）。
WEB_TOOL_NAMES: frozenset[str] = frozenset({"websearch", "webfetch"})


def normalize_web_tool_name(name: str) -> str:
    """工具名归一化：去掉 MCP/前缀、点号换下划线、转小写。

    与 `listener/runner.py` 的 `normalize_tool_name` 同口径；这里单独实现是为了让
    domain 不依赖 listener（审计与 ACP gate 都要用，domain 是唯一的共同落点）。
    """
    tail = (name or "").rsplit("__", 1)[-1].strip()
    return tail.replace(".", "_").lower()


def is_web_tool_name(name: str) -> bool:
    """这个工具名是不是出网工具（WebSearch / WebFetch）。

    兼容三种写法：原始名 `WebFetch`；带 provider 前缀 `claude.WebSearch`；
    ACP title 描述 `WebFetch: https://…`（与 `_matches_disallowed` 的词首口径一致）。
    """
    low = (name or "").strip().lower()
    if not low:
        return False
    if low in WEB_TOOL_NAMES:
        return True
    if re.search(r"(?:^|[._/:])web(?:search|fetch)$", low):
        return True
    return low.startswith(("websearch ", "websearch:", "webfetch ", "webfetch:"))


def resolve_web_allowed(value: object, *, default: bool = WEB_CONFIG_DEFAULT) -> bool:
    """配置值 → 是否允许出网。

    只认 JSON 布尔；`"true"` / `1` / `null` 这类「看起来像」的值不猜——猜错会把
    「默认关闭」悄悄变成「默认开放」。非布尔由调用方回落 `default` 并记 warning。
    """
    return value if isinstance(value, bool) else default


__all__ = [
    "WEB_CONFIG_DEFAULT",
    "WEB_CONFIG_DESCRIPTION",
    "WEB_CONFIG_KEY",
    "WEB_DISABLED_HINT",
    "WEB_TOOL_NAMES",
    "is_web_tool_name",
    "normalize_web_tool_name",
    "resolve_web_allowed",
]
