"""跑 Windows 原生命令并容错解码它们的输出（安装器专用）。

为什么需要它（item 135 的根因）：中文 Windows 上 `schtasks` / `icacls` / `whoami` /
`powershell` 往管道里写的是**控制台代码页**（GBK/936），而本仓库的 Python 侧常被
`PYTHONUTF8=1` 顶成 UTF-8。`subprocess.run(..., text=True, encoding="utf-8")` 于是
用 UTF-8 去解 GBK 字节，读线程抛 `UnicodeDecodeError: 'utf-8' codec can't decode
byte 0xb4 in position 0`，`stdout/stderr` 变成 `None`——安装器拿不到命令输出，就把
「任务已注册、listener 已在心跳」误判成「没连上」并回滚掉刚装好的任务。

口径：
- **解码只降级、不抛异常**：先按控制台首选编码（`locale.getpreferredencoding(False)`，
  中文机 = cp936）解，失败退 UTF-8，再退 GBK，最后用 `errors="replace"` 收尾。
  宁可读到乱码让人看懂个大概，也不许一个解码异常打断安装/回滚流程。
- **读的是字节**：`text=False` 拿 `bytes` 自己解，绝不把 `encoding="utf-8"` 交给
  Windows 原生命令的输出。
- **命令本身也会失败**：找不到可执行文件 / 超时都折成带 returncode 的结果
  （127 / 124），由调用方按「命令失败」处理，而不是抛到 CLI 上变成 traceback。
"""

from __future__ import annotations

import locale
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from app.agent.listener.windowless import no_window_kwargs

#: 命令找不到时的退出码（与 shell 惯例一致）
EXIT_NOT_FOUND = 127
#: 命令超时时的退出码（与 GNU timeout 一致）
EXIT_TIMEOUT = 124


def console_encoding() -> str:
    """控制台首选编码：中文 Windows = cp936；读不到时退回 UTF-8。"""
    try:
        return locale.getpreferredencoding(False) or "utf-8"
    except (ValueError, TypeError):  # 极端环境（locale 损坏）不该拖垮安装
        return "utf-8"


def decode_console(data: bytes | str | None, *, encoding: str | None = None) -> str:
    """把外部命令的输出解成 str：首选编码 → UTF-8 → GBK → replace，任何情况不抛异常。

    `encoding` 只给测试用（钉住「首选编码」），生产走 `console_encoding()`。
    """
    if data is None:
        return ""
    if isinstance(data, str):  # 注入的 fake runner 直接给 str：原样返回
        return data
    if data.startswith(b"\xef\xbb\xbf"):  # 带 BOM 的 UTF-8（PowerShell 重定向常见）
        return data.decode("utf-8-sig", errors="replace")

    candidates = [encoding or console_encoding(), "utf-8", "gbk"]
    tried: list[str] = []
    for candidate in candidates:
        normalized = candidate.lower().replace("_", "-")
        if normalized in tried:
            continue
        tried.append(normalized)
        try:
            return data.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue

    # 全都解不出来：用第一个可用编码 + replace 兜底，输出里会带 � 但流程继续
    for candidate in tried or ["utf-8"]:
        try:
            return data.decode(candidate, errors="replace")
        except LookupError:
            continue
    return data.decode("utf-8", errors="replace")


def run_win(
    args: Sequence[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    timeout: float | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    encoding: str | None = None,
) -> subprocess.CompletedProcess:
    """跑一条外部命令，返回**已解码**的 CompletedProcess（stdout/stderr 都是 str）。

    `runner` 是测试注入点（默认 `subprocess.run`）；注入的实现只要接受
    `check/capture_output/text` 这几个关键字即可。
    """
    run = runner or subprocess.run
    kwargs: dict[str, object] = {"check": False, "capture_output": True, "text": False}
    # schtasks / taskkill / powershell 都是控制台程序：安装器自己若在隐藏上下文里跑，
    # 每一条系统命令都别再新建窗口（输出走管道，标志不影响解码）
    kwargs.update(no_window_kwargs())
    if timeout is not None:
        kwargs["timeout"] = timeout
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = env

    command = [str(item) for item in args]
    try:
        completed = run(command, **kwargs)
    except FileNotFoundError as exc:  # 命令不在 PATH 上（CI 的 Linux、精简镜像）
        return subprocess.CompletedProcess(
            args=command,
            returncode=EXIT_NOT_FOUND,
            stdout="",
            stderr=f"找不到命令 {command[0]}：{exc.strerror or exc}",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=command,
            returncode=EXIT_TIMEOUT,
            stdout="",
            stderr=f"命令超时（{timeout}s）：{' '.join(command[:3])}",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            args=command,
            returncode=EXIT_NOT_FOUND,
            stdout="",
            stderr=f"命令执行失败：{exc.__class__.__name__}: {exc}",
        )

    return subprocess.CompletedProcess(
        args=completed.args,
        returncode=completed.returncode,
        stdout=decode_console(completed.stdout, encoding=encoding),
        stderr=decode_console(completed.stderr, encoding=encoding),
    )
