"""本地工具权限开关（item 242）：默认全放行，服务端留一个总闸。

owner 2026-11-26 拍板：「直接全放行就好了。不要搞那么多限制……都是用户自己添加的
agent」。所以平台不再按工具类别拒绝文件/命令/联网能力，只在配置中心留一个**全局**
开关（`agent.local_tools_allowed`），关掉才回到旧行为（ACP 按 kind 拒、CLI 拼
`--disallowedTools`）。为什么是全局而不是 per-agent：见
`docs/design/agent-capabilities.md` 的「决策记录（2026-11-26）」。

这个模块是纯领域常量与纯函数：服务端（`/agent/me`）与 listener（ACP gate / CLI 参数）
读同一份键名与默认值，避免两边漂成两个开关。
"""
from __future__ import annotations

#: 配置中心的键（scope=global）。必须过 `app/system/domain/config.py` 的 `validate_key`。
LOCAL_TOOLS_CONFIG_KEY = "agent.local_tools_allowed"

#: 缺行时的默认值：放行。配置表是「覆盖」，代码默认才是兜底。
LOCAL_TOOLS_DEFAULT = True

#: 配置中心页面上的说明（首次创建那一行时写进去）。
LOCAL_TOOLS_CONFIG_DESCRIPTION = (
    "agent 在本机使用本地工具（读写文件 / 执行命令 / 联网）的总开关："
    "true=放行（默认），false=全禁。只影响 listener 的执行端，不影响 MCP 工具。"
)

#: 关闭时给 agent/owner 看的明确指路（替代 adapter 报的 `input must be a string`）。
LOCAL_TOOLS_DISABLED_HINT = (
    "本地工具已被服务端关闭（配置中心 agent.local_tools_allowed=false），"
    "不是工具坏了：需要本机文件 / 命令 / 联网能力时，请 owner 在管理端配置中心打开。"
)


def resolve_local_tools_allowed(
    value: object, *, default: bool = LOCAL_TOOLS_DEFAULT
) -> bool:
    """配置值 → 是否放行。

    只认 JSON 布尔；`"false"` / `0` / `null` 这类「看起来像」的值不猜——猜错会把
    全放行悄悄变成全禁（或反过来）。非布尔由调用方回落 `default` 并记 warning。
    """
    return value if isinstance(value, bool) else default


__all__ = [
    "LOCAL_TOOLS_CONFIG_DESCRIPTION",
    "LOCAL_TOOLS_CONFIG_KEY",
    "LOCAL_TOOLS_DEFAULT",
    "LOCAL_TOOLS_DISABLED_HINT",
    "resolve_local_tools_allowed",
]
