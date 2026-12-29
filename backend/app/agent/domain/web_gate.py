"""出网总闸（S3）：每个 agent 一个开关，默认开。

`agent.local_tools_allowed`（item 242）管的是「本机能力」；web 不一样——它是**唯一能
把 workspace 内容送出去的通道**，所以从本地工具闸里单独拆出来，由 owner 逐 agent 决定
（片 D，2026-12-05 owner 拍板：默认开，存量跟随原全局值迁移一次）。

下放之后**没有**放宽安全边界：出网调用仍要过 `listener/acp/transport.py` 的目标级 SSRF
检查（内网 / 云元数据 169.254.169.254 一律拒），也仍然逐条落审计
（`application/turns.py` 的 `is_web_tool_name`）。开关只决定「这个 agent 能不能出网」，
不决定「能出到哪里」。

这个模块是纯领域常量与纯函数：服务端（`/agent/me`）、listener（ACP gate / CLI 参数）
与审计（tool_call 事件识别）读同一份键名、默认值与工具名，避免三处漂成三个开关。
配置行落在 `config` 表：`(key='agent.allow_web', scope=<agent id>)`，缺行 = 默认开。
"""
from __future__ import annotations

import re
from uuid import UUID

#: 配置中心的键；scope 是 agent id（`config` 表 `(key, scope)` 唯一）。
#: 必须过 `app/system/domain/config.py` 的 `validate_key`。
WEB_CONFIG_KEY = "agent.allow_web"

#: 缺行时的默认值：开启。配置表是「覆盖」，代码默认才是兜底；新 agent 不写行即默认开。
WEB_CONFIG_DEFAULT = True

#: 配置中心 / 审计里的说明（写 per-agent 行时带上）。
WEB_CONFIG_DESCRIPTION = (
    "单个 agent 的出网（WebSearch / WebFetch / codex web_search）开关："
    "true=允许（默认），false=关闭。关闭时本机读写/命令照常，只断出网；"
    "出网调用仍受目标级 SSRF 检查约束，并全部落审计。"
)

#: 关闭时给 agent/owner 看的明确指路（替代 adapter 的通用报错）。
WEB_DISABLED_HINT = (
    "这个 agent 的出网已被 owner 关闭（agent 自己的联网开关 agent.allow_web=false），"
    "不是工具坏了：需要 WebSearch / WebFetch 时，请 owner 在 agent 设置里打开联网。"
)

#: 归一化后的 web 工具名（claude 的 WebSearch / WebFetch，小写）。
WEB_TOOL_NAMES: frozenset[str] = frozenset({"websearch", "webfetch"})


def web_config_scope(agent_id: UUID | str) -> str:
    """配置行的 scope：agent id 的字符串形式（UUID 36 字符，符合 `validate_scope`）。"""
    return str(agent_id)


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

    只认 JSON 布尔；`"true"` / `1` / `null` 这类「看起来像」的值不猜——猜错会把开关
    悄悄翻到反方向。非布尔由调用方回落 `default` 并记 warning。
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
    "web_config_scope",
]
