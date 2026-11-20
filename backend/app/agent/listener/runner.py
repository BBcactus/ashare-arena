"""无头唤起 agent CLI（`docs/agent-listener.md` §5）。

每次唤醒 = 一个新进程 + 一个独立工作目录。prompt 走 stdin，产出走 stdout。
Listener 不解析 agent 的业务判断，只认「进程退出码 + 有没有调 wake_done」。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

#: 一次 run 的默认上限（15 分钟；超过由平台 5 分钟无心跳代关，见 agent-bridge §5）
DEFAULT_RUN_TIMEOUT_SECONDS = 900


@dataclass(frozen=True, slots=True)
class CliPreset:
    """一个 agent CLI 的无头调用方式。"""

    name: str
    #: 无头调用命令（prompt 一律从 stdin 喂进去）
    command: tuple[str, ...]


#: 已支持的 CLI（新增实现加一行；`echo` 用于自测，不调模型）
PRESETS: dict[str, CliPreset] = {
    "claude": CliPreset(
        name="claude",
        command=("claude", "-p", "--output-format", "stream-json", "--verbose"),
    ),
    "codex": CliPreset(name="codex", command=("codex", "exec", "-")),
    # 兼容其它 agent CLI：只要能「无头吃 stdin、把回答写 stdout」就能接
    # （qwen-code / dsh / workerbuddy 等，命令名与参数按各自文档填；不支持无头模式的只能走 pty，另议）
    "qwen": CliPreset(name="qwen", command=("qwen", "-p")),
    "dsh": CliPreset(name="dsh", command=("dsh", "-p")),
    "workerbuddy": CliPreset(name="workerbuddy", command=("workerbuddy", "-p")),
    # 自测用：把 prompt 原样打回来，不调模型、不依赖外部命令
    "echo": CliPreset(
        name="echo",
        command=(sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"),
    ),
}


@dataclass(slots=True)
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def summary(self, limit: int = 400) -> str:
        """给 wake.done 的一句话产出摘要（stdout 尾巴优先）。"""
        text = (self.stdout or self.stderr or "").strip()
        if not text:
            return "无输出"
        tail = text[-limit:]
        return tail if len(text) <= limit else "…" + tail


async def run_cli(
    preset: CliPreset,
    prompt: str,
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS,
) -> RunResult:
    """把 prompt 从 stdin 喂给 CLI，等它退出；超时 kill 并标记 `timed_out`。"""
    started = time.monotonic()
    merged_env = {**os.environ, **(env or {})}
    try:
        process = await asyncio.create_subprocess_exec(
            *preset.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=merged_env,
        )
    except FileNotFoundError as exc:
        return RunResult(
            exit_code=127,
            stdout="",
            stderr=f"命令不存在：{preset.command[0]}（{exc}）",
            duration_s=time.monotonic() - started,
        )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            process.communicate(prompt.encode("utf-8")), timeout=timeout
        )
        timed_out = False
    except TimeoutError:
        process.kill()
        stdout_b, stderr_b = await process.communicate()
        timed_out = True

    return RunResult(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout_b.decode("utf-8", errors="replace"),
        stderr=stderr_b.decode("utf-8", errors="replace"),
        duration_s=time.monotonic() - started,
        timed_out=timed_out,
    )


async def run_cli_streaming(
    preset: CliPreset,
    prompt: str,
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS,
    on_line: Callable[[str], Awaitable[None]] | None = None,
) -> RunResult:
    """同 `run_cli`，但逐行把 stdout 交给 `on_line`（流式回传用）。

    CLI 输出 JSON 行时只取其中的文本增量（`delta`/`text`/`content`），否则原文透传。
    """
    started = time.monotonic()
    merged_env = {**os.environ, **(env or {})}
    chunks: list[str] = []
    try:
        process = await asyncio.create_subprocess_exec(
            *preset.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=merged_env,
        )
    except FileNotFoundError:
        return RunResult(exit_code=127, stdout="", stderr=f"命令不存在：{preset.command[0]}", duration_s=0.0)

    async def pump() -> None:
        assert process.stdout is not None
        while True:
            raw = await process.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            chunks.append(line)
            if on_line is not None:
                await on_line(_delta_of(line))

    try:
        assert process.stdin is not None
        process.stdin.write(prompt.encode("utf-8"))
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.wait_for(asyncio.gather(pump(), process.wait()), timeout=timeout)
        timed_out = False
    except TimeoutError:
        process.kill()
        timed_out = True
    stderr = (await process.stderr.read()).decode("utf-8", "replace") if process.stderr else ""
    return RunResult(
        exit_code=process.returncode or 0,
        stdout="".join(chunks),
        stderr=stderr,
        duration_s=time.monotonic() - started,
        timed_out=timed_out,
    )


def _delta_of(line: str) -> str:
    """从 CLI 的一行里抠出可显示的增量。"""
    import json as _json

    text = line.strip()
    if text.startswith("{"):
        try:
            obj = _json.loads(text)
        except ValueError:
            return line
        for key in ("delta", "text", "content", "message"):
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
    return line
