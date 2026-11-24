"""codex 自带同名 MCP 时的改名避让。

codex-acp 起会话时会把 `session/new` 传来的 `mcpServers` 交给 codex，而 codex **不允许**
配置里出现两个同名 MCP：用户 `~/.codex/config.toml` 里已经有 `mcp_servers.ashare-arena`
（注册竞技场之外的用途，例如另一次安装），我们这一份就会被丢掉，整轮回一条

    [codex-acp] MCP server ashare-arena was not started, because the Codex config
    already defines an MCP server with this name.

agent 于是没有 `order_place` / `quote` 这些工具，只在对话里看到一条红色失败卡。

改法保守：**只改名、不动 codex 的配置**。撞名时本轮把我们的 server 改成
`<name>-agent` 再传（凭据跟着新名字走，agent 这轮工具齐全）；新名字也已存在时，退化为
「本轮不挂 MCP + 一行 progress」，让人知道为什么没有工具，而不是猜。

读配置全程容错：文件不存在 / TOML 解析失败 / 没有 `tomllib`，一律按「没有冲突」处理，
绝不让这一步挡掉本轮对话（拿不准的时候，宁可维持原样）。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.agent.listener.acp.mcp_names import RENAME_SUFFIX
from app.agent.listener.usage import CLI_CODEX

logger = logging.getLogger(__name__)

#: codex 配置里 MCP 声明的表名（`[mcp_servers.<name>]` / `mcp_servers = { ... }`）
MCP_TABLE = "mcp_servers"

#: 撞名时给我们的 server 加的后缀（真源在 `mcp_names.py`，这里保留旧导入名）
__all__ = [
    "MAX_NOTICE_CHARS",
    "MCP_TABLE",
    "RENAME_SUFFIX",
    "avoid_mcp_name_conflict",
    "codex_config_path",
    "codex_mcp_server_names",
]

#: 单条 progress 文案上限：进度只看一行，太长会被 TurnWriter 截断丢失后缀
MAX_NOTICE_CHARS = 300


def codex_config_path(home: str | Path | None = None) -> Path:
    """codex 配置文件路径：显式 `home` > `CODEX_HOME` > `~/.codex`。"""
    base = Path(home) if home is not None else Path(
        os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    )
    return base / "config.toml"


def codex_mcp_server_names(home: str | Path | None = None) -> set[str] | None:
    """读 codex 配置里已声明的 MCP 名字。

    返回 `None` 表示「读不出来」（没文件 / TOML 非法 / 环境没有 `tomllib`）——调用方按
    没有冲突处理；返回空集合表示读到了配置但没有 MCP。
    """
    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python < 3.11 才有这一支
        return None
    path = codex_config_path(home)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, ValueError):
        # 文件不存在 / 权限 / TOML 语法错（tomllib.TOMLDecodeError 是 ValueError 子类）
        return None
    table = data.get(MCP_TABLE)
    if not isinstance(table, Mapping):
        return None
    return {str(name) for name in table}


def avoid_mcp_name_conflict(
    servers: Sequence[Mapping[str, Any]],
    *,
    cli: str,
    home: str | Path | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """codex 撞名时改名（或舍弃），返回 `(要传的 servers, 一行 progress 文案)`。

    只有 codex 需要这一步：claude 的 adapter 不会因为同名而拒绝我们的 server。
    没冲突时原样返回、文案为空。
    """
    resolved = [dict(server) for server in servers]
    if cli != CLI_CODEX or not resolved:
        return resolved, ""
    existing = codex_mcp_server_names(home)
    if not existing:
        return resolved, ""

    kept: list[dict[str, Any]] = []
    notices: list[str] = []
    for server in resolved:
        name = str(server.get("name") or "")
        if not name or name not in existing:
            kept.append(server)
            continue
        renamed = f"{name}{RENAME_SUFFIX}"
        if renamed in existing:
            notices.append(
                f"检测到 codex 自带同名 MCP（{name}、{renamed}），本轮不挂竞技场工具"
            )
            continue
        server["name"] = renamed
        kept.append(server)
        notices.append(
            f"检测到 codex 自带同名 MCP {name}，本轮改用 {renamed} 以带上本 agent 的凭据"
        )

    if not notices:
        return resolved, ""
    message = "；".join(notices)
    if len(message) > MAX_NOTICE_CHARS:
        message = f"{message[: MAX_NOTICE_CHARS - 1]}…"
    logger.info("codex MCP 撞名处理：%s", message)
    return kept, message
