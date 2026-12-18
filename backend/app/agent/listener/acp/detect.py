"""ACP adapter 探测：传输层怎么选、adapter 在哪、版本多少。

**为什么单独一个模块**：接入器（装 agent 时的体检）也要 import 它做自检，所以这里
只放纯函数——不 import httpx / asyncio / 传输层，不改全局状态，参数进结果出：
`detect_adapter(...) -> {"available", "path", "kind", "version", "reason", "source"}`。

探测顺序（契约，别改顺序）：agent 配置 `acp_command` → 专属环境变量
（`ARENA_ACP_CLAUDE` / `ARENA_ACP_CODEX` / `ARENA_ACP_DSH`）→ PATH 里的
`claude-agent-acp` / `codex-acp` / `dsh` → 本机约定目录 `~/.arena-runs/acp/`
（含 `node_modules/.bin/`）。DSH 找到可执行文件后固定用 `dsh --profile acp`
启动官方 ACP v1 adapter，不走 `dsh -p` 聊天 CLI。

显式指了路径却不存在时**不往下找**：用户既然指了路径，落到另一个版本上比报错更难排查。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from app.agent.listener.windowless import no_window_kwargs

#: `auto` = 探测得到就走官方 ACP；普通 CLI 探测不到/起不来时降级 cli（默认），
#: DSH 例外：它没有聊天 CLI 降级路径，探测失败一律明确报错（见 ACP_ONLY_CLIS）。
#: `cli` / `acp` 是强制（DSH 拒绝 `cli`）；`native` 是**显式 gated** 的官方 adapter
#: 路径，缺失/认证失败/协议错一律 fail-closed。
TRANSPORT_AUTO = "auto"
TRANSPORT_CLI = "cli"
TRANSPORT_ACP = "acp"
TRANSPORT_NATIVE = "native"
TRANSPORTS: tuple[str, ...] = (TRANSPORT_AUTO, TRANSPORT_CLI, TRANSPORT_ACP, TRANSPORT_NATIVE)
#: 进程级默认传输（agent 配置 `transport` / `--transport` 优先）
TRANSPORT_ENV = "ARENA_AGENT_TRANSPORT"

#: 每种 CLI 对应的官方 ACP adapter 可执行文件名与环境变量。
#: DSH 的官方入口是 `dsh --profile acp`（不是 `dsh -p` 聊天 CLI），参数由
#: `ACP_ADAPTER_ARGS` 固定追加；配置的 `acp_command` 仍只是可执行文件路径。
ACP_CLI_NAMES: dict[str, str] = {
    "claude": "claude-agent-acp",
    "codex": "codex-acp",
    "dsh": "dsh",
}
ACP_ADAPTER_ARGS: dict[str, tuple[str, ...]] = {
    "dsh": ("--profile", "acp"),
}
ACP_ENV_VARS: dict[str, str] = {
    "claude": "ARENA_ACP_CLAUDE",
    "codex": "ARENA_ACP_CODEX",
    "dsh": "ARENA_ACP_DSH",
}
#: 只能走官方 ACP、没有聊天 CLI 降级路径的 CLI。DSH 的聊天 CLI（`dsh -p`）不接受
#: `--profile acp` 的会话语义，误走它只会每轮失败；缺 adapter/启动失败时明确报错，
#: 不降级、不尝试 npm 安装 adapter（官方 ACP 随 DSH 自带）。
ACP_ONLY_CLIS: frozenset[str] = frozenset({"dsh"})
#: 本机约定安装目录（`--acp-command` 也不想记时的兜底）
ACP_HOME_DIR = Path.home() / ".arena-runs" / "acp"

#: Windows 上 npm 装出来的是 `.cmd` 垫片；同目录那个无扩展名的是 sh 脚本，起了也是
#: [WinError 193]，所以扩展名必须排在裸名前。其它平台只有裸名。
_SUFFIXES: tuple[str, ...] = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)


class AcpAdapterNotFound(RuntimeError):
    """找不到（或不可执行）ACP adapter：由调用方决定降级 cli 还是当本轮错误。"""


def resolve_transport(
    cli: str, *, configured: str = "", env: Mapping[str, str] | None = None
) -> str:
    """决定这一轮想用哪条传输：显式配置 > 环境变量 > `auto`。

    配错（未知值、或强制 acp 但该 cli 没有 adapter）直接抛 ValueError，
    由 daemon 写成该轮的事件——不悄悄改道。
    """
    source = os.environ if env is None else env
    raw = (configured or source.get(TRANSPORT_ENV, "") or TRANSPORT_AUTO).strip().lower()
    if raw not in TRANSPORTS:
        raise ValueError(
            f"未知 transport {raw!r}，可选：auto / cli / acp / native"
            f"（--transport 或 {TRANSPORT_ENV}）"
        )
    if raw in (TRANSPORT_ACP, TRANSPORT_NATIVE) and cli not in ACP_CLI_NAMES:
        raise ValueError(
            f"{raw.upper()} 传输只支持 {', '.join(sorted(ACP_CLI_NAMES))}，当前 cli={cli!r}"
        )
    if cli in ACP_ONLY_CLIS and raw == TRANSPORT_CLI:
        raise ValueError(
            f"{cli} 只能走官方 ACP（{cli} --profile acp），没有聊天 CLI 降级；"
            "请去掉 transport=cli（auto / acp / native 均可）"
        )
    return raw


def detect_adapter(
    cli: str,
    *,
    configured: str = "",
    env: Mapping[str, str] | None = None,
    probe_version: bool = False,
    timeout: float = 5.0,
    which: Callable[[str], str | None] | None = None,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """找到就用：返回 `{available, path, kind, version, reason, source}`，找不到返回原因。

    `probe_version=True` 会真的跑一次 `<adapter> --version`（约 0.3–1s，node 启动）；
    装 agent 体检时值得，每轮唤醒别开。

    `which` / `home` 是给调用方注入用的（接入侧体检要替换 PATH 与约定目录，单测也是）：
    不传就走真 `shutil.which` 与 `~/.arena-runs/acp`。
    """
    result: dict[str, Any] = {
        "available": False,
        "path": "",
        "kind": cli,
        "version": "",
        "reason": "",
        "source": "",
    }
    default_name = ACP_CLI_NAMES.get(cli)
    if default_name is None:
        result["reason"] = (
            f"cli={cli!r} 没有对应的 ACP adapter（支持：{', '.join(sorted(ACP_CLI_NAMES))}）"
        )
        return result
    source = os.environ if env is None else env
    lookup = which or shutil.which
    home_dir = Path(home) if home is not None else ACP_HOME_DIR
    env_name = ACP_ENV_VARS[cli]
    for label, origin, value in (
        ("agent 配置 acp_command", "config", configured.strip()),
        (f"环境变量 {env_name}", "env", source.get(env_name, "").strip()),
    ):
        if not value:
            continue
        resolved = _resolve_executable(value, lookup)
        if resolved:
            return _found(result, resolved, origin, label, probe_version, timeout)
        if cli in ACP_ONLY_CLIS:
            result["reason"] = (
                f"{label} 指向的 {cli} 可执行文件不存在或不可执行：{value}"
                f"（{cli} 仅支持官方 ACP `{cli} --profile acp`，没有聊天 CLI 降级）；"
                f"请修正该路径，或用 {env_name} 指向已安装的 {cli}"
            )
        else:
            result["reason"] = f"{label} 指向的 ACP adapter 不存在或不可执行：{value}"
        return result

    found = lookup(default_name)
    if found:
        return _found(result, found, "PATH", "PATH", probe_version, timeout)
    for candidate in _home_candidates(default_name, home_dir):
        if candidate.is_file():
            return _found(
                result,
                str(candidate),
                "home",
                f"约定目录 {candidate.parent}",
                probe_version,
                timeout,
            )
    if cli in ACP_ONLY_CLIS:
        result["reason"] = (
            f"找不到 {cli} 可执行文件（查过 agent 配置 acp_command、环境变量 {env_name}、"
            f"PATH、{home_dir}）；{cli} 仅支持官方 ACP（{cli} --profile acp），"
            "没有聊天 CLI 降级，也无需通过 npm 安装 adapter——请安装官方 DSH，"
            f"或用 acp_command / {env_name} 指向 {cli} 可执行文件"
        )
    else:
        result["reason"] = (
            f"找不到 ACP adapter {default_name}（查过 agent 配置 acp_command、环境变量 "
            f"{env_name}、PATH、{home_dir}）"
        )
    return result


def resolve_adapter_command(
    cli: str, *, configured: str = "", env: Mapping[str, str] | None = None
) -> str:
    """`detect_adapter` 的 fail-fast 版本：找不到直接抛 `AcpAdapterNotFound(reason)`。"""
    detection = detect_adapter(cli, configured=configured, env=env)
    if not detection["available"]:
        raise AcpAdapterNotFound(str(detection["reason"]))
    return str(detection["path"])


def adapter_argv(cli: str, executable: str) -> tuple[str, ...]:
    """可执行文件 + 该 CLI 官方 adapter 固定参数（DSH: `--profile acp`）。"""
    return (executable, *ACP_ADAPTER_ARGS.get(cli, ()))


def _found(
    result: dict[str, Any],
    path: str,
    origin: str,
    label: str,
    probe_version: bool,
    timeout: float,
) -> dict[str, Any]:
    result.update(
        available=True,
        path=path,
        source=origin,
        reason=f"找到 {path}（{label}）",
    )
    if probe_version:
        result["version"] = _probe_version(path, timeout)
    return result


def _probe_version(path: str, timeout: float) -> str:
    """跑一次 `<adapter> --version`；失败不当成「不可用」，只留空串。"""
    try:
        completed = subprocess.run(  # 路径来自本机配置，不是网络输入
            [path, "--version"],
            capture_output=True,
            timeout=timeout,
            check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (completed.stdout or completed.stderr or b"").decode("utf-8", "replace").strip()
    return text.splitlines()[0].strip()[:80] if text else ""


def _resolve_executable(value: str, which: Callable[[str], str | None] = shutil.which) -> str:
    """显式值先当路径；看起来是路径（含分隔符/绝对路径）却不存在就**不再**去 PATH 找。

    配置里写错的绝对路径要报错，而不是悄悄用上 PATH 里同名的另一个东西。
    """
    path = Path(value).expanduser()
    if path.is_file():
        return str(path)
    if path.is_absolute() or os.sep in value or (os.altsep and os.altsep in value):
        return ""
    return which(value) or ""


def _home_candidates(name: str, home: Path = ACP_HOME_DIR) -> list[Path]:
    out: list[Path] = []
    for suffix in _SUFFIXES:
        out.append(home / f"{name}{suffix}")
        out.append(home / "node_modules" / ".bin" / f"{name}{suffix}")
    return out
