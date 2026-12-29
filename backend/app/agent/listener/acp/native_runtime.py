"""Native ACP 常驻运行时：每个 Agent 复用同一个 ACP adapter 进程与会话。

`transport.run_acp_streaming` 是「一轮一进程」的兼容实现（无状态、每轮重启）；
本模块仅由显式 `native` 传输路径使用：同一 Agent/环境键在进程内保留 adapter 子进程、
初始化一次并跨轮续用同一 session；取消/超时仍按协议先 `session/cancel` 再收尾，
崩溃或空闲回收时清理整棵进程树。认证 fail-closed：`initialize.authMethods` 只是 adapter
广告支持的登录方式，不作为未登录判据；adapter 在后续请求里以 `authRequired` 错误
（`Authentication required`）明确拒绝时本轮归 `auth` 失败，不读取 CLI 凭证、不运行登录
流程、不 fallback 到 CLI。

权限档位默认 full 仅在 adapter 明确广告对应 mode id 时通过 `session/set_mode` 应用并
核对；无 mode 的 adapter（如 DSH）保持 partial，仅在 `session/request_permission`
明确提供 allow 时自动选最宽 allow，绝不把 prompt 文本当作权限执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agent.domain.local_tools import LOCAL_TOOLS_DISABLED_HINT
from app.agent.listener import __version__
from app.agent.listener.acp.codex_mcp import avoid_mcp_name_conflict
from app.agent.listener.acp.dsh_config import resolve_dsh_home
from app.agent.listener.acp.dsh_usage import (
    DSH_USAGE_WAIT_SECONDS,
    DshTurnBaseline,
    read_dsh_turn_baseline,
    wait_dsh_turn_usage,
)
from app.agent.listener.acp.session_protocol import (
    AcpSessionCapabilities,
    claude_acp_session_meta,
    find_listed_session,
    parse_session_list,
    session_list_params,
    session_resume_params,
)
from app.agent.listener.acp.transport import (
    ACP_PROTOCOL_VERSION,
    CANCEL_GRACE_SECONDS,
    HANDSHAKE_TIMEOUT_SECONDS,
    LOAD_FAILED_NOTICE,
    MAX_STDERR_CHARS,
    SESSION_LOAD_TIMEOUT_SECONDS,
    AcpAdapterExited,
    AcpMapper,
    AcpProtocolError,
    AcpResumeError,
    AcpReuseTimeout,
    JsonSink,
    ModelResetFailed,
    SystemPromptSink,
    TextSink,
    UsageSink,
    _AcpHandshakeTimeout,
    _AcpRpcError,
    _wait_handshake,
    capture_config_defaults,
    classify_error,
    fallback_permission_mode,
    gated_permission_request,
    is_auth_required_error,
    local_tools_policy,
    map_stop_reason,
    normalize_config_options,
    permission_decision,
    redact_secrets,
    resolve_permission_request,
    spawn_argv,
    stderr_progress,
    supports_system_prompt_append,
    system_prompt_params,
    token_usage_of,
    tool_allowed,
    tool_name_of,
    usage_from_prompt_result,
    validate_config_value,
    verify_config_applied,
    web_call_block_reason,
)
from app.agent.listener.prompt import (
    SYSTEM_CHANNEL_ACP_NEW,
    SYSTEM_CHANNEL_INLINE,
    SYSTEM_CHANNEL_REUSED,
    PromptSystemUnavailable,
    SystemPromptState,
    system_prompt_channel,
)
from app.agent.listener.runner import (
    CANCEL_POLL_SECONDS,
    DEFAULT_RUN_TIMEOUT_SECONDS,
    SOFT_WRAPUP_GRACE_SECONDS,
    STREAM_LIMIT_BYTES,
    RunResult,
    _kill_tree,
)
from app.agent.listener.usage import TokenUsage
from app.agent.listener.windowless import no_window_kwargs

logger = logging.getLogger(__name__)

#: 常驻进程空闲回收：超过此秒数没有轮次则关闭整棵进程树。
NATIVE_IDLE_TTL_SECONDS = 1800.0
#: 进程异常退出后保留的连接元组数上限（防止键无限增长）。
_MAX_RUNTIME_KEYS = 64
#: 常驻连接连续丢弃这么多条「未确认清理」的失败会话后回收整棵进程树。
#: 未确认清理包括：无 `session/close` 能力（cancel 只打断会话，adapter 侧会话留到进程
#: 退出）、close 失败/超时、以及清理 RPC 期间任务被取消（CancelledError）——adapter 侧
#: 会话记录可能还在，不设上限时每次「建会话后失败」都在同一常驻进程里多留一条（无界
#: 积累）。close 成功与进程已死（dead）不计。回收的代价是下一轮一次冷启动。
UNCONFIRMED_DISCARD_RECYCLE_THRESHOLD = 3

_RUNTIMES: dict[tuple[Any, ...], _NativeConnection] = {}


@dataclass(slots=True)
class _Turn:
    started: float
    cli: str
    cwd: Path
    prompt: str
    session_id: str
    resume_session_id: str
    resume_error: str
    resume_prompt: str
    resume_has_system: bool
    system_prompt: str
    prompt_dynamic: str
    resume_prompt_dynamic: str
    system_mode: str
    mcp_servers: Sequence[Mapping[str, Any]]
    timeout: float
    token_limit: int | None
    on_text: TextSink | None
    on_thinking: TextSink | None
    on_tool_call: JsonSink | None
    on_tool_result: JsonSink | None
    on_usage_event: JsonSink | None
    on_progress: TextSink | None
    on_usage: UsageSink | None
    on_system_prompt: SystemPromptSink | None
    cancel_check: Callable[[], Awaitable[bool]] | None
    local_tools_allowed: bool
    allow_web: bool
    soft_timeout: float | None
    config_values: Mapping[str, str | bool] | None
    permission_mode: str | None
    permission_mode_default: bool
    config_reset: bool = False
    #: 本会话真正生效的模式（`_prepare_session` 后写回）；request_permission 据此选 allow 宽度。
    active_permission_mode: str = ""
    mapper: AcpMapper = field(init=False)
    usage: TokenUsage = field(init=False)
    status: dict[str, Any] = field(init=False)
    prompt_future: asyncio.Future[dict[str, Any]] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.mapper = AcpMapper(self.cli)
        self.usage = TokenUsage(measured=False, source="acp")
        self.status = {
            "session_id": "",
            "stop_reason": "",
            "error": "",
            "error_code": "",
            "timed_out": False,
            "cancelled": False,
            "cutoff": False,
            "soft_timed_out": False,
            "soft_wrapup_failed": False,
            "first_output_s": None,
            "session_reused": False,
            "prompt_started": False,
            "suppress_updates": False,
            "session_created": False,
            "config_defaults": {},
            "config_override_applied": False,
        }


async def _dispatch(turn: _Turn, event: Any) -> None:
    if event.kind == "text":
        value = str(event.payload.get("text") or "")
        if not value:
            return
        if turn.status["first_output_s"] is None:
            turn.status["first_output_s"] = time.monotonic() - turn.started
        if turn.on_text is not None:
            await turn.on_text(value)
    elif event.kind == "thinking":
        if turn.on_thinking is not None:
            await turn.on_thinking(str(event.payload.get("text") or ""))
    elif event.kind == "tool_call":
        if turn.on_tool_call is not None:
            await turn.on_tool_call(event.payload)
    elif event.kind == "tool_result":
        if turn.on_tool_result is not None:
            await turn.on_tool_result(event.payload)
    elif event.kind == "progress":
        if turn.on_progress is not None:
            await turn.on_progress(str(event.payload.get("message") or ""))
    elif event.kind == "usage":
        turn.usage = turn.usage.grown(token_usage_of(event.payload))
        if turn.on_usage is not None:
            await turn.on_usage(turn.usage)
        if turn.on_usage_event is not None:
            await turn.on_usage_event(event.payload)
        if turn.token_limit and turn.usage.measured and turn.usage.total > turn.token_limit:
            turn.status["cutoff"] = True
            turn.status["cancelled"] = True


class _NativeConnection:
    """一个 ACP adapter 常驻进程 + 多轮 session 生命周期管理。"""

    def __init__(
        self,
        *,
        cli: str,
        argv: tuple[str, ...],
        cwd: Path,
        env: dict[str, str],
        key: tuple[Any, ...],
    ) -> None:
        self.cli = cli
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.key = key
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.stderr_task: asyncio.Task[None] | None = None
        self.write_lock = asyncio.Lock()
        self.turn_lock = asyncio.Lock()
        self.pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.request_seq = 0
        self.stderr_chunks: list[str] = []
        self.initialized = False
        self.init_result: dict[str, Any] = {}
        self.capabilities: Mapping[str, Any] = {}
        self.session_caps = AcpSessionCapabilities()
        self.can_load = False
        self.can_resume = False
        self.system_capable = False
        self.supports_http_mcp = False
        self.active_session_id = ""
        self.sessions: dict[str, dict[str, Any]] = {}
        self.unconfirmed_discarded_sessions = 0
        self.active: _Turn | None = None
        self.dead = False
        self.last_used = time.monotonic()

    # -- 进程 / JSON-RPC -------------------------------------------------

    async def start(self) -> None:
        self.process = await asyncio.create_subprocess_exec(
            *self.argv,
            cwd=str(self.cwd),
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT_BYTES,
            **no_window_kwargs(),
        )
        self.reader = asyncio.create_task(self._read_loop(), name="native-acp-reader")
        self.stderr_task = asyncio.create_task(self._pump_stderr(), name="native-acp-stderr")

    async def _write(self, message: Mapping[str, Any]) -> None:
        process = self.process
        if process is None or self.dead or process.stdin is None or process.stdin.is_closing():
            raise AcpAdapterExited("ACP adapter 已退出")
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with self.write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise AcpAdapterExited("ACP adapter stdin 已关闭") from exc

    async def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if self.dead or self.process is None:
            raise AcpAdapterExited("ACP adapter 已退出")
        self.request_seq += 1
        request_id = self.request_seq
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self._write(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            message = await future
        finally:
            self.pending.pop(request_id, None)
        if "error" in message:
            error = message.get("error")
            raise _AcpRpcError(method, error if isinstance(error, Mapping) else {})
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    async def notify(self, method: str, params: Mapping[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_loop(self) -> None:
        process = self.process
        assert process is not None and process.stdout is not None
        try:
            while True:
                try:
                    line = await process.stdout.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    logger.warning("ACP 单行超过 %d 字节，已丢弃", STREAM_LIMIT_BYTES)
                    continue
                if not line:
                    break
                text_line = line.decode("utf-8", "replace")
                try:
                    message = json.loads(text_line)
                except ValueError:
                    logger.debug("ACP 非 JSON 输出：%s", redact_secrets(text_line[:200]))
                    continue
                if not isinstance(message, Mapping):
                    continue
                if "method" in message:
                    if "id" in message:
                        await self._handle_request(message)
                    else:
                        await self._handle_notification(message)
                    continue
                request_id = message.get("id")
                if not isinstance(request_id, int):
                    continue
                future = self.pending.pop(request_id, None)
                if future is not None and not future.done():
                    future.set_result(dict(message))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("ACP reader 循环异常", exc_info=True)
        finally:
            self._mark_dead()
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(AcpAdapterExited("ACP adapter 已退出"))
            self.pending.clear()

    def _mark_dead(self) -> None:
        self.dead = True
        self.initialized = False
        self.active_session_id = ""
        self.sessions.clear()
        self.unconfirmed_discarded_sessions = 0

    async def _pump_stderr(self) -> None:
        process = self.process
        assert process is not None and process.stderr is not None
        kept = 0
        while True:
            try:
                line = await process.stderr.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if kept < MAX_STDERR_CHARS:
                self.stderr_chunks.append(text)
                kept += len(text)
            hint = stderr_progress(text)
            active = self.active
            if hint and active is not None and active.on_progress is not None:
                with contextlib.suppress(Exception):
                    await active.on_progress(hint)

    async def _handle_request(self, message: Mapping[str, Any]) -> None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        active = self.active
        if method == "session/request_permission":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            raw_call = params.get("toolCall")
            call = raw_call if isinstance(raw_call, Mapping) else {}
            if active is None:
                # 没有活跃轮次时绝不自动同意：fail-closed。
                result: dict[str, Any] = {"outcome": {"outcome": "cancelled"}}
            else:
                disallowed, deny_kinds = local_tools_policy(active.local_tools_allowed)
                web_reason = await web_call_block_reason(call, allow_web=active.allow_web)
                if web_reason or not tool_allowed(
                    call,
                    disallowed=disallowed,
                    deny_kinds=deny_kinds,
                    allow_web=active.allow_web,
                ):
                    logger.debug(
                        "ACP 拒绝工具：name=%s kind=%s rawInput=%s options=%s",
                        tool_name_of(call),
                        call.get("kind"),
                        type(call.get("rawInput")).__name__,
                        [str(o.get("kind") or "") for o in params.get("options") or ()]
                        if isinstance(params.get("options"), Sequence)
                        else type(params.get("options")).__name__,
                    )
                    if active.on_progress is not None:
                        await active.on_progress(
                            f"{web_reason or LOCAL_TOOLS_DISABLED_HINT}（本次被拒："
                            f"{tool_name_of(call) or call.get('kind') or '未知工具'}）"
                        )
                result, permission_policy = permission_decision(
                    params,
                    cli=active.cli,
                    permission_mode=active.active_permission_mode,
                    disallowed=disallowed,
                    deny_kinds=deny_kinds,
                    allow_web=active.allow_web,
                    web_reason=web_reason,
                )
                outcome = result.get("outcome")
                outcome_kind = (
                    str(outcome.get("outcome") or "")
                    if isinstance(outcome, Mapping)
                    else str(outcome or "")
                )
                option_id = (
                    str(outcome.get("optionId") or "") if isinstance(outcome, Mapping) else ""
                )
                logger.info(
                    "ACP 权限决定 cli=%s session=%s mode=%s policy=%s tool=%s kind=%s outcome=%s "
                    "option=%s allow_web=%s web_block=%s local_tools_allowed=%s",
                    active.cli,
                    active.status["session_id"] or "-",
                    active.active_permission_mode or "-",
                    permission_policy,
                    redact_secrets(str(call.get("title") or tool_name_of(call) or "-"))[:120],
                    str(call.get("kind") or "-")[:32],
                    outcome_kind or "cancelled",
                    option_id or "-",
                    bool(active.allow_web),
                    bool(web_reason),
                    bool(active.local_tools_allowed),
                )
            with contextlib.suppress(AcpAdapterExited):
                await self._write({"jsonrpc": "2.0", "id": request_id, "result": result})
            return
        logger.debug("ACP client 收到未实现的方法：%s", method)
        with contextlib.suppress(AcpAdapterExited):
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"listener 不支持 {method}"},
                }
            )

    async def _handle_notification(self, message: Mapping[str, Any]) -> None:
        if str(message.get("method") or "") != "session/update":
            logger.debug("ACP 通知：%s", message.get("method"))
            return
        active = self.active
        if active is None or active.status["suppress_updates"]:
            return
        params = message.get("params")
        if not isinstance(params, Mapping):
            return
        session_id = params.get("sessionId")
        if (
            isinstance(session_id, str)
            and session_id
            and active.status["session_id"]
            and session_id != active.status["session_id"]
        ):
            return
        update = params.get("update")
        if not isinstance(update, Mapping):
            return
        try:
            mapper = active.mapper
            events = mapper.map_update(update)
            session_id = active.status.get("session_id")
            state = self.sessions.get(session_id) if isinstance(session_id, str) else None
            if mapper.last_config_updated and mapper.config_options is not None:
                # adapter 主动推完整 configOptions（含 currentValue）：写回常驻 session 状态，
                # 本轮/下一轮的 RunResult 都带最新观测，避免目录与 currentValue 滞后。
                if isinstance(state, dict):
                    state["configOptions"] = list(mapper.config_options)
                    state["configOptionsObserved"] = True
                logger.info(
                    "ACP 会话配置选项已更新：cli=%s session=%s options=%s",
                    active.cli,
                    session_id or "-",
                    ",".join(str(item.get("id") or "") for item in mapper.config_options) or "-",
                )
            if mapper.last_mode_updated:
                if isinstance(state, dict):
                    # 只记录通知观测；不改 `modes.currentModeId` / active_permission_mode：
                    # 权限档位仍只由握手与 set_mode 决定，通知不能提权或降权。
                    state["notifiedModeId"] = mapper.current_mode_id
                logger.info(
                    "ACP 当前模式已更新（只记录，不改权限门控）：cli=%s session=%s mode=%s",
                    active.cli,
                    session_id or "-",
                    mapper.current_mode_id,
                )
            if mapper.last_commands_updated:
                logger.info(
                    "ACP 可用命令已更新（只读记录，不启停本地工具/skills）：cli=%s count=%d",
                    active.cli,
                    len(mapper.available_commands),
                )
            for event in events:
                await _dispatch(active, event)
        except Exception:
            logger.warning(
                "ACP update 处理失败：%s",
                redact_secrets(str(update.get("sessionUpdate") or "?")),
                exc_info=True,
            )

    async def _initialize(self, turn: _Turn) -> None:
        if self.initialized:
            return
        init = await _wait_handshake(
            self.request(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "ashare-arena-listener", "version": __version__},
                },
            ),
            phase="initialize",
            budget=min(turn.timeout, HANDSHAKE_TIMEOUT_SECONDS),
        )
        protocol_version = init.get("protocolVersion")
        if protocol_version not in (None, ACP_PROTOCOL_VERSION):
            logger.warning("ACP adapter 协商到协议版本 %s（本端只实现 v1）", protocol_version)
        # `authMethods` 只是 adapter 广告支持的登录方式，不代表当前未登录（codex-acp
        # 无论是否已登录都会返回非空）。真正认证要求由后续 RPC 的 `authRequired`
        # 错误（`Authentication required`，不单凭 code -32000）表达，按 `auth` 明确失败，
        # 不读 CLI 凭据、不降级 CLI。
        capabilities = init.get("agentCapabilities")
        self.capabilities = capabilities if isinstance(capabilities, Mapping) else {}
        self.init_result = init
        self.system_capable = supports_system_prompt_append(capabilities)
        mcp_caps = (
            self.capabilities.get("mcpCapabilities")
            if isinstance(self.capabilities, Mapping)
            else None
        )
        self.supports_http_mcp = bool(isinstance(mcp_caps, Mapping) and mcp_caps.get("http"))
        self.session_caps = AcpSessionCapabilities.from_agent_capabilities(self.capabilities)
        self.can_load = self.session_caps.load_session
        self.can_resume = self.session_caps.resume
        self.initialized = True

    async def _discard_failed_session(self, session_id: str) -> None:
        """权限闸门等建会话后的失败路径：清内存记录并通知 adapter 关闭/取消新会话。

        清理记账放 `finally`：清理 RPC 的 await 若被 `CancelledError` 打断（任务取消），
        `except Exception` 接不住 BaseException，不记账就会绕过阈值。取消照常向上抛出
        （不吞），但未确认清理同样计入阈值。当前树内 turn 任务的取消源只有 daemon 退出
        （退出时 `finally` 会 `close_native_acp_runtimes()`），阈值语义不依赖该假设。
        """
        if not session_id:
            return
        self.sessions.pop(session_id, None)
        if self.active_session_id == session_id:
            self.active_session_id = ""
        cleaned = False
        try:
            if self.session_caps.close:
                await asyncio.wait_for(
                    self.request("session/close", {"sessionId": session_id}),
                    timeout=min(HANDSHAKE_TIMEOUT_SECONDS, SESSION_LOAD_TIMEOUT_SECONDS),
                )
            else:
                await self.notify("session/cancel", {"sessionId": session_id})
            cleaned = True
            logger.warning(
                "ACP 失败轮已清理本轮新建会话（session=%s，close=%s）",
                session_id,
                self.session_caps.close,
            )
        except asyncio.CancelledError:
            logger.warning(
                "ACP 失败轮清理新建会话期间被取消（session=%s，close=%s）："
                "清理未确认，计入阈值",
                session_id,
                self.session_caps.close,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 清理失败只记日志，不改变原轮失败结论
            logger.warning(
                "ACP 失败轮清理新建会话失败（session=%s）：%s",
                session_id,
                redact_secrets(str(exc)) or exc.__class__.__name__,
            )
        finally:
            await self._record_discard_outcome(cleaned)

    async def _record_discard_outcome(self, cleaned: bool) -> None:
        """未确认清理记账：达阈值回收常驻 adapter（下一轮冷启动）。

        进程已死（dead）不计：adapter 侧记录随进程消失，回收没有意义。
        唯一不计数情形：有 `session/close` 能力且 close 成功（cleaned=True，会话真的关了）。
        其余（无 close 能力 cancel 成功、close 失败/超时、清理 RPC 期间被取消）都算未确认
        清理，计入同一阈值。计数归零由 `_mark_dead()` 唯一负责（回收前不清零）；abort 被
        取消/失败时 `_abort_process` 的 finally 仍会 `_mark_dead`（连接退役、计数归零），
        后续记账因 dead 直接返回，下一轮冷启动。
        """
        if self.dead:
            return
        if self.session_caps.close and cleaned:
            return
        self.unconfirmed_discarded_sessions += 1
        if self.unconfirmed_discarded_sessions >= UNCONFIRMED_DISCARD_RECYCLE_THRESHOLD:
            discarded = self.unconfirmed_discarded_sessions
            logger.warning(
                "ACP 已丢弃 %d 条未确认清理的失败会话（close=%s，cleaned=%s；取消也算未确认）："
                "回收常驻 adapter（cli=%s，下一轮冷启动）",
                discarded,
                self.session_caps.close,
                cleaned,
                self.cli,
            )
            await self._abort_process()

    async def _discard_created_session(self, status: dict[str, Any]) -> None:
        """建会话后、发 prompt 前失败：清理本轮新建会话，并抹掉失败轮上报的会话号。

        被丢弃的会话不得再被当作「本轮创建/活跃会话」上报（N-3），否则 daemon 会把
        死会话号写进模型旁路状态，重试方也看不出会话已被回收。
        """
        if not (status["session_created"] and not status["prompt_started"]):
            return
        await self._discard_failed_session(str(status["session_id"]))
        status["session_created"] = False
        status["session_id"] = ""

    def _forget_created_session(
        self, status: dict[str, Any], *, after_prompt: bool = False
    ) -> None:
        """进程级失败（adapter 自己退出 / 超时后 abort）的收尾：只抹上报字段，不发 RPC。

        进程已死，会话号随之失效，不能再当作「本轮创建/活跃会话」上报，否则 daemon 会把
        死会话号写进模型旁路状态（口径同 N-3 / `_discard_created_session`）。分两种调用：
        - 建会话后、发 prompt 前（默认 `after_prompt=False`）：只在 `session_created and
          not prompt_started` 时抹；
        - 发 prompt 后（`after_prompt=True`，内层硬超时 abort / adapter 退出）：进程同样
          已死，`prompt_started` 不再豁免——它只决定要不要发清理 RPC，不决定会话号还准不准。
        """
        if not status["session_created"]:
            return
        if not after_prompt and status["prompt_started"]:
            return
        status["session_created"] = False
        status["session_id"] = ""

    async def _prepare_session(
        self, turn: _Turn
    ) -> tuple[
        str, bool, bool, list[dict[str, Any]], bool, list[str], str, str, str
    ]:
        """建立/恢复 session，应用 config 与权限设置，返回本轮用到的状态。"""
        await self._initialize(turn)
        status = turn.status
        servers: list[dict[str, Any]] = (
            [dict(server) for server in turn.mcp_servers] if self.supports_http_mcp else []
        )
        if servers:
            servers, mcp_notice = avoid_mcp_name_conflict(servers, cli=turn.cli)
            if mcp_notice and turn.on_progress is not None:
                await turn.on_progress(mcp_notice)
        elif turn.mcp_servers:
            message = "ACP adapter 未声明 HTTP MCP 能力，本轮未挂竞技场工具"
            logger.warning("%s（cli=%s）", message, turn.cli)
            if turn.on_progress is not None:
                await turn.on_progress(message)
        load_failed = False
        acp_session_id = ""
        system_channel = SYSTEM_CHANNEL_INLINE
        session_result: dict[str, Any] = {}
        config_options_observed = False
        resume_id = turn.resume_session_id
        mcp_fingerprint = _mcp_fingerprint(servers)
        if turn.resume_error:
            raise AcpResumeError("reuse_failed", turn.resume_error)
        resume_method = self.session_caps.resume_method
        # 常驻进程里的同一个 session 只在**本轮挂载与建会话时完全一致**才能直接复用：
        # `X-Arena-Session` 每个 wake 都不同，头变了必须重走 load/resume（或新建会话）
        # 把新头下发，否则 adapter 永久沿用第一轮的头——旧 wake 收尾后服务端按 held
        # 拒单，工具全废。
        known_in_memory = bool(resume_id) and resume_id in self.sessions
        same_headers = bool(
            known_in_memory
            and self.sessions[resume_id].get("mcpFingerprint") == mcp_fingerprint
        )
        # 只有「当前活跃会话的挂载刷新」才允许失败后静默新建。历史会话虽然还在
        # `self.sessions` 里，但已不是当前轮：恢复失败必须明确报错，不吞掉 reuse_failed。
        refresh_in_memory = bool(
            resume_id and resume_id == self.active_session_id and known_in_memory
        )
        # 挂载刷新失败/无恢复能力需要换新会话时，旧内存记录延后到新会话建成功再删。
        stale_session_id = ""
        if resume_id and resume_id == self.active_session_id and same_headers:
            # 常驻进程里的同一个 session：无需 load/resume，状态留存在 adapter 内存中。
            session_result = self.sessions[resume_id]
            config_options_observed = bool(session_result.get("configOptionsObserved", False))
            acp_session_id = resume_id
            status["session_reused"] = True
            system_channel = SYSTEM_CHANNEL_REUSED
            if turn.on_progress is not None:
                await turn.on_progress("已复用上一轮会话")
        elif resume_id and refresh_in_memory and not resume_method:
            # 挂载变了但 adapter 没有恢复能力：刷新不了内存会话的 mcpServers，
            # 只能新建会话把新头带进去（会话连续性让位给正确的授权头）。
            # 旧记录等新会话真的建成功再删：新建失败时保留记录，重试还能走同一路径。
            logger.warning(
                "ACP 会话头已变化但 adapter 未声明恢复能力（session=%s，cli=%s），本轮新建会话",
                resume_id,
                turn.cli,
            )
            stale_session_id = resume_id
            if turn.on_progress is not None:
                await turn.on_progress("会话挂载已变化，本轮新建会话")
        elif resume_id:
            if not resume_method:
                raise AcpResumeError(
                    "reuse_unsupported",
                    "当前 ACP adapter 未声明会话恢复能力（session/resume 或 loadSession），"
                    f"无法续接上一轮会话 {resume_id}；本轮未启动新会话，"
                    "请显式开始新会话后再发消息",
                )
            if self.session_caps.list_sessions and not known_in_memory:
                seen_cursors: set[str] = set()
                cursor = ""
                matched = False
                while True:
                    try:
                        listed = await asyncio.wait_for(
                            self.request(
                                "session/list",
                                session_list_params(str(turn.cwd), cursor=cursor),
                            ),
                            timeout=min(turn.timeout, SESSION_LOAD_TIMEOUT_SECONDS),
                        )
                        page_sessions, next_cursor = parse_session_list(listed)
                        matched = find_listed_session(page_sessions, resume_id, cwd=str(turn.cwd))
                    except TimeoutError:
                        logger.warning(
                            "ACP session/list 超时（session=%s），放弃本进程，本轮不新建会话",
                            resume_id,
                        )
                        await self.close()
                        raise AcpReuseTimeout(
                            "session/list 超时；本轮未启动新会话，请显式开始新会话后再发消息"
                        ) from None
                    except (
                        _AcpRpcError,
                        AcpProtocolError,
                        AcpAdapterExited,
                        OSError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        if is_auth_required_error(exc):
                            code = "auth"
                            detail = (
                                "上一轮 ACP 会话校验需要认证（session/list）："
                                f"{redact_secrets(str(exc))}；本轮未启动新会话，"
                                "请完成产品受控认证后再发消息"
                            )
                        else:
                            code = "reuse_failed"
                            detail = (
                                "上一轮 ACP 会话校验失败（session/list）："
                                f"{redact_secrets(str(exc)) or exc.__class__.__name__}；"
                                "本轮未启动新会话，请显式开始新会话后再发消息"
                            )
                        raise AcpResumeError(code, detail) from exc
                    if matched or not next_cursor or next_cursor in seen_cursors:
                        break
                    seen_cursors.add(cursor)
                    cursor = next_cursor
                if not matched:
                    raise AcpResumeError(
                        "reuse_not_found",
                        f"上一轮 ACP 会话 {resume_id} 在当前工作目录的持久会话中"
                        "不存在（session/list 未找到）；本轮未启动新会话，"
                        "请显式开始新会话后再发消息",
                    )
            status["suppress_updates"] = True
            load_params: dict[str, Any] = {
                "sessionId": resume_id,
                **session_resume_params(turn.cwd, servers),
            }
            if meta := claude_acp_session_meta(turn.cli):
                load_params["_meta"] = meta
            try:
                loaded = await asyncio.wait_for(
                    self.request(resume_method, load_params),
                    timeout=min(turn.timeout, SESSION_LOAD_TIMEOUT_SECONDS),
                )
                session_result = loaded if isinstance(loaded, dict) else {}
                config_options_observed = "configOptions" in session_result
                # DSH `session/resume` 合法回包可能只有 configOptions，不要求回显 sessionId。
                acp_session_id = resume_id
                status["session_reused"] = True
                system_channel = SYSTEM_CHANNEL_REUSED
                logger.info(
                    "ACP 会话复用成功：cli=%s method=%s adapter_session=%s origin_session=%s",
                    turn.cli,
                    resume_method,
                    acp_session_id,
                    turn.session_id or "-",
                )
                if turn.on_progress is not None:
                    await turn.on_progress("已复用上一轮会话")
            except TimeoutError:
                logger.warning("ACP 会话复用超时（session=%s），放弃本进程", resume_id)
                await self.close()
                raise AcpReuseTimeout(
                    f"{resume_method} 超时；本轮未启动新会话，请显式开始新会话后再发消息"
                ) from None
            except (
                _AcpRpcError,
                AcpProtocolError,
                AcpAdapterExited,
                OSError,
                ValueError,
            ) as exc:
                if refresh_in_memory and not is_auth_required_error(exc):
                    # 只为刷新挂载重载内存会话失败（例如 adapter 不能重新 load 活着的
                    # 会话）：让每轮都失败比丢一次会话更难用，改为新建会话把新头带进去；
                    # 会话号/复用标记如实上报，不伪装成复用成功。旧记录延后到新会话
                    # 建成功再删，新会话失败时保留记录以便重试。
                    logger.warning(
                        "ACP 会话挂载刷新失败（session=%s，method=%s）：%s；改为新建会话",
                        resume_id,
                        resume_method,
                        redact_secrets(str(exc)) or exc.__class__.__name__,
                    )
                    stale_session_id = resume_id
                    session_result = {}
                    status["suppress_updates"] = False
                    if turn.on_progress is not None:
                        await turn.on_progress("会话挂载刷新失败，本轮新建会话")
                else:
                    logger.warning(
                        "ACP 会话复用失败（session=%s，method=%s）：%s；本轮不新建会话",
                        resume_id,
                        resume_method,
                        redact_secrets(str(exc)) or exc.__class__.__name__,
                    )
                    code = "auth" if is_auth_required_error(exc) else "reuse_failed"
                    if code == "auth":
                        detail = (
                            f"上一轮 ACP 会话 {resume_id} 恢复需要认证（{resume_method}）："
                            f"{redact_secrets(str(exc))}；本轮未启动新会话，"
                            "请完成产品受控认证后再发消息"
                        )
                    else:
                        detail = (
                            f"上一轮 ACP 会话 {resume_id} 恢复失败（{resume_method}）："
                            f"{redact_secrets(str(exc)) or exc.__class__.__name__}；"
                            "本轮未启动新会话，请显式开始新会话后再发消息"
                        )
                    raise AcpResumeError(code, detail) from exc
        if not acp_session_id:
            new_params: dict[str, Any] = {
                "cwd": str(turn.cwd),
                "mcpServers": servers,
            }
            if meta := claude_acp_session_meta(turn.cli):
                new_params["_meta"] = meta
            try:
                new_channel = system_prompt_channel(
                    mode=turn.system_mode,
                    capable=self.system_capable,
                    static_text=turn.system_prompt,
                    channel_when_capable=SYSTEM_CHANNEL_ACP_NEW,
                )
            except PromptSystemUnavailable as exc:
                raise AcpProtocolError(str(exc)) from exc
            if new_channel != SYSTEM_CHANNEL_INLINE:
                new_params["systemPrompt"] = system_prompt_params(turn.system_prompt)
            try:
                new_session = await _wait_handshake(
                    self.request("session/new", new_params),
                    phase="session/new",
                    budget=min(turn.timeout, HANDSHAKE_TIMEOUT_SECONDS),
                )
            except (
                _AcpRpcError,
                AcpProtocolError,
                AcpAdapterExited,
                OSError,
                ValueError,
            ) as exc:
                if "systemPrompt" not in new_params or is_auth_required_error(exc):
                    # 认证要求与 systemPrompt 无关：不换参数重试，直接按 auth 失败收场。
                    raise
                logger.warning(
                    "session/new 拒收 systemPrompt（%s），本轮改 inline",
                    redact_secrets(str(exc)) or exc.__class__.__name__,
                )
                new_params.pop("systemPrompt")
                new_channel = SYSTEM_CHANNEL_INLINE
                new_session = await _wait_handshake(
                    self.request("session/new", new_params),
                    phase="session/new",
                    budget=min(turn.timeout, HANDSHAKE_TIMEOUT_SECONDS),
                )
            acp_session_id = str(
                new_session.get("sessionId") or new_session.get("session_id") or ""
            )
            if not acp_session_id:
                raise AcpProtocolError("session/new 没有返回 sessionId")
            session_result = new_session
            config_options_observed = "configOptions" in session_result
            system_channel = new_channel
            status["session_created"] = True
        # 失败收尾要按 status["session_id"] 找到本轮新建会话，所以先记下；
        # 旧记录删除与活跃会话切换延后到权限闸/set_mode 都成功之后：
        # 建会话后闸失败时，旧记录与活跃会话原样保留，下一轮按原 resume 重试仍可新建。
        status["session_id"] = acp_session_id
        advertised_configs = normalize_config_options(
            session_result.get("configOptions") if isinstance(session_result, Mapping) else None
        )
        if status["session_created"]:
            # 本地默认只在 session/new 的原始 configOptions 里可信：必须先于任何覆盖捕获
            status["config_defaults"] = capture_config_defaults(advertised_configs)
        if turn.config_values:
            try:
                for config_id, value in turn.config_values.items():
                    validate_config_value(advertised_configs, config_id, value)
                if not turn.config_reset:
                    # 非重置的 set_config_option 就是 owner 明确覆盖：从此会话可能残留该覆盖
                    status["config_override_applied"] = True
                for config_id, value in turn.config_values.items():
                    config_params: dict[str, Any] = {
                        "sessionId": acp_session_id,
                        "configId": config_id,
                        "value": value,
                    }
                    option_type = next(
                        item.get("type")
                        for item in advertised_configs
                        if item.get("id") == config_id
                    )
                    if option_type == "boolean":
                        config_params["type"] = "boolean"
                    config_result = await _wait_handshake(
                        self.request("session/set_config_option", config_params),
                        phase="session/set_config_option",
                        budget=min(turn.timeout, HANDSHAKE_TIMEOUT_SECONDS),
                    )
                    updated_configs = normalize_config_options(
                        config_result.get("configOptions")
                        if isinstance(config_result, Mapping)
                        else None
                    )
                    if isinstance(config_result, Mapping) and "configOptions" in config_result:
                        config_options_observed = True
                    if not updated_configs:
                        raise AcpProtocolError(
                            "session/set_config_option 没有返回 configOptions"
                        )
                    advertised_configs = updated_configs
                if turn.config_reset:
                    # ACP 没有 unset：重置后必须核对 adapter 回包 currentValue 真是本地默认
                    verify_config_applied(advertised_configs, turn.config_values)
            except _AcpRpcError as exc:
                if turn.config_reset:
                    raise ModelResetFailed(redact_secrets(str(exc))) from exc
                raise
            except AcpProtocolError as exc:
                if turn.config_reset:
                    raise ModelResetFailed(str(exc)) from exc
                raise
            logger.info(
                "ACP 会话配置已%s：cli=%s session=%s keys=%s",
                "重置" if turn.config_reset else "设置",
                turn.cli,
                acp_session_id,
                ",".join(sorted(turn.config_values)),
            )
            session_result = {**session_result, "configOptions": advertised_configs}
        # 权限档位（ACP v1 modes + session/set_mode）。默认 full 只有 adapter 实际
        # 广告该 mode id 并 set_mode 成功才 in_effect；默认 full 未广告时只按 provider
        # 顺序降级到最宽已广告模式（partial）；显式未广告/未生效 fail-closed。
        requested_mode, requested_default = resolve_permission_request(
            turn.cli,
            turn.permission_mode,
            "default" if turn.permission_mode_default else "",
        )
        raw_modes = session_result.get("modes") if isinstance(session_result, Mapping) else None
        raw_available = raw_modes.get("availableModes") if isinstance(raw_modes, Mapping) else None
        available: list[str] = []
        if isinstance(raw_available, (list, tuple)):
            for entry in raw_available:
                if isinstance(entry, Mapping) and entry.get("id"):
                    available.append(str(entry["id"]))
        current_mode = (
            str(raw_modes.get("currentModeId") or "") if isinstance(raw_modes, Mapping) else ""
        )
        active_permission_mode = ""
        permission_status = ""
        permission_detail = ""
        # `session/new` 后才能读到 adapter 广告的 availableModes：闸校验只能在
        # 此处进行；失败时（run_turn 的失败收尾）按能力 close/cancel 掉刚建的会话，
        # 避免下一轮堆积空会话。记录原始请求值供结果对账（fail-closed 时不会发出）。
        status["permission_requested"] = requested_mode
        gate_detail = ""
        if requested_mode:
            requested_mode, requested_default, gate_detail = gated_permission_request(
                turn.cli,
                requested_mode,
                requested_default,
                available,
                local_tools_allowed=turn.local_tools_allowed,
                allow_web=turn.allow_web,
            )
        # 结果里的「请求模式」按真正发给 adapter 的值上报（受限轮是降档后的受限模式）。
        status["permission_requested"] = requested_mode
        if requested_mode:
            target_mode = requested_mode
            if not available:
                if requested_default:
                    permission_status = "unsupported"
                    permission_detail = (
                        f"默认 full 模式 {requested_mode!r} 不可用：adapter 未广告任何权限模式"
                    )
                    logger.info(
                        "ACP 默认权限档位未生效（adapter 无 modes）：cli=%s session=%s requested=%s",
                        turn.cli,
                        acp_session_id,
                        requested_mode,
                    )
                else:
                    raise AcpProtocolError(
                        f"该 ACP adapter 不广告权限模式，拒绝请求的 mode={requested_mode}"
                    )
            else:
                if target_mode not in available:
                    if requested_default:
                        fallback = fallback_permission_mode(turn.cli, available)
                        if not fallback:
                            permission_status = "unsupported"
                            permission_detail = (
                                f"默认 full 模式 {requested_mode!r} 与可用模式 "
                                f"{','.join(available)} 无匹配降级"
                            )
                            target_mode = ""
                        else:
                            target_mode = fallback
                    else:
                        raise AcpProtocolError(
                            f"请求的权限模式 {requested_mode!r} 不在 adapter 广告的 "
                            f"availableModes（{','.join(available)}）内"
                        )
                if target_mode:
                    mode_result = await _wait_handshake(
                        self.request(
                            "session/set_mode",
                            {"sessionId": acp_session_id, "modeId": target_mode},
                        ),
                        phase="session/set_mode",
                        budget=min(turn.timeout, HANDSHAKE_TIMEOUT_SECONDS),
                    )
                    if isinstance(mode_result, Mapping) and isinstance(
                        mode_result.get("modes"), Mapping
                    ):
                        updated_modes = mode_result["modes"]
                        current_mode = str(updated_modes.get("currentModeId") or target_mode)
                    else:
                        current_mode = target_mode
                    if current_mode != target_mode:
                        raise AcpProtocolError(
                            f"session/set_mode 未生效：请求 {target_mode!r}，"
                            f"adapter 实际 {current_mode!r}"
                        )
                    active_permission_mode = current_mode
                    if gate_detail:
                        permission_status = "partial"
                        permission_detail = gate_detail
                    elif target_mode == requested_mode:
                        permission_status = "in_effect"
                        permission_detail = ""
                    else:
                        permission_status = "partial"
                        permission_detail = (
                            f"默认 full 模式 {requested_mode!r} 未被 adapter 广告；"
                            f"已应用最宽可用模式 {target_mode!r}"
                        )
                    logger.info(
                        "ACP 权限档位已设置：cli=%s session=%s requested=%s mode=%s status=%s",
                        turn.cli,
                        acp_session_id,
                        requested_mode,
                        active_permission_mode,
                        permission_status,
                    )
        elif turn.cli == "dsh":
            # DSH 无可请求的模式：以 session/new 广告的 currentModeId 作为观察到的当前模式。
            active_permission_mode = current_mode
            permission_status = "partial"
            permission_detail = (
                "DSH 无权限模式；工具请求仅在 request_permission 明确提供 allow 时自动选最宽 allow"
            )
        if permission_status == "partial" and permission_detail:
            logger.info(
                "ACP 权限档位真实能力为 partial：cli=%s session=%s %s",
                turn.cli,
                acp_session_id,
                permission_detail,
            )
        # 权限闸与 set_mode 都通过后新会话才算落定：此时删旧内存记录并切换活跃会话。
        # 闸/ set_mode 失败由 run_turn 收尾只清理本轮新建会话，旧记录保留供重试。
        if stale_session_id and stale_session_id != acp_session_id:
            self.sessions.pop(stale_session_id, None)
        self.active_session_id = acp_session_id
        saved_modes = dict(raw_modes) if isinstance(raw_modes, Mapping) else None
        if active_permission_mode:
            saved_modes = {
                **(saved_modes or {}),
                "currentModeId": active_permission_mode,
                "availableModes": [{"id": item} for item in available],
            }
        session_state = {
            **session_result,
            "configOptions": advertised_configs,
            "configOptionsObserved": config_options_observed,
            "modes": saved_modes,
            # 建/恢复会话时实际下发的 MCP 挂载（含 X-Arena-Session）：下一轮复用前比对。
            "mcpFingerprint": mcp_fingerprint,
        }
        self.sessions[acp_session_id] = session_state
        status["suppress_updates"] = False
        used_resume = bool(status["session_reused"] and turn.resume_prompt)
        resumed_without_system = used_resume and not turn.resume_has_system
        if turn.on_system_prompt is not None:
            await turn.on_system_prompt(
                SystemPromptState(
                    channel=(SYSTEM_CHANNEL_INLINE if resumed_without_system else system_channel),
                    context_session_id=acp_session_id,
                    load_failed=load_failed,
                    session_reused=bool(status["session_reused"]),
                    resume_supported=self.session_caps.resume_supported,
                    resume_method=self.session_caps.resume_method,
                )
            )
        prompt_text = (
            turn.prompt
            if resumed_without_system
            else (turn.resume_prompt if used_resume else turn.prompt)
        )
        if system_channel != SYSTEM_CHANNEL_INLINE and not resumed_without_system:
            dynamic_text = turn.resume_prompt_dynamic if used_resume else turn.prompt_dynamic
            prompt_text = dynamic_text or "请根据会话中的 system prompt 处理本轮唤醒。"
        if load_failed:
            prompt_text = f"{prompt_text}{LOAD_FAILED_NOTICE}"
        return (
            prompt_text,
            load_failed,
            status["session_reused"],
            advertised_configs,
            config_options_observed,
            available,
            active_permission_mode,
            permission_status,
            permission_detail,
        )

    async def _watch_cancel(self, turn: _Turn) -> None:
        if turn.cancel_check is None:
            return
        while True:
            await asyncio.sleep(CANCEL_POLL_SECONDS)
            try:
                requested = await turn.cancel_check()
            except Exception:
                logger.warning("ACP 取消检查失败", exc_info=True)
                return
            if not requested:
                continue
            turn.status["cancelled"] = True
            turn.status["stop_reason"] = "cancelled"
            with contextlib.suppress(Exception):
                await self.notify("session/cancel", {"sessionId": turn.status["session_id"]})
            if turn.prompt_future is not None and not turn.prompt_future.done():
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(turn.prompt_future), CANCEL_GRACE_SECONDS)
            if turn.prompt_future is None or not turn.prompt_future.done():
                await self._abort_process()
            return

    async def _watch_soft_timeout(self, turn: _Turn) -> None:
        assert turn.soft_timeout is not None
        await asyncio.sleep(turn.soft_timeout)
        if turn.prompt_future is None or turn.prompt_future.done():
            return
        turn.status["soft_timed_out"] = True
        logger.warning(
            "turn.soft_timeout ACP session=%s soft=%.0fs elapsed=%.1fs hard=%.0fs："
            "到点请求收尾（非对话轮）",
            turn.status["session_id"] or "-",
            turn.soft_timeout,
            time.monotonic() - turn.started,
            turn.timeout,
        )
        with contextlib.suppress(Exception):
            await self.notify("session/cancel", {"sessionId": turn.status["session_id"]})
        try:
            await asyncio.wait_for(asyncio.shield(turn.prompt_future), SOFT_WRAPUP_GRACE_SECONDS)
        except TimeoutError:
            turn.status["soft_wrapup_failed"] = True
            turn.status["timed_out"] = True
            logger.warning(
                "turn.soft_timeout ACP 收尾失败（%.0fs 内未回包），回落硬杀 session=%s",
                SOFT_WRAPUP_GRACE_SECONDS,
                turn.status["session_id"] or "-",
            )
            await self._abort_process()

    async def _abort_process(self) -> None:
        process = self.process
        try:
            if process is not None:
                await _kill_tree(process)
        finally:
            # abort 自身抛错/被取消也要让连接退役、计数归零：不能留下「进程可能还活着但
            # 连接未退役」或「计数已清零但连接未 dead（还可能被复用）」的组合。
            self._mark_dead()

    async def run_turn(self, turn: _Turn) -> RunResult:
        async with self.turn_lock:
            if self.dead or self.process is None:
                raise AcpAdapterExited("ACP adapter 已退出")
            self.last_used = time.monotonic()
            self.active = turn
            status = turn.status
            watcher: asyncio.Task[None] | None = None
            soft_watcher: asyncio.Task[None] | None = None
            load_failed = False
            advertised_configs: list[dict[str, Any]] = []
            config_options_observed = False
            available_modes: list[str] = []
            permission_status = ""
            permission_detail = ""
            # 只由本轮 set_mode 成功后填充：session/new 回包里的 currentModeId 不等于
            # 本轮生效值；通知里的 current_mode_update 同样只记录（DSH 无 set_mode）。
            active_permission_mode = ""
            prepared = False
            # item 570：DSH ACP 只报上下文占用，逐轮真实分项从本地会话日志读；
            # 基线在发 prompt 前记录，拿不到/损坏就保持未计量。
            dsh_home: Path | None = (
                resolve_dsh_home(env=self.env) if turn.cli == "dsh" else None
            )
            dsh_baseline: DshTurnBaseline | None = None
            try:
                (
                    prompt_text,
                    load_failed,
                    _reused,
                    advertised_configs,
                    config_options_observed,
                    available_modes,
                    active_permission_mode,
                    permission_status,
                    permission_detail,
                ) = await self._prepare_session(turn)
                prepared = True
                turn.active_permission_mode = active_permission_mode
                if (
                    dsh_home is not None
                    and isinstance(status["session_id"], str)
                    and status["session_id"]
                ):
                    dsh_baseline = await asyncio.to_thread(
                        read_dsh_turn_baseline,
                        sessions_root=dsh_home / "sessions",
                        cwd=turn.cwd,
                        session_id=status["session_id"],
                    )
                status["prompt_started"] = True
                turn.prompt_future = asyncio.ensure_future(
                    self.request(
                        "session/prompt",
                        {
                            "sessionId": status["session_id"],
                            "prompt": [{"type": "text", "text": prompt_text}],
                        },
                    )
                )
                watcher = asyncio.create_task(self._watch_cancel(turn))
                soft_watcher = (
                    asyncio.create_task(self._watch_soft_timeout(turn))
                    if turn.soft_timeout is not None
                    else None
                )
                try:
                    response = await asyncio.wait_for(
                        asyncio.shield(turn.prompt_future), timeout=turn.timeout
                    )
                    status["stop_reason"] = map_stop_reason(response.get("stopReason"))
                    final_usage = usage_from_prompt_result(response)
                    if final_usage is not None:
                        # 本轮上下文窗口来自先前的 usage_update：prompt 响应只有分项用量，
                        # 合并后再发，避免末尾事件把已上报的上下文事实覆盖成未提供。
                        if (
                            final_usage.get("context_used") is None
                            and turn.usage.context_used is not None
                            and turn.usage.context_size is not None
                        ):
                            final_usage = {
                                **final_usage,
                                "context_used": turn.usage.context_used,
                                "context_size": turn.usage.context_size,
                                "context_source": turn.usage.context_source or "acp_usage_update",
                                "context_updated_at": turn.usage.context_at,
                            }
                        turn.usage = turn.usage.grown(token_usage_of(final_usage))
                        if turn.on_usage is not None:
                            await turn.on_usage(turn.usage)
                        if turn.on_usage_event is not None:
                            await turn.on_usage_event(final_usage)
                except TimeoutError:
                    status["timed_out"] = True
                    status["stop_reason"] = "timeout"
                    with contextlib.suppress(Exception):
                        await self.notify("session/cancel", {"sessionId": status["session_id"]})
                    await self._abort_process()
                    # 进程已 abort：prompt 已发出也照抹（只抹字段，不再对死进程发 RPC）。
                    self._forget_created_session(status, after_prompt=True)
                except AcpAdapterExited as exc:
                    status["error"] = redact_secrets(str(exc))
                    status["error_code"] = "crash"
                    # adapter 进程已退出：同上，本轮新建的会话号不再有效。
                    self._forget_created_session(status, after_prompt=True)
                except _AcpRpcError as exc:
                    status["error"] = redact_secrets(str(exc))
                    status["error_code"] = classify_error(str(exc))
                # item 570：常驻连接不会 session/close，prompt 返回后短轮询本地日志
                # 等本轮 turn/end 落盘；token_limit 截断由上面的流式路径负责。
                if (
                    dsh_home is not None
                    and dsh_baseline is not None
                    and isinstance(status["session_id"], str)
                    and status["session_id"]
                    and not turn.usage.measured
                    and not status["error"]
                    and not status["timed_out"]
                ):
                    local_usage = await wait_dsh_turn_usage(
                        sessions_root=dsh_home / "sessions",
                        cwd=turn.cwd,
                        session_id=status["session_id"],
                        baseline=dsh_baseline,
                        timeout=DSH_USAGE_WAIT_SECONDS,
                    )
                    if local_usage is not None:
                        turn.usage = turn.usage.grown(local_usage.usage)
                        if turn.on_usage is not None:
                            await turn.on_usage(turn.usage)
                        if turn.on_usage_event is not None:
                            await turn.on_usage_event(
                                local_usage.event_payload(turn.usage)
                            )
                if status["cutoff"]:
                    with contextlib.suppress(Exception):
                        await self.notify("session/cancel", {"sessionId": status["session_id"]})
                    await self._abort_process()
                    # 进程已 abort：本轮新建的会话号随之失效，与硬超时/崩溃同口径只抹字段。
                    self._forget_created_session(status, after_prompt=True)
            except _AcpRpcError as exc:
                status["error"] = redact_secrets(str(exc))
                status["error_code"] = classify_error(str(exc))
                if status["session_created"] and not status["prompt_started"]:
                    await self._discard_created_session(status)
            except AcpAdapterExited as exc:
                status["error"] = redact_secrets(str(exc))
                status["error_code"] = "crash"
                # 进程已经没了：本轮新建的会话随之失效，只抹上报字段、不发清理 RPC。
                self._forget_created_session(status)
            except AcpProtocolError as exc:
                status["error"] = redact_secrets(str(exc))
                status["error_code"] = str(
                    getattr(exc, "code", "") or classify_error(str(exc))
                )
                if status["session_created"] and not status["prompt_started"]:
                    # 建会话后的权限/配置失败绝不留空会话：adapter 侧 close/cancel，
                    # 本连接里也不再记为活跃会话，下一轮不会误复用。
                    await self._discard_created_session(status)
            except AcpResumeError as exc:
                status["error"] = redact_secrets(str(exc))
                status["error_code"] = exc.code
            except AcpReuseTimeout as exc:
                status["error"] = redact_secrets(str(exc))
                status["error_code"] = "reuse_timeout"
            except TimeoutError as exc:
                status["timed_out"] = True
                status["stop_reason"] = "timeout"
                if isinstance(exc, _AcpHandshakeTimeout):
                    logger.warning(
                        "ACP 握手超时（%s 未在 %.1fs 内返回，cli=%s），本轮按超时收场",
                        exc.phase,
                        exc.budget,
                        turn.cli,
                    )
                else:
                    logger.warning(
                        "ACP 非握手阶段超时（cli=%s，%s），本轮按超时收场",
                        turn.cli,
                        exc.__class__.__name__,
                    )
                await self._abort_process()
                # 进程已 abort：本轮新建的会话号随进程失效，`prompt_started` 不再豁免
                # （与内层硬超时同口径）。与下面 `_AcpRpcError`/`AcpProtocolError` 不同：
                # 那些分支进程可能还活着，仍只在 prompt 未发出时清字段。当前树内 prompt
                # 之后的 await 均自行吞异常/有界超时，暂无 prompt_started=True 落到此处的
                # 路径（R2 核实），这里只是把口径对齐。
                self._forget_created_session(status, after_prompt=True)
            except (OSError, ValueError) as exc:
                status["error"] = redact_secrets(f"ACP 协议失败：{exc}")
                status["error_code"] = "protocol"
                # 与上面两个失败分支同样的收尾：建会话后、发 prompt 前的协议错误
                # 也要清理本轮新建的 adapter 会话，不留空会话记录。
                if status["session_created"] and not status["prompt_started"]:
                    await self._discard_created_session(status)
            finally:
                for task in (watcher, soft_watcher):
                    if task is not None:
                        task.cancel()
                for task in (watcher, soft_watcher):
                    if task is not None:
                        with contextlib.suppress(Exception, asyncio.CancelledError):
                            await task
                self.active = None
                self.last_used = time.monotonic()
                if self.dead:
                    self._drop_from_registry()
            try:
                for event in turn.mapper.flush():
                    await _dispatch(turn, event)
            except Exception:
                logger.warning("ACP 收尾倒出悬挂文本失败", exc_info=True)

            if prepared and isinstance(status["session_id"], str) and status["session_id"]:
                # 常驻会话：通知可能在本轮中途更新了 configOptions，收尾以会话最新观测为准，
                # 让 daemon 的轮末 report_model_options 回填服务端缓存（来源仍是 turn_session）。
                session_state = self.sessions.get(status["session_id"])
                if isinstance(session_state, dict):
                    latest_configs = session_state.get("configOptions")
                    if isinstance(latest_configs, list):
                        advertised_configs = latest_configs
                    if session_state.get("configOptionsObserved"):
                        config_options_observed = True

            duration = time.monotonic() - turn.started
            stderr_text = redact_secrets("\n".join(self.stderr_chunks))[-MAX_STDERR_CHARS:]
            if status["soft_wrapup_failed"]:
                status["timed_out"] = True
                status["error"] = ""
                status["error_code"] = ""
            cancelled = bool(
                (status["cancelled"] or status["stop_reason"] == "cancelled")
                and not status["soft_timed_out"]
            )
            error = str(status["error"])
            exit_code = 0
            if error:
                exit_code = 1
            if status["timed_out"] or cancelled:
                exit_code = (
                    self.process.returncode
                    if self.process is not None and self.process.returncode is not None
                    else -1
                )
            if error:
                logger.warning("ACP 失败（%s）：%s", status["error_code"], error)
            return RunResult(
                exit_code=exit_code,
                stdout="",
                stderr=error,
                debug_stderr=stderr_text,
                duration_s=duration,
                timed_out=bool(status["timed_out"]),
                cancelled=cancelled,
                soft_timed_out=bool(status["soft_timed_out"]),
                soft_wrapup_failed=bool(status["soft_wrapup_failed"]),
                first_output_s=status["first_output_s"],
                session_id=str(status["session_id"]) if not error else "",
                usage={"total_cost_usd": turn.mapper.cost_usd} if turn.mapper.cost_usd else {},
                token_usage=turn.usage,
                token_cutoff=bool(status["cutoff"]),
                stop_reason=map_stop_reason(
                    status["stop_reason"],
                    timed_out=bool(status["timed_out"]),
                    cancelled=cancelled,
                ),
                session_reused=bool(status["session_reused"]),
                load_failed=load_failed,
                error_code=str(status["error_code"]),
                prompt_started=bool(status["prompt_started"]),
                config_options=advertised_configs,
                config_options_observed=config_options_observed,
                session_created=bool(status.get("session_created")),
                active_session_id=str(status.get("session_id") or ""),
                config_defaults=dict(status.get("config_defaults") or {}),
                config_override_applied=bool(status.get("config_override_applied")),
                permission_mode=active_permission_mode,
                available_permission_modes=available_modes,
                permission_mode_requested=str(status.get("permission_requested") or ""),
                permission_mode_status=permission_status,
                permission_mode_detail=permission_detail,
            )

    def _drop_from_registry(self) -> None:
        if _RUNTIMES.get(self.key) is self:
            _RUNTIMES.pop(self.key, None)

    async def close(self) -> None:
        """关闭 stdin、等待退出（3s+3s），否则杀整棵进程树并取消读协程。"""
        self._mark_dead()
        self._drop_from_registry()
        process = self.process
        reader = self.reader
        stderr_task = self.stderr_task
        if process is not None:
            if process.stdin is not None and not process.stdin.is_closing():
                with contextlib.suppress(Exception):
                    process.stdin.close()
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 3.0)
                except (TimeoutError, asyncio.CancelledError):
                    with contextlib.suppress(Exception):
                        process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 3.0)
                    except (TimeoutError, asyncio.CancelledError):
                        await _kill_tree(process)
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(process.wait(), 5.0)
        for future in list(self.pending.values()):
            if not future.done():
                future.set_exception(AcpAdapterExited("ACP adapter 已关闭"))
        self.pending.clear()
        if reader is not None:
            reader.cancel()
        if stderr_task is not None and not stderr_task.done():
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(stderr_task), 1.0)
            if not stderr_task.done():
                stderr_task.cancel()
        tasks = [task for task in (reader, stderr_task) if task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


#: 每轮/每唤醒变化的环境变量：不影响 adapter 进程身份，不能进常驻 runtime 复用键。
_PER_TURN_RUNTIME_ENV = frozenset(
    {
        "ARENA_SESSION",
        "ARENA_ACCESS",
        "ARENA_WAKE_ID",
        "ARENA_EVENT_ID",
        "ARENA_TURN_ID",
        "ARENA_REQUEST_ID",
        "ARENA_TRACE_ID",
    }
)
#: 真实 profile / 认证 / 配置目录身份（只比较环境变量值，绝不读凭据文件）。
_RUNTIME_IDENTITY_ENV = frozenset(
    {
        "HOME",
        "USERPROFILE",
        "PATH",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "DSH_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "APPDATA",
        "LOCALAPPDATA",
    }
)


def _mcp_fingerprint(servers: Sequence[Mapping[str, Any]]) -> str:
    """本轮 MCP 挂载的规范化指纹（含 `X-Arena-Session` 头）。

    常驻 session 建立/恢复时记下这份指纹；复用前逐轮比对：只有挂载完全一致才能
    沿用 adapter 内存里的会话。头变了（每个 wake 的 `X-Arena-Session` 都不同）却
    继续复用，adapter 会一直拿第一轮的旧头调竞技场工具——旧 wake 已收尾后服务端
    按 held 拒单，整轮工具全废。
    """
    return json.dumps(
        [dict(server) for server in servers],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )


def _runtime_key(
    *,
    cli: str,
    argv: tuple[str, ...],
    cwd: Path,
    env: Mapping[str, str],
) -> tuple[Any, ...]:
    """常驻连接隔离键：命令 + 工作目录 + 稳定的认证/配置环境指纹。

    排除 `ARENA_SESSION` / `ARENA_ACCESS` 等每唤醒变化的变量，否则每次 wake 都换 key、
    常驻进程永不命中复用并不断累积 adapter。保留其余 `ARENA_*`（base_url / api_key /
    agent_id 等身份）与真实 profile 配置目录变量。
    """
    relevant = {
        key: value
        for key, value in env.items()
        if key not in _PER_TURN_RUNTIME_ENV
        and (key.startswith("ARENA_") or key in _RUNTIME_IDENTITY_ENV)
    }
    fingerprint = hashlib.sha256(
        repr(sorted(relevant.items())).encode("utf-8", "replace")
    ).hexdigest()[:24]
    return (cli, argv, str(cwd), fingerprint)


def _prune_runtimes(now: float) -> None:
    stale = [
        key
        for key, connection in _RUNTIMES.items()
        if connection.dead or now - connection.last_used > NATIVE_IDLE_TTL_SECONDS
    ]
    for key in stale:
        connection = _RUNTIMES.pop(key, None)
        if connection is not None:
            with contextlib.suppress(Exception):
                asyncio.create_task(connection.close())


async def run_native_acp_streaming(
    *,
    cli: str,
    command: str | Sequence[str],
    prompt: str,
    cwd: Path,
    session_id: str = "",
    resume_session_id: str = "",
    resume_error: str = "",
    resume_prompt: str = "",
    resume_has_system: bool = True,
    system_prompt: str = "",
    prompt_dynamic: str = "",
    resume_prompt_dynamic: str = "",
    system_mode: str = "auto",
    on_system_prompt: SystemPromptSink | None = None,
    mcp_servers: Sequence[Mapping[str, Any]] = (),
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS,
    token_limit: int | None = None,
    on_text: TextSink | None = None,
    on_thinking: TextSink | None = None,
    on_tool_call: JsonSink | None = None,
    on_tool_result: JsonSink | None = None,
    on_usage_event: JsonSink | None = None,
    on_progress: TextSink | None = None,
    on_usage: UsageSink | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    local_tools_allowed: bool = True,
    allow_web: bool = False,
    soft_timeout: float | None = None,
    config_values: Mapping[str, str | bool] | None = None,
    config_reset: bool = False,
    permission_mode: str | None = None,
    permission_mode_default: bool = False,
) -> RunResult:
    """常驻 ACP 传输的一轮（与 `run_acp_streaming` 同参同返回）。"""
    started = time.monotonic()
    argv = spawn_argv(command)
    if not argv or not str(argv[0]).strip():
        return RunResult(
            exit_code=127,
            stdout="",
            stderr="ACP adapter 命令为空",
            duration_s=0.0,
            error_code="protocol",
        )
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    key = _runtime_key(cli=cli, argv=argv, cwd=cwd, env=full_env)
    _prune_runtimes(time.monotonic())
    connection = _RUNTIMES.get(key)
    if connection is None or connection.dead:
        connection = _NativeConnection(cli=cli, argv=argv, cwd=cwd, env=full_env, key=key)
        try:
            await connection.start()
        except (FileNotFoundError, PermissionError, OSError) as exc:
            message = redact_secrets(f"ACP adapter 启动失败：{argv[0]}（{exc}）")
            return RunResult(
                exit_code=127,
                stdout="",
                stderr=message,
                duration_s=time.monotonic() - started,
                error_code="crash",
            )
        if len(_RUNTIMES) >= _MAX_RUNTIME_KEYS:
            oldest_key = min(_RUNTIMES, key=lambda item: _RUNTIMES[item].last_used)
            oldest = _RUNTIMES.pop(oldest_key, None)
            if oldest is not None:
                with contextlib.suppress(Exception):
                    await oldest.close()
        _RUNTIMES[key] = connection
    turn = _Turn(
        started=started,
        cli=cli,
        cwd=cwd,
        prompt=prompt,
        session_id=session_id,
        resume_session_id=resume_session_id,
        resume_error=resume_error,
        resume_prompt=resume_prompt,
        resume_has_system=resume_has_system,
        system_prompt=system_prompt,
        prompt_dynamic=prompt_dynamic,
        resume_prompt_dynamic=resume_prompt_dynamic,
        system_mode=system_mode,
        mcp_servers=mcp_servers,
        timeout=timeout,
        token_limit=token_limit,
        on_text=on_text,
        on_thinking=on_thinking,
        on_tool_call=on_tool_call,
        on_tool_result=on_tool_result,
        on_usage_event=on_usage_event,
        on_progress=on_progress,
        on_usage=on_usage,
        on_system_prompt=on_system_prompt,
        cancel_check=cancel_check,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
        soft_timeout=soft_timeout,
        config_values=config_values,
        config_reset=config_reset,
        permission_mode=permission_mode,
        permission_mode_default=permission_mode_default,
    )
    try:
        return await connection.run_turn(turn)
    finally:
        if connection.dead:
            with contextlib.suppress(Exception):
                await connection.close()
            connection._drop_from_registry()


async def close_native_acp_runtimes() -> None:
    """关闭所有常驻 adapter 进程（daemon 退出 / 测试 teardown 调用）。"""
    connections = list(_RUNTIMES.values())
    _RUNTIMES.clear()
    for connection in connections:
        with contextlib.suppress(Exception):
            await connection.close()


def native_runtime_count() -> int:
    """测试/诊断用：当前常驻连接数（不返回任何凭据）。"""
    return sum(1 for connection in _RUNTIMES.values() if not connection.dead)
