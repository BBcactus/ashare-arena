"""同一台机器上多个 agent 的命名与落盘位置（唯一事实来源）。

owner 的要求（2026-11-24）：两个 agent 接同一个 Claude Code / Codex 时，后装的不能把
先装的配置和 apikey 覆盖掉。所以凡是「按 agent 区分」的字符串都从这里生成：

    会话/密钥目录   ~/.arena-runs/agent-<id>/
    apikey 文件     ~/.arena-runs/agent-<id>/api-key      （0600）
    安装产物目录    ~/.arena-runs/listener/agent-<id>/    （installer.py）
    分发安装目录    ~/.arena/listener/agent-<id>/         （install-listener.ps1/.sh）
    MCP server 名   arena-agent-<id>
    环境变量        ARENA_API_KEY_AGENT_<UUID的32位小写十六进制>
    计划任务        ArenaAgentListener-<id>
    systemd 单元    arena-listener-<id>.service

服务端生成文档、安装器、分发脚本、listener 运行时都调这里，禁止各自拼字符串——
一旦两处拼法不一致，就会出现「后装的把先装的 key 覆盖了」这种最难查的故障。
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

#: 会话工作目录与密钥的父目录
RUNS_DIR = ".arena-runs"
#: 分发脚本的安装根目录（与 installer.py 分开：一个给用户机器，一个给本仓库开发者）
DIST_ROOT = ".arena/listener"
#: installer.py 的安装产物父目录
INSTALLER_ROOT = ".arena-runs/listener"
#: apikey 文件名（放在 workdir 内，天然按 agent 隔离）
KEY_FILE_NAME = "api-key"
#: 迁移前无 agent 后缀的计划任务 / systemd 单元名，只用于识别老实例
LEGACY_TASK_NAME = "ArenaAgentListener"
LEGACY_UNIT_NAME = "arena-listener.service"


def canonical_agent_id(value: str | UUID) -> str:
    """在拼工作目录、任务名或环境变量前，把 agent UUID 转成规范形式。"""
    try:
        parsed = UUID(str(value))
    except ValueError as exc:
        raise ValueError("agent_id 必须是 UUID") from exc
    if str(value).lower() != str(parsed):
        raise ValueError("agent_id 必须是带连字符的完整 UUID")
    return str(parsed)


def agent_slug(agent_id: str | UUID | None) -> str:
    """`agent-<uuid>`；没有 id 时退回 `agent-default`（只给兼容路径用）。"""
    return f"agent-{canonical_agent_id(agent_id)}" if agent_id else "agent-default"


def workdir_for(agent_id: str | UUID | None, home: Path | None = None) -> Path:
    """会话工作目录，也是 apikey 文件的父目录。"""
    return (home or Path.home()) / RUNS_DIR / agent_slug(agent_id)


def key_path_for(agent_id: str | UUID | None, home: Path | None = None) -> Path:
    """apikey 落盘位置：workdir 内，一个 agent 一份，绝不共享。"""
    return workdir_for(agent_id, home) / KEY_FILE_NAME


def installer_home_for(agent_id: str | UUID | None, home: Path | None = None) -> Path:
    """installer.py 的安装产物目录（run 脚本 / install.json / 日志）。"""
    return (home or Path.home()) / INSTALLER_ROOT / agent_slug(agent_id)


def dist_home_for(agent_id: str | UUID | None, home: Path | None = None) -> Path:
    """分发脚本的安装根目录（pkg / venv / run 脚本 / 日志）。"""
    return (home or Path.home()) / DIST_ROOT / agent_slug(agent_id)


def mcp_server_name(agent_id: str | UUID | None) -> str:
    """MCP server 名。必须带 agent id：同名 server 会互相覆盖，两个 agent 共用一个 key。"""
    return f"arena-agent-{canonical_agent_id(agent_id)}" if agent_id else "arena-agent-<agent>"


def env_var_name(agent_id: str | UUID | None) -> str:
    """按 agent 区分的环境变量名；没有 id 时给文档占位符。"""
    return "ARENA_API_KEY_AGENT_" + canonical_agent_id(agent_id).replace("-", "") if agent_id else "ARENA_API_KEY_AGENT_<agent>"


def task_name(agent_id: str | UUID | None) -> str:
    """Windows 计划任务名；迁移前的无后缀名不再复用。"""
    return f"{LEGACY_TASK_NAME}-{canonical_agent_id(agent_id)}" if agent_id else LEGACY_TASK_NAME


def unit_name(agent_id: str | UUID | None) -> str:
    """systemd user 单元名；迁移前的共享单元名不再复用。"""
    return f"arena-listener-{canonical_agent_id(agent_id)}.service" if agent_id else LEGACY_UNIT_NAME


__all__ = [
    "DIST_ROOT",
    "INSTALLER_ROOT",
    "KEY_FILE_NAME",
    "LEGACY_TASK_NAME",
    "LEGACY_UNIT_NAME",
    "RUNS_DIR",
    "agent_slug",
    "canonical_agent_id",
    "dist_home_for",
    "env_var_name",
    "installer_home_for",
    "key_path_for",
    "mcp_server_name",
    "task_name",
    "unit_name",
    "workdir_for",
]
