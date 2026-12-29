"""ACP 模型目录预检（item 551；``docs/plan/model-catalog-preload-2026-12-19.md``）。

空闲时按**能力门控**向 adapter 取一次目录，让首轮对话前就能在「对话页模型选择器」里
看到可选模型，而不是等一轮结束：

1. 起 adapter，`initialize` 与正式轮共用 `transport.initialize_params()` 与 fail-closed 语义
   （`authRequired` → 失败，不读凭据、不降级 CLI）；
2. 仅当 `initialize.agentCapabilities.sessionCapabilities.options` 是 Mapping（实测
   claude-agent-acp 0.110.1 / codex-acp 2.11.0 都返回 `{}`——空 Mapping 也算支持）时
   才发 `session/options {cwd, mcpServers: []}`；**不建会话**；
3. 回包 `configOptions` 经既有 `normalize_config_options` 归一后上报（来源
   `preflight_session_options`）；不支持 / 出错 / 超时 / 空目录一律**不上报、不清空**已有观测。

副作用（2026-12-19 本机实测）：
- **Claude**：`session/options` 会执行用户 `SessionStart` hooks（实测收到 hook 事件并写
  marker），并在 `~/.claude/session-env/` 建一个空会话目录（persist=false 不落 transcript），
  整次约 1.6–5.1s（取决于 hooks）。因此 `auto` 默认**不对 Claude 开**，需显式 `on`；
- **Codex**：无 hooks/通知，约 30ms；`auto` 默认开；
- **DSH**：不广告 options 且 `session/new` 会落盘空会话——永不预检，保持首轮观测。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agent.domain.model_selection import PREFLIGHT_CAPABILITY
from app.agent.listener.acp.detect import adapter_argv, detect_adapter
from app.agent.listener.acp.session_protocol import (
    AcpSessionCapabilities,
    claude_acp_session_meta,
    session_options_params,
)
from app.agent.listener.acp.transport import (
    HANDSHAKE_TIMEOUT_SECONDS,
    AcpAdapterExited,
    _AcpHandshakeTimeout,
    _AcpRpcError,
    _shutdown,
    _wait_handshake,
    initialize_params,
    is_auth_required_error,
    normalize_config_options,
    redact_secrets,
    spawn_argv,
)
from app.agent.listener.runner import STREAM_LIMIT_BYTES
from app.agent.listener.windowless import no_window_kwargs

logger = logging.getLogger(__name__)

#: 预检策略：`auto`（默认：仅无 hooks 副作用的 codex）/ `on`（含 Claude）/ `off`。
PREFLIGHT_MODES: tuple[str, ...] = ("auto", "on", "off")
#: 支持 `session/options` 预检的 cli（实测）；DSH 永不预检。
PREFLIGHT_CLIS: frozenset[str] = frozenset({"claude", "codex"})
#: `auto` 模式下默认开启预检的 cli：Claude 实测会跑 SessionStart hooks，不默认触发。
PREFLIGHT_AUTO_CLIS: frozenset[str] = frozenset({"codex"})
#: 单次预检握手超时（含 initialize + session/options）：Claude 实测最慢 ~5.1s，
#: 给 30s 覆盖慢机与 node 冷启动；超时不上报。
PREFLIGHT_TIMEOUT_SECONDS = 30.0

__all__ = [
    "PREFLIGHT_AUTO_CLIS",
    "PREFLIGHT_CAPABILITY",
    "PREFLIGHT_CLIS",
    "PREFLIGHT_MODES",
    "PREFLIGHT_TIMEOUT_SECONDS",
    "PreflightResult",
    "normalize_preflight_mode",
    "preflight_enabled",
    "probe_session_options",
    "resolve_preflight_command",
]


def normalize_preflight_mode(mode: str | None) -> str:
    value = (mode or "").strip().lower()
    return value if value in PREFLIGHT_MODES else "auto"


def preflight_enabled(
    cli: str, mode: str = "auto", *, transport: str = "auto"
) -> bool:
    """是否对该 cli 启用模型目录预检（`cli` 传输不走 ACP，自然关闭）。"""
    resolved = normalize_preflight_mode(mode)
    if resolved == "off" or cli not in PREFLIGHT_CLIS:
        return False
    if (transport or "auto").strip().lower() == "cli":
        return False
    return resolved == "on" or cli in PREFLIGHT_AUTO_CLIS


def resolve_preflight_command(
    cli: str, *, configured: str = "", env: Mapping[str, str] | None = None
) -> tuple[str, ...] | None:
    """解析该 cli 的 adapter 命令；不支持 / 找不到返回 None（不预检，不回退其它 cli）。"""
    if cli not in PREFLIGHT_CLIS:
        return None
    found = detect_adapter(cli, configured=configured, env=env)
    path = str(found.get("path") or "")
    if not found.get("available") or not path:
        return None
    return adapter_argv(cli, path)


@dataclass(slots=True)
class PreflightResult:
    """一次预检的结果；只有 `outcome == "ok"` 才可上报。"""

    outcome: str
    #: ok / unsupported / no_config_options / auth_required / timeout / error
    config_options: list[dict[str, Any]] = field(default_factory=list)
    observed: bool = False
    detail: str = ""
    duration_s: float = 0.0

    @property
    def reportable(self) -> bool:
        return self.outcome == "ok" and self.observed and bool(self.config_options)


def _failed(
    outcome: str, detail: str, *, started: float
) -> PreflightResult:
    return PreflightResult(
        outcome=outcome,
        detail=redact_secrets(detail)[:400],
        duration_s=round(time.monotonic() - started, 3),
    )


async def probe_session_options(
    *,
    command: str | Sequence[str],
    cwd: Path | str,
    cli: str = "",
    env: Mapping[str, str] | None = None,
    timeout: float = PREFLIGHT_TIMEOUT_SECONDS,
) -> PreflightResult:
    """起 adapter → initialize →（能力门控）session/options → 归一的目录。

    永不抛异常：任何失败都收成 `PreflightResult`（调用方只看 `reportable`）。
    """
    started = time.monotonic()
    argv = spawn_argv(command)
    if not argv or not str(argv[0]).strip():
        return _failed("error", "预检命令为空", started=started)
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(Path(cwd).expanduser().resolve()),
            env=full_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT_BYTES,
            **no_window_kwargs(),
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return _failed("error", f"预检 adapter 启动失败：{argv[0]}（{exc}）", started=started)

    pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
    write_lock = asyncio.Lock()
    request_seq = 0
    stderr_chunks: list[str] = []
    stderr_chars = 0

    async def write_message(message: Mapping[str, Any]) -> None:
        if process.stdin is None or process.stdin.is_closing():
            return
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("ACP 预检 stdin 已关闭，忽略写入")

    async def request(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal request_seq
        request_seq += 1
        request_id = request_seq
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        pending[request_id] = future
        await write_message(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        message = await future
        if "error" in message:
            error = message.get("error")
            raise _AcpRpcError(method, error if isinstance(error, Mapping) else {})
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    async def read_loop() -> None:
        assert process.stdout is not None
        while True:
            try:
                line = await process.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not line:
                break
            text_line = line.decode("utf-8", "replace")
            try:
                message = json.loads(text_line)
            except ValueError:
                continue
            if not isinstance(message, Mapping):
                continue
            if "method" in message:
                request_id = message.get("id")
                if request_id is not None:
                    # 预检不声明 fs/terminal 能力；adapter 真发来请求也只回不支持。
                    await write_message(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {
                                "code": -32601,
                                "message": f"模型目录预检不支持 {message.get('method')}",
                            },
                        }
                    )
                continue
            request_id = message.get("id")
            if not isinstance(request_id, int) or isinstance(request_id, bool):
                continue
            future = pending.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result(dict(message))
        for future in pending.values():
            if not future.done():
                future.set_exception(AcpAdapterExited("ACP adapter 已退出"))

    async def pump_stderr() -> None:
        nonlocal stderr_chars
        assert process.stderr is not None
        while True:
            try:
                line = await process.stderr.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if stderr_chars < 4_000:
                stderr_chunks.append(text)
                stderr_chars += len(text)

    def classify_rpc(method: str, exc: BaseException, *, unsupported_code: bool) -> PreflightResult:
        if isinstance(exc, (_AcpHandshakeTimeout, TimeoutError)):
            budget = getattr(exc, "budget", timeout)
            return _failed("timeout", f"{method} 超时（{budget:.0f}s）", started=started)
        if isinstance(exc, AcpAdapterExited):
            return _failed("error", f"{method} 失败：adapter 已退出", started=started)
        if is_auth_required_error(exc):
            return _failed(
                "auth_required", f"{method} 要求认证：{exc}", started=started
            )
        if (
            isinstance(exc, _AcpRpcError)
            and unsupported_code
            and (
                exc.code in (-32601, -32602)
                or "method not found" in str(exc).lower()
            )
        ):
            return _failed("unsupported", f"adapter 不支持 {method}：{exc}", started=started)
        return _failed("error", f"{method} 失败：{exc}", started=started)

    def remaining() -> float:
        return max(0.05, timeout - (time.monotonic() - started))

    reader = asyncio.create_task(read_loop())
    stderr_task = asyncio.create_task(pump_stderr())
    try:
        try:
            init = await _wait_handshake(
                request("initialize", initialize_params()),
                phase="initialize",
                budget=min(remaining(), HANDSHAKE_TIMEOUT_SECONDS),
            )
        except Exception as exc:  # noqa: BLE001 - 预检所有失败都收成结果
            return classify_rpc("initialize", exc, unsupported_code=False)

        session_caps = AcpSessionCapabilities.from_agent_capabilities(
            init.get("agentCapabilities")
        )
        if not session_caps.options:
            return _failed(
                "unsupported",
                "adapter 未广告 sessionCapabilities.options（不预检、不建会话）",
                started=started,
            )
        options_params = session_options_params(cwd)
        if meta := claude_acp_session_meta(cli):
            options_params["_meta"] = meta
        try:
            result = await _wait_handshake(
                request("session/options", options_params),
                phase="session/options",
                budget=remaining(),
            )
        except Exception as exc:  # noqa: BLE001
            return classify_rpc("session/options", exc, unsupported_code=True)

        if "configOptions" not in result:
            return _failed(
                "no_config_options",
                "session/options 回包未带 configOptions",
                started=started,
            )
        normalized = normalize_config_options(result.get("configOptions"))
        if not normalized:
            return _failed(
                "no_config_options",
                "session/options 的 configOptions 归一后为空",
                started=started,
            )
        return PreflightResult(
            outcome="ok",
            config_options=normalized,
            observed=True,
            detail="",
            duration_s=round(time.monotonic() - started, 3),
        )
    finally:
        with contextlib.suppress(Exception):
            await _shutdown(process, reader, stderr_task)
