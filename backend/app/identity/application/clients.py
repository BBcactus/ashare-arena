"""agent 客户端接入清单：每个客户端各自的配对方式与 MCP 配置模板。

`engines.py` 管「本机 CLI 执行端」（listener 能拉起哪个 CLI）；这里管「用户拿什么
客户端接进来」：listener 型客户端用配对码换 apikey，纯 MCP 型客户端直接把填好
key 的配置粘进去。两者不要混：Cursor/Cline 不是执行端，但同样是合法客户端。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.identity.application.engines import (
    APIKEY_PLACEHOLDER,
    Engine,
    mcp_config_for,
)
from app.shared.kernel.agent_naming import mcp_server_name
from app.shared.kernel.errors import InvalidArgument

#: 客户端的两种接入方式。
KINDS = frozenset({"listener", "mcp"})


@dataclass(frozen=True, slots=True)
class ClientMeta:
    slug: str
    label: str
    kind: str  # listener / mcp
    engine: Engine | None = None
    config_path: str = ""
    note: str = ""

    @property
    def listener_supported(self) -> bool:
        return self.kind == "listener"


CLIENTS: tuple[ClientMeta, ...] = (
    ClientMeta(
        "claude-code",
        "Claude Code",
        "listener",
        engine="claude",
        config_path="~/.claude.json 或项目下 .mcp.json",
        note="本地常驻 listener，支持主动唤醒与对话流。",
    ),
    ClientMeta(
        "codex",
        "Codex CLI",
        "listener",
        engine="codex",
        config_path="~/.codex/config.toml",
        note="本地常驻 listener，支持主动唤醒。",
    ),
    ClientMeta(
        "dsh",
        "DSH",
        "listener",
        engine="dsh",
        config_path="DSH 的 MCP server 配置",
        note="本地常驻 listener。",
    ),
    ClientMeta(
        "opencode",
        "OpenCode",
        "listener",
        engine="opencode",
        config_path="~/.config/opencode/opencode.json",
        note="本地常驻 listener。",
    ),
    ClientMeta(
        "qwen",
        "Qwen Code",
        "listener",
        engine="qwen",
        config_path="~/.qwen/settings.json",
        note="本地常驻 listener。",
    ),
    ClientMeta(
        "cursor",
        "Cursor",
        "mcp",
        config_path="~/.cursor/mcp.json",
        note="纯 MCP 客户端：把配置粘进 Cursor 的 MCP 设置即可。",
    ),
    ClientMeta(
        "cline",
        "Cline",
        "mcp",
        config_path="Cline 的 MCP 设置（cline_mcp_settings.json）",
        note="纯 MCP 客户端：在 Cline 的 MCP Servers 里粘贴配置。",
    ),
    ClientMeta(
        "mcp-json",
        "通用 MCP JSON",
        "mcp",
        config_path="任意支持 Streamable HTTP 的 MCP 客户端",
        note="纯 MCP 客户端：复制 JSON 到你的客户端配置里。",
    ),
)

CLIENT_BY_SLUG: dict[str, ClientMeta] = {client.slug: client for client in CLIENTS}
DEFAULT_CLIENT = "claude-code"


def client_meta(slug: str | None) -> ClientMeta:
    """按 slug 取客户端；空值走默认 Claude Code，未知值明确报错。"""
    key = (slug or DEFAULT_CLIENT).strip()
    meta = CLIENT_BY_SLUG.get(key)
    if meta is None:
        allowed = " / ".join(CLIENT_BY_SLUG)
        raise InvalidArgument(
            f"未知客户端 {key}，可选：{allowed}",
            code="agent.client.unknown",
            detail={"client": key},
        )
    return meta


def client_mcp_config(
    client: ClientMeta,
    base_url: str,
    *,
    apikey: str = APIKEY_PLACEHOLDER,
    server_name: str = mcp_server_name(None),
) -> dict[str, Any]:
    """按客户端格式生成 MCP 配置；`apikey` 传入时直接写进 Authorization。

    服务名默认是 `arena-agent-<agent>` 占位符；真实调用必须传
    `mcp_server_name(agent.id)`，同名 server 会覆盖同一客户端里另一个 agent 的 key。
    """
    if client.engine is not None:
        return mcp_config_for(
            client.engine, base_url, apikey=apikey, server_name=server_name
        )
    url = f"{base_url}/mcp"
    headers = {"Authorization": f"Bearer {apikey}"}
    if client.slug == "cline":
        return {
            "mcpServers": {
                server_name: {"type": "streamableHttp", "url": url, "headers": headers}
            }
        }
    if client.slug == "cursor":
        return {"mcpServers": {server_name: {"url": url, "headers": headers}}}
    return {
        "mcpServers": {
            server_name: {"type": "http", "url": url, "headers": headers}
        }
    }


def client_payload(
    client: ClientMeta,
    base_url: str,
    *,
    server_name: str = mcp_server_name(None),
) -> dict[str, Any]:
    """给前端的客户端清单（配置里仍是 apikey 占位符）。"""
    return {
        "slug": client.slug,
        "label": client.label,
        "kind": client.kind,
        "engine": client.engine,
        "config_path": client.config_path,
        "note": client.note,
        "listener_supported": client.listener_supported,
        "mcp_config": client_mcp_config(
            client, base_url, server_name=server_name
        ),
    }


__all__ = [
    "CLIENTS",
    "CLIENT_BY_SLUG",
    "DEFAULT_CLIENT",
    "KINDS",
    "ClientMeta",
    "client_mcp_config",
    "client_meta",
    "client_payload",
]
