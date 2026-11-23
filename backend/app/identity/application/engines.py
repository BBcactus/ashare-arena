"""接入文档支持的执行端清单（决定 `install.md` 里的 MCP 写法与 listener `--cli`）。

与 `agent.engine` 刻意分开：那份是「这个 agent 绑在哪个执行端」，取值
`claude/codex/dsh/workbuddy/other`；这份是「接入文档怎么写」，多出 `qwen` / `opencode`。
两边目前只有 `claude/codex/dsh` 重叠，**别合并**——合并会让「文档支持」和「listener
能唤起」互相绑死。

放在 application 层而不是 api 层：`onboarding.connect_info` 也要用这份清单拼
`urls.per_client`，而 application 不能 import api（DDD 依赖单向）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.shared.kernel.agent_naming import mcp_server_name

Engine = Literal["claude", "codex", "qwen", "dsh", "opencode"]

#: 文档里的 apikey 永远留占位符（明文只在签发响应里出现一次，见 `docs/security.md`）。
APIKEY_PLACEHOLDER = "<apikey>"


@dataclass(frozen=True, slots=True)
class EngineMeta:
    """一个执行端：显示名、CLI 命令名、URL 里的 slug、MCP 配置落在哪。"""

    label: str
    bin: str
    slug: str
    config_path: str


ENGINES: dict[str, EngineMeta] = {
    "claude": EngineMeta(
        label="Claude Code",
        bin="claude",
        slug="claude-code",
        config_path="~/.claude.json（或项目下 .mcp.json）",
    ),
    "codex": EngineMeta(
        label="Codex CLI",
        bin="codex",
        slug="codex",
        config_path="~/.codex/config.toml",
    ),
    "qwen": EngineMeta(
        label="Qwen Code",
        bin="qwen",
        slug="qwen",
        config_path="~/.qwen/settings.json",
    ),
    "dsh": EngineMeta(
        label="DSH",
        bin="dsh",
        slug="dsh",
        config_path="见 DSH 文档的 MCP server 配置",
    ),
    "opencode": EngineMeta(
        label="OpenCode",
        bin="opencode",
        slug="opencode",
        config_path="~/.config/opencode/opencode.json",
    ),
}

#: URL slug → 内部引擎名（`claude-code` → `claude`）。
SLUG_TO_ENGINE: dict[str, str] = {meta.slug: name for name, meta in ENGINES.items()}


def mcp_config_for(
    engine: str,
    base_url: str,
    *,
    apikey: str = APIKEY_PLACEHOLDER,
    server_name: str = mcp_server_name(None),
) -> dict[str, object]:
    """该引擎的远程 MCP 配置（Streamable HTTP，接入方不需要本项目源码）。

    只返回**该引擎真实认的字段**：Codex 是 TOML 的 `[mcp_servers.*]`（这里给 dict，
    渲染成 TOML 由调用方做），OpenCode 用 `mcp` 段 + `type: remote`，其余用
    `mcpServers` + `type: http`。服务名默认是占位符 `arena-agent-<agent>`，
    真实调用必须传 `mcp_server_name(agent.id)`——同名 server 会覆盖前一个 agent 的 key。
    """
    base = base_url.rstrip("/")
    url = f"{base}/mcp"
    authorization = f"Bearer {apikey}"
    if engine == "codex":
        return {
            "mcp_servers": {
                server_name: {"url": url, "http_headers": {"Authorization": authorization}},
            }
        }
    if engine == "opencode":
        return {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                server_name: {
                    "type": "remote",
                    "url": url,
                    "headers": {"Authorization": authorization},
                    "enabled": True,
                }
            },
        }
    return {
        "mcpServers": {
            server_name: {
                "type": "http",
                "url": url,
                "headers": {"Authorization": authorization},
            }
        }
    }
