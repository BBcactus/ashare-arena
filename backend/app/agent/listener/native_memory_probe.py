"""原生记忆开关的只读探测（本机适配器侧，不启用、不改配置、不泄漏隐私）。

只承认**可验证的显式事实**，每条事实都写明来源；没有事实就保持 `unknown`，
不要从 CLI 名称/目录存在猜「已启用」：

- Claude：读用户设置 `~/.claude/settings.json` 的 `autoMemoryEnabled`（bool），以及
  `env.CLAUDE_CODE_DISABLE_AUTO_MEMORY` / 进程环境里同名的关闭开关；不读项目记忆正文。
- Codex：只运行 `codex features list`（只读命令），解析 `memories` 这一行的布尔值；
  不读 `config.toml`、不启用/禁用 feature、不改配置。
- DSH 与其他适配器：目前没有可验证信号，返回 `unknown`。

探测本身只做只读 I/O，不输出任何配置值/路径/凭据；`reason` 只给固定短句。
结果按 cli 做 60 秒进程内缓存，避免每轮唤醒都起子进程。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from app.agent.domain.native_memory import (
    normalize_native_memory,
    unknown_native_memory,
)

_CACHE_TTL_SECONDS = 60.0
_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_CODEX_MEMORIES_RE = re.compile(r"^\s*memories\s+.*\b(true|false)\s*$", re.MULTILINE)
_FALSE_FLAG_VALUES = frozenset({"", "0", "false", "no", "off"})


def clear_native_memory_cache() -> None:
    """测试/配置变化后清缓存。"""
    _CACHE.clear()


def _result(supported: str, enabled: str, reason: str) -> dict[str, str]:
    return normalize_native_memory(
        {"supported": supported, "enabled": enabled, "reason": reason}
    )


def _flag_enabled(value: object) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_FLAG_VALUES
    return False


def _probe_claude(
    env: Mapping[str, str] | None, home: Path | None
) -> dict[str, str]:
    process_env = env if env is not None else os.environ
    if _flag_enabled(process_env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")):
        return _result(
            "supported",
            "disabled",
            "检测到环境变量 CLAUDE_CODE_DISABLE_AUTO_MEMORY 已开启，Claude 原生记忆关闭",
        )
    base = home if home is not None else Path.home()
    settings_path = base / ".claude" / "settings.json"
    if not settings_path.is_file():
        return unknown_native_memory("未找到 Claude 用户设置文件，无法确认原生记忆开关")
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return unknown_native_memory("Claude 用户设置文件不可读或无法解析，无法确认原生记忆开关")
    if not isinstance(data, dict):
        return unknown_native_memory("Claude 用户设置文件格式异常，无法确认原生记忆开关")

    settings_env = data.get("env")
    if isinstance(settings_env, Mapping) and _flag_enabled(
        settings_env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
    ):
        return _result(
            "supported",
            "disabled",
            "Claude 设置 env 中 CLAUDE_CODE_DISABLE_AUTO_MEMORY 已开启，原生记忆关闭",
        )
    enabled_flag = data.get("autoMemoryEnabled")
    if isinstance(enabled_flag, bool):
        if enabled_flag:
            return _result("supported", "enabled", "Claude 设置 autoMemoryEnabled=true")
        return _result("supported", "disabled", "Claude 设置 autoMemoryEnabled=false")
    directory = data.get("autoMemoryDirectory")
    if isinstance(directory, str) and directory.strip():
        return unknown_native_memory(
            "Claude 设置仅配置了 autoMemoryDirectory，未显式声明 autoMemoryEnabled，无法确认是否启用"
        )
    return unknown_native_memory(
        "Claude 设置未显式声明 autoMemoryEnabled，无法确认是否启用"
    )


def _probe_codex(
    runner: Callable[..., Any] | None,
) -> dict[str, str]:
    executable = shutil.which("codex")
    if not executable:
        return unknown_native_memory("未找到 codex 可执行文件，无法探测原生记忆开关")
    run = runner if runner is not None else subprocess.run
    try:
        completed = run(
            [executable, "features", "list"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return unknown_native_memory("codex features list 执行失败，无法确认原生记忆开关")
    if getattr(completed, "returncode", 1) != 0:
        return unknown_native_memory("codex features list 返回非零，无法确认原生记忆开关")
    output = getattr(completed, "stdout", "") or ""
    match = _CODEX_MEMORIES_RE.search(output)
    if match is None:
        return unknown_native_memory(
            "codex features list 未列出 memories 开关，无法确认原生记忆开关"
        )
    enabled = match.group(1) == "true"
    return _result(
        "supported",
        "enabled" if enabled else "disabled",
        f"codex features list 显示 memories={str(enabled).lower()}",
    )


def probe_native_memory(
    cli: str | None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    runner: Callable[..., Any] | None = None,
    use_cache: bool = True,
) -> dict[str, str]:
    """按适配器探测原生记忆三态；任何异常/缺失都回落 `unknown`，不抛给调用方。"""
    key = (cli or "").strip().lower()
    cacheable = use_cache and env is None and home is None and runner is None
    if cacheable:
        cached = _CACHE.get(key)
        if cached is not None and time.monotonic() - cached[0] < _CACHE_TTL_SECONDS:
            return dict(cached[1])
    try:
        if key == "claude":
            result = _probe_claude(env, home)
        elif key == "codex":
            result = _probe_codex(runner)
        else:
            result = unknown_native_memory("当前适配器没有可验证的本地原生记忆信号")
    except Exception:  # noqa: BLE001 - 探测是旁路，绝不炸本轮
        result = unknown_native_memory("原生记忆探测异常，状态未知")
    result = normalize_native_memory(result)
    if cacheable:
        _CACHE[key] = (time.monotonic(), dict(result))
    return result
