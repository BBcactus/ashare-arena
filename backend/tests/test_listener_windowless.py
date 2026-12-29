"""静默运行：每条拉起子进程的路径都要拿到「不建控制台窗口」的参数。

Windows 上 listener 由计划任务常驻，任何一处漏传都会在屏幕上闪一个 cmd 窗口
（`claude` / `codex` 是 `.cmd` 垫片，ACP adapter 也是）。这里逐个钉住转发点：

- `runner._kill_tree` / `run_cli` / `run_cli_streaming`（CLI 传输 + taskkill）
- `acp.transport.run_acp_streaming`（ACP 传输）
- `acp.detect._probe_version`（adapter 探测）
- `win_console.run_win`（安装器的 schtasks / taskkill / powershell）

平台判定只在 `windowless.no_window_kwargs` 里，非 Windows 必须返回空 dict；
上面各转发点用 monkeypatch 注入常量，所以这组用例在 Linux CI 上也跑。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.listener import runner as runner_mod
from app.agent.listener import win_console, windowless
from app.agent.listener.acp import detect as detect_mod
from app.agent.listener.acp import transport as transport_mod
from app.agent.listener.runner import PRESETS, run_cli

FLAG = {"creationflags": windowless.CREATE_NO_WINDOW}


def test_windows_kwargs_use_create_no_window() -> None:
    assert windowless.no_window_kwargs("nt") == {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", windowless.CREATE_NO_WINDOW)
    }
    # CREATE_NO_WINDOW 的值来自 winbase.h，和 subprocess 常量必须一致
    if os.name == "nt":
        assert subprocess.CREATE_NO_WINDOW == windowless.CREATE_NO_WINDOW


@pytest.mark.parametrize("os_name", ["posix", "java"])
def test_non_windows_kwargs_are_empty(os_name: str) -> None:
    assert windowless.no_window_kwargs(os_name) == {}


def test_default_platform_follows_os_name() -> None:
    expected = dict(FLAG) if os.name == "nt" else {}
    assert windowless.no_window_kwargs() == expected


# ---------------------------------------------------------------- 转发点


class _FakeProc:
    """`run_cli` 只需要 communicate / returncode / pid / kill。"""

    def __init__(self, *, raise_on_kill: bool = False) -> None:
        self.pid = 4242
        self.returncode: int | None = 0
        self._raise_on_kill = raise_on_kill

    async def communicate(self, _input: bytes | None = None) -> tuple[bytes, bytes]:
        return b"", b""

    def kill(self) -> None:
        if self._raise_on_kill:
            raise ProcessLookupError


async def test_run_cli_forwards_creationflags(tmp_path: Path, monkeypatch) -> None:
    recorded: dict = {}

    async def fake_spawn(*argv, **kwargs):
        recorded["argv"] = argv
        recorded.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(runner_mod, "no_window_kwargs", lambda: dict(FLAG))
    monkeypatch.setattr(runner_mod, "resolve_command", lambda command: tuple(command))
    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", fake_spawn)

    result = await run_cli(PRESETS["claude"], "hi", cwd=tmp_path, env={})

    assert result.exit_code == 0
    assert recorded["creationflags"] == windowless.CREATE_NO_WINDOW
    # 管道照旧：CREATE_NO_WINDOW 不影响 stdin/stdout/stderr
    assert recorded["stdin"] == subprocess.PIPE
    assert recorded["stdout"] == subprocess.PIPE
    assert recorded["stderr"] == subprocess.PIPE


async def test_kill_tree_forwards_creationflags(monkeypatch) -> None:
    recorded: dict = {}

    async def fake_spawn(*argv, **kwargs):
        recorded["argv"] = argv
        recorded.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(runner_mod, "no_window_kwargs", lambda: dict(FLAG))
    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", fake_spawn)
    # `_kill_tree` 只在 Windows 分支走 taskkill；Linux CI 上把平台判定钉成 nt
    monkeypatch.setattr(runner_mod.os, "name", "nt")

    await runner_mod._kill_tree(_FakeProc(raise_on_kill=True))

    assert recorded["argv"][:2] == ("taskkill", "/PID")
    assert recorded["creationflags"] == windowless.CREATE_NO_WINDOW


async def test_kill_tree_kills_child_when_cancelled_during_taskkill(monkeypatch) -> None:
    """等待 taskkill 时被取消（二次取消）：finally 仍要同步 `process.kill()` 直接子进程（R8 P2）。"""
    killer_started = asyncio.Event()

    class _HangingKiller:
        returncode: int | None = None

        async def communicate(self) -> tuple[bytes, bytes]:
            killer_started.set()
            await asyncio.Event().wait()  # 永久挂起：等用例取消 _kill_tree 任务
            return b"", b""

    async def fake_spawn(*argv, **kwargs):
        return _HangingKiller()

    class _KillableProc:
        pid = 4242

        def __init__(self) -> None:
            self.killed = False

        def kill(self) -> None:
            self.killed = True

    proc = _KillableProc()
    monkeypatch.setattr(runner_mod, "no_window_kwargs", lambda: dict(FLAG))
    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(runner_mod.os, "name", "nt")

    task = asyncio.create_task(runner_mod._kill_tree(proc))
    await asyncio.wait_for(killer_started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.killed is True


async def test_acp_spawn_forwards_creationflags(tmp_path: Path, monkeypatch) -> None:
    recorded: dict = {}

    async def fake_spawn(*argv, **kwargs):
        recorded["argv"] = argv
        recorded.update(kwargs)
        raise PermissionError("注入：adapter 起不来")

    monkeypatch.setattr(transport_mod, "no_window_kwargs", lambda: dict(FLAG))
    monkeypatch.setattr(transport_mod.asyncio, "create_subprocess_exec", fake_spawn)

    result = await transport_mod.run_acp_streaming(
        cli="claude",
        command=("claude-agent-acp",),
        prompt="hi",
        cwd=tmp_path,
    )

    assert recorded["creationflags"] == windowless.CREATE_NO_WINDOW
    assert recorded["stdin"] == subprocess.PIPE
    # 失败仍按原语义折成 crash（不是抛异常）
    assert result.exit_code == 127 and result.error_code == "crash"


def test_probe_version_forwards_creationflags(monkeypatch) -> None:
    recorded: dict = {}

    def fake_run(argv, **kwargs):
        recorded["argv"] = argv
        recorded.update(kwargs)
        return SimpleNamespace(stdout=b"1.2.3\n", stderr=b"")

    monkeypatch.setattr(detect_mod, "no_window_kwargs", lambda: dict(FLAG))
    monkeypatch.setattr(detect_mod.subprocess, "run", fake_run)

    assert detect_mod._probe_version("claude-agent-acp", 1.0) == "1.2.3"
    assert recorded["creationflags"] == windowless.CREATE_NO_WINDOW


def test_run_win_forwards_creationflags(monkeypatch) -> None:
    recorded: dict = {}

    def fake_runner(args, **kwargs):
        recorded["args"] = args
        recorded.update(kwargs)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(win_console, "no_window_kwargs", lambda: dict(FLAG))

    completed = win_console.run_win(["schtasks", "/Query"], runner=fake_runner)

    assert completed.returncode == 0
    assert recorded["creationflags"] == windowless.CREATE_NO_WINDOW
    # 解码路径不受影响：仍按字节读、自己解
    assert recorded["text"] is False
    assert recorded["capture_output"] is True
