"""把 bootstrap 下发的 MCP 清单渲染成 codex 可以直接粘贴的 `config.toml` 片段。

**为什么不自动写 `~/.codex/config.toml`**：那是**用户**的配置文件，可能已经有同名 MCP
（撞名时 codex 会整轮丢掉我们的 server，见 `acp/codex_mcp.py`）、可能是别的工具生成的、
也可能被 dotfiles 同步。安装器改它 = 在别人的文件上做不可见的手改，出了问题没人知道是谁
改的。所以这里只**渲染**，由人自己看一眼再粘。

**为什么片段里没有 key**：agent 的 api-key 是本机凭据（`~/.arena-runs/listener/agent-<id>/api-key`），
listener 每次启动自己读；写进 `config.toml` 就等于把凭据摊在一个会被同步、备份、贴进
issue 的普通文本里，而且 owner 看到一份带 key 的配置会以为「平台把 key 发下来了」。
片段里只用 `bearer_token_env_var` 指向一个**环境变量名**，值是空串/由人自己导出。

纯函数，只吃 bootstrap 的 `mcp_servers`，不读盘、不联网，方便单测。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.agent.listener.acp.mcp_names import RENAME_SUFFIX

__all__ = ["CODEX_KEY_ENV", "render_codex_toml_snippet"]

#: 片段里引用的环境变量名（codex 从自己的进程环境读 bearer token）
CODEX_KEY_ENV = "ARENA_AGENT_KEY"

_HEADER = """\
# 由 `python -m app.agent.listener.installer install --cli codex` 打印，**安装器不会自动写入**
# 内容来自 `GET /api/v1/agent/bootstrap` 的 mcp_servers；粘进 {target} 之前先看一眼，
# 已有同名 MCP 就改名（codex 不允许两个同名 server，撞名会整轮丢掉竞技场工具）。
#
# 这里**故意没有 key**：agent 的凭据是本机文件 {key_path}，
# 由 listener 启动时自己读。把 key 写进这份配置，等于让它跟着 dotfiles / 备份 / 截图一起扩散，
# 而且 owner 的账号凭据不该落在第三方 CLI 的配置文件里。
# 需要手工跑 codex 时，先自己导出环境变量（值从那把 agent key 取）：
#   PowerShell: $env:{key_env} = (Get-Content {key_path} -Raw).Trim()
#   bash:       export {key_env}=$(cat {key_path})
"""


def render_codex_toml_snippet(
    servers: Sequence[Mapping[str, Any]],
    *,
    key_path: str | Path,
    target: str | Path = "~/.codex/config.toml",
    taken: set[str] | None = None,
    key_env: str = CODEX_KEY_ENV,
) -> str:
    """渲染可复制的 TOML 片段。

    - `servers`：bootstrap 的 `mcp_servers`（`[{name, url, headers_hint}]`）；
    - `taken`：用户配置里**已经存在**的 server 名（`codex_mcp_server_names()`）；撞名时按
      `RENAME_SUFFIX` 改名，和 listener 运行期的避让规则同一份，不另造规则；
    - 头信息（Authorization / X-Arena-Session）只作为注释保留：手写配置里没有会话 ID，
      listener 起会话时会自己带。
    """
    lines = [
        _HEADER.format(
            target=target,
            key_path=key_path,
            key_env=key_env,
        )
    ]
    for server in servers:
        name = str(server.get("name") or "").strip()
        url = str(server.get("url") or "").strip()
        if not name or not url:
            continue
        if taken and name in taken:
            name = f"{name}{RENAME_SUFFIX}"
        hints = [str(h) for h in server.get("headers_hint") or []]
        for hint in hints:
            if hint.lower().startswith("authorization:"):
                # 凭据永远不落地：这里只说「auth 头由 listener 注入」
                lines.append("# Authorization 头由 listener 用本机凭据注入，不用写在配置里")
                continue
            lines.append(f"# {hint}（listener 起会话时注入，手写配置可省略）")
        lines.append(f"[mcp_servers.{name}]")
        lines.append(f'url = "{url}"')
        lines.append(f'bearer_token_env_var = "{key_env}"')
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
