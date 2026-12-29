"""一轮对话的**传输边界**：投递任务 → 拿回 turn 事件流 → 结束时给出结果。

这个模块只回答一个问题：*把这一轮 prompt 送到 agent，并把它的产出按统一事件送回*。
具体怎么送（一轮一进程的 CLI / 常驻的 ACP adapter / 以后的长连接机器人）是边界背后的实现；
daemon 只依赖 :class:`AgentTransport`，不再出现「cli 走 runner、否则走 acp」的分支。

边界之内**不包含**：
- outbox 的落盘/补发——那属于「事件送回平台」的另一层（``turn.TurnWriter`` / ``outbox``），
  传输层只负责产出事件，断连兜底与幂等由它自己保证；
- 终态的落库与物化——传输层用 :class:`runner.RunResult` 表达「这一轮怎么结束」，
  daemon 再按它写 ``done`` / ``error``（终态只出现一次，不在事件流里重复）。

三个实现共用同一组不变量（``backend/tests/test_transport_conformance.py`` 对它们跑同一套断言）：

1. 事件 kind 只能是 :data:`TURN_EVENT_KINDS` 里的值，``done`` / ``error`` 不出现在流里；
2. 每条事件带单调递增的 ``seq``、产生时刻 ``ts`` 与本轮 ``turn_id``；
3. 工具调用与结果按 ``call_id`` 配对（实现只透传，不造配对）；
4. 一轮只有一个 :class:`RunResult`，它就是终态；取消/超时/错误都落在 result 上。

新增一个传输（例如长连接机器人）只需要：实现 ``run``（往 sink 发事件、返回 RunResult）、
给出 ``profile``（平台侧用哪种正文 kind），然后在 :func:`select_transport` 里登记探测方式。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable

from app.agent.listener.acp import (
    ACP_CLI_NAMES,
    ACP_ONLY_CLIS,
    TRANSPORT_ACP,
    TRANSPORT_AUTO,
    TRANSPORT_CLI,
    TRANSPORT_NATIVE,
    adapter_argv,
    detect_adapter,
    resolve_transport,
    run_acp_streaming,
)
from app.agent.listener.acp.dsh_config import (
    DshOverlay,
    DshOverlayError,
    resolve_dsh_overlay,
)
from app.agent.listener.prompt import (
    SYSTEM_CHANNEL_CLI_FLAG,
    SYSTEM_CHANNEL_INLINE,
    PromptSystemUnavailable,
    SystemPromptState,
    system_prompt_channel,
)
from app.agent.listener.runner import (
    CliPreset,
    RunResult,
    command_line_too_long,
    run_cli_streaming,
)
from app.agent.listener.usage import TokenUsage

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 事件词汇表
#: 传输层向 daemon 交付的事件 kind。与平台 turn 事件 kind 一一对应，但**不是**平台 kind：
#: ``delta``/``text`` 的差异由 ``TransportProfile.text_kind`` 表达，终态由 RunResult 表达。
EVENT_TEXT = "text"
EVENT_THINKING = "thinking"  # CLI 的累计快照（daemon 负责节流合并）
EVENT_THINKING_DELTA = "thinking_delta"  # ACP 的逐字增量
EVENT_TOOL_CALL = "tool_call"
EVENT_TOOL_RESULT = "tool_result"
EVENT_USAGE = "usage"  # adapter 的用量快照（进平台 usage 事件）
EVENT_TOKEN_USAGE = "token_usage"  # 归一化 TokenUsage（心跳/预算用）
EVENT_PROGRESS = "progress"
EVENT_BLOCK = "block"

TURN_EVENT_KINDS: frozenset[str] = frozenset(
    {
        EVENT_TEXT,
        EVENT_THINKING,
        EVENT_THINKING_DELTA,
        EVENT_TOOL_CALL,
        EVENT_TOOL_RESULT,
        EVENT_USAGE,
        EVENT_TOKEN_USAGE,
        EVENT_PROGRESS,
        EVENT_BLOCK,
    }
)
#: 终态不进事件流：由 daemon 根据 RunResult 只写一次。
TERMINAL_EVENT_KINDS: frozenset[str] = frozenset({"done", "error"})

#: ACP 在 auto 模式下「起不来」的错误码：只降级这一轮，不把对话弄丢。
#:
#: **不含 `auth`**（item 318）：adapter 与它降级到的 CLI 共用同一份凭据/上游，
#: 认证失败时降级只会把同一个 7 秒错误再演一遍，还让 daemon 多等一轮重试——
#: 2026-11-30 出口 IP 不在白名单的 50 分钟里，这条降级把 16 个秒败 run 翻了一倍。
#: 认证/上游故障要按「本轮根本没跑」上报（见 `daemon.unexecuted_upstream_reason`），
#: 不消耗尝试额度；`crash`（adapter 进程本身起不来）与 `protocol`（协议不兼容）
#: 是 CLI 可以绕过的实现问题，继续降级。
ACP_FALLBACK_ERROR_CODES: tuple[str, ...] = ("crash", "protocol")
#: error_code → 给人看的一句话（进 progress 与日志）。
ACP_FAILURE_HINTS: dict[str, str] = {
    "crash": "adapter 启动失败",
    "auth": "adapter 未登录或认证失败",
    "protocol": "adapter 协议不兼容",
    "permission_gate_unavailable": "受限轮没有闸兼容的权限模式，已 fail-closed",
}


@dataclass(frozen=True, slots=True)
class TurnEvent:
    """传输层交付的一条事件。"""

    kind: str
    payload: Mapping[str, Any]
    seq: int
    ts: float
    turn_id: str


@runtime_checkable
class TurnEventSink(Protocol):
    """daemon 提供的事件接收端；实现只负责 ``emit``，不关心传输方式。"""

    async def __call__(self, event: TurnEvent) -> None: ...


@dataclass(frozen=True, slots=True)
class TransportProfile:
    """传输的平台侧形状：决定 daemon 用哪种正文 kind / 事件 id 策略。"""

    name: str
    text_kind: str
    native_ids: bool

    @property
    def is_cli(self) -> bool:
        return self.name == TRANSPORT_CLI

    @property
    def is_acp(self) -> bool:
        # native 也是 ACP 语义（常驻 adapter、native session id、工具/usage 事件同形），
        # daemon 的平台分支按 is_acp 走；区别只在选择阶段 fail-closed 与报告名称。
        return self.name in (TRANSPORT_ACP, TRANSPORT_NATIVE)

    @property
    def is_native(self) -> bool:
        return self.name == TRANSPORT_NATIVE


CLI_PROFILE = TransportProfile(name=TRANSPORT_CLI, text_kind="delta", native_ids=False)
ACP_PROFILE = TransportProfile(name=TRANSPORT_ACP, text_kind="text", native_ids=True)
NATIVE_PROFILE = TransportProfile(name=TRANSPORT_NATIVE, text_kind="text", native_ids=True)


@dataclass(frozen=True, slots=True)
class TurnRequest:
    """投递一轮所需的全部输入（上下文、命令、预算、会话续用信息）。"""

    prompt: str
    full_prompt: str = ""
    command: tuple[str, ...] | None = None
    cwd: Path = Path()
    env: Mapping[str, str] | None = None
    timeout: float = 900.0
    #: 非对话轮的软超时秒数（`None` = 不启用）：到点请求本轮收尾并产出报告，不硬杀。
    #: 对话轮（origin=human）由 daemon 置 `None`；软失败才回落 `timeout` 的硬超时路径。
    soft_timeout: float | None = None
    token_limit: int | None = None
    session_id: str = ""
    #: 本轮续用的客户端会话 id：ACP 走 `session/load`，CLI 走 `--resume`。两条传输
    #: 各自只读自己那份；同时它是 `run_prompt.context_session_id` 的来源（item 243）。
    resume_session_id: str = ""
    #: 候选记录已损坏等：显式拒绝恢复（绝不悄悄 session/new），原样作为恢复失败原因。
    resume_error: str = ""
    resume_prompt: str = ""
    #: 上一轮复用记录里 system 段是真的注入过（`system_channel != inline`）。False 时
    #: ACP 续用轮改发全量 prompt，把角色/权限契约补回用户消息，而不是假装还在。
    resume_has_system: bool = True
    mcp_servers: Sequence[Mapping[str, Any]] = ()
    turn_id: str = ""
    #: 本轮要上 system 通道的静态段（item 227）。为空 = 没有可上通道的内容。
    system_prompt: str = ""
    #: **本轮正文**（`prompt`）对应的动态段：走了 system 通道时用户消息只发这一段。
    prompt_dynamic: str = ""
    #: 全量 prompt 的动态段（ACP 新开会话时用：它可能因 load 失败从增量退回全量）。
    full_dynamic: str = ""
    #: 增量 prompt 的动态段（ACP 复用成功时用）。
    resume_dynamic: str = ""
    #: `ARENA_PROMPT_SYSTEM`：auto / off / force。
    system_mode: str = "auto"
    #: 通道决定后的回调（daemon 用来记 `run_prompt.system_channel`）。
    on_system_prompt: SystemPromptSink | None = None
    #: 本机本地工具总闸（服务端 `/agent/me` 的 `local_tools_allowed`）：默认放行。
    local_tools_allowed: bool = True
    #: 出网总闸（服务端 `/agent/me` 的 `allow_web`）：默认关闭，与本地工具闸正交。
    allow_web: bool = False
    #: 仅允许 ACP 会话实报的 `model` / `reasoning_effort`（严格白名单验证，不猜值）。
    config_values: Mapping[str, str | bool] | None = None
    #: True = `config_values` 是清除覆盖后的在线重置（必须核对 adapter 返回值）：
    #: 重置失败按 `model_reset_failed` 明确失败，daemon 换新会话，绝不复用旧覆盖。
    config_reset: bool = False
    #: 逐 agent 的 ACP 权限档位请求值（provider 原生 mode id）；空=按 cli 兜底默认 full。
    #: 由 adapter 广告的 availableModes 校验后 `session/set_mode`，不是 prompt 文本。
    permission_mode: str | None = None
    #: True = 默认 full 请求（full 未广告时可如实降级 partial）；False = owner 显式选择
    #: （未广告即 fail-closed）。
    permission_mode_default: bool = False

    def prompt_for_acp(self) -> str:
        """ACP 永远发全量 prompt（复用失败时由它自己退回），CLI 由 daemon 选择增量/全量。"""
        return self.full_prompt or self.prompt


class TurnEmitter:
    """给实现用的发事件助手：统一补 seq / ts / turn_id，并挡掉未知 kind。"""

    def __init__(self, sink: TurnEventSink, turn_id: str) -> None:
        self._sink = sink
        self._turn_id = turn_id
        self._seq = 0

    async def emit(self, kind: str, payload: Mapping[str, Any] | None = None) -> None:
        if kind not in TURN_EVENT_KINDS:
            raise ValueError(f"未知传输事件 kind: {kind!r}")
        self._seq += 1
        await self._sink(
            TurnEvent(
                kind=kind,
                payload=dict(payload or {}),
                seq=self._seq,
                ts=time.time(),
                turn_id=self._turn_id,
            )
        )


CancelCheck = Callable[[], Awaitable[bool]]
#: 通道决定后的回调（item 227 的审计字段）：入参是本轮 static 段的通道 + 实际用了
#: 哪个客户端会话（item 243 S1b）。通道要等 `session/new` / `session/load` 回来才
#: 知道，会话号也只在同一时刻才确定，所以两件事一起回传。
SystemPromptSink = Callable[[SystemPromptState], Awaitable[None]]


@runtime_checkable
class AgentTransport(Protocol):
    """传输边界：投递一轮、交付事件流、返回唯一终态。"""

    profile: TransportProfile

    async def run(
        self,
        request: TurnRequest,
        sink: TurnEventSink,
        *,
        cancel_check: CancelCheck | None = None,
    ) -> RunResult: ...


# ---------------------------------------------------------------- 实现
class CliTransport:
    """现有 CLI 执行端（``runner.run_cli_streaming``）的边界实现。"""

    profile: ClassVar[TransportProfile] = CLI_PROFILE

    def __init__(
        self,
        preset: CliPreset,
        *,
        runner: Callable[..., Awaitable[RunResult]] | None = None,
    ) -> None:
        self._preset = preset
        self._runner = runner or run_cli_streaming

    async def run(
        self,
        request: TurnRequest,
        sink: TurnEventSink,
        *,
        cancel_check: CancelCheck | None = None,
    ) -> RunResult:
        emitter = TurnEmitter(sink, request.turn_id)
        base_command = request.command or self._preset.command

        # item 227：有能力（preset 有公开 flag）且 static 段合规才上 system 通道；
        # 否则 inline——正文就是改造前的 `request.prompt`，一个字节都不变。
        try:
            channel = system_prompt_channel(
                mode=request.system_mode,
                capable=self._preset.system_prompt_flag is not None,
                static_text=request.system_prompt,
                channel_when_capable=SYSTEM_CHANNEL_CLI_FLAG,
            )
        except PromptSystemUnavailable as exc:
            return RunResult(
                exit_code=1,
                stdout="",
                stderr=str(exc),
                duration_s=0.0,
                error_code="protocol",
            )
        system_args: tuple[str, ...] = ()
        if channel == SYSTEM_CHANNEL_CLI_FLAG and self._preset.system_prompt_flag:
            candidate = (*base_command, *self._preset.system_prompt_flag, request.system_prompt)
            if command_line_too_long(candidate):
                # Windows cmd.exe/`claude.cmd` 超过命令行上限会以 1 退出并用 GBK 打
                # 「命令行太长。」；静态段改走 stdin 全量，内容不丢，只是少省一次 token。
                logger.warning(
                    "CLI 命令行超长（static=%d 字），本轮 system 段退回 inline",
                    len(request.system_prompt),
                )
                channel = SYSTEM_CHANNEL_INLINE
            else:
                system_args = (*self._preset.system_prompt_flag, request.system_prompt)
        if request.on_system_prompt is not None:
            # CLI 传输的这一轮「客户端会话」就是 `--resume` 的那个；没续用（新开会话）
            # 时为空——CLI 的会话号要等进程吐出来才知道，而 prompt 快照是 spawn 前
            # 就上报的（审计先于执行），所以这里只能给 NULL，不回填事后值。
            await request.on_system_prompt(
                SystemPromptState(
                    channel=channel,
                    context_session_id=request.resume_session_id,
                    session_reused=bool(request.resume_session_id),
                    resume_supported=bool(self._preset.resume),
                    resume_method="cli --resume" if self._preset.resume else "",
                )
            )
        prompt = request.prompt
        if channel == SYSTEM_CHANNEL_INLINE:
            # 没有 system 入口的客户端只能把静态段放用户消息：续用轮也一样发全量，
            # 否则 `--resume` + 增量 prompt = 整个会话没有角色契约（旧 bug：inline 轮
            # 落库指纹为空 → 每轮都被判定「配置变了」再重建一次）。
            prompt = request.full_prompt or request.prompt
        elif request.prompt_dynamic:
            # 静态段已经在 system 里，用户消息只发动态段
            prompt = request.prompt_dynamic

        async def on_line(text: str) -> None:
            # 与旧 daemon 的 on_line 一致：纯空白行不落正文
            if not text.strip():
                return
            await emitter.emit(EVENT_TEXT, {"text": text})

        async def on_progress(message: str) -> None:
            await emitter.emit(EVENT_PROGRESS, {"message": message})

        async def on_thinking(text: str) -> None:
            await emitter.emit(EVENT_THINKING, {"text": text})

        async def on_block(block: dict[str, Any]) -> None:
            await emitter.emit(EVENT_BLOCK, {"block": block})

        async def on_usage(usage: TokenUsage) -> None:
            await emitter.emit(EVENT_TOKEN_USAGE, {"usage": usage})

        return await self._runner(
            self._preset,
            prompt,
            cwd=request.cwd,
            env=request.env,
            timeout=request.timeout,
            command=(*base_command, *system_args),
            token_limit=request.token_limit,
            on_line=on_line,
            on_progress=on_progress,
            on_thinking=on_thinking,
            on_block=on_block,
            on_usage=on_usage,
            cancel_check=cancel_check,
            soft_timeout=request.soft_timeout,
        )


class AcpTransport:
    """ACP adapter 的边界实现（``acp.transport.run_acp_streaming`` / native runtime）。

    ``profile=ACP_PROFILE`` 是既有 legacy acp 路径（auto 探测到时也走它）；
    ``profile=NATIVE_PROFILE`` 是显式 gated 的 native 路径，选择阶段 fail-closed，
    不会因 adapter 缺失/认证/协议错误改走 CLI。native 默认用常驻会话 runtime。
    """

    profile: TransportProfile = ACP_PROFILE

    def __init__(
        self,
        *,
        cli: str,
        command: str | Sequence[str],
        runner: Callable[..., Awaitable[RunResult]] | None = None,
        profile: TransportProfile | None = None,
    ) -> None:
        self._cli = cli
        self._command = command
        if profile is not None:
            self.profile = profile
        self._runner: Callable[..., Awaitable[RunResult]]
        # profile 权威：native 必须走常驻 runtime，调用方传入的 legacy ACP runner 不能覆盖它。
        if self.profile is NATIVE_PROFILE:
            from app.agent.listener.acp.native_runtime import run_native_acp_streaming

            self._runner = run_native_acp_streaming
        elif runner is not None:
            self._runner = runner
        else:
            self._runner = run_acp_streaming

    async def run(
        self,
        request: TurnRequest,
        sink: TurnEventSink,
        *,
        cancel_check: CancelCheck | None = None,
    ) -> RunResult:
        emitter = TurnEmitter(sink, request.turn_id)

        async def on_text(text: str) -> None:
            await emitter.emit(EVENT_TEXT, {"text": text})

        async def on_thinking(text: str) -> None:
            # ACP 的 agent_thought_chunk 是逐字增量
            await emitter.emit(EVENT_THINKING_DELTA, {"text": text})

        async def on_tool_call(payload: dict[str, Any]) -> None:
            await emitter.emit(EVENT_TOOL_CALL, {"payload": payload})

        async def on_tool_result(payload: dict[str, Any]) -> None:
            await emitter.emit(EVENT_TOOL_RESULT, {"payload": payload})

        async def on_usage_event(payload: dict[str, Any]) -> None:
            await emitter.emit(EVENT_USAGE, {"payload": payload})

        async def on_progress(message: str) -> None:
            await emitter.emit(EVENT_PROGRESS, {"message": message})

        async def on_usage(usage: TokenUsage) -> None:
            await emitter.emit(EVENT_TOKEN_USAGE, {"usage": usage})

        return await self._runner(
            cli=self._cli,
            command=self._command,
            prompt=request.prompt_for_acp(),
            resume_session_id=request.resume_session_id,
            resume_error=request.resume_error,
            resume_prompt=request.resume_prompt,
            resume_has_system=request.resume_has_system,
            # item 227：ACP 自己按 initialize 广播的能力决定走通道还是 inline；
            # system 段只在 session/new 注入一次，复用轮一个字节都不发。
            system_prompt=request.system_prompt,
            prompt_dynamic=request.full_dynamic,
            resume_prompt_dynamic=request.resume_dynamic,
            system_mode=request.system_mode,
            on_system_prompt=request.on_system_prompt,
            cwd=request.cwd,
            session_id=request.session_id,
            mcp_servers=request.mcp_servers,
            env=request.env,
            timeout=request.timeout,
            token_limit=request.token_limit,
            on_text=on_text,
            on_thinking=on_thinking,
            on_tool_call=on_tool_call,
            on_tool_result=on_tool_result,
            on_usage_event=on_usage_event,
            on_progress=on_progress,
            on_usage=on_usage,
            cancel_check=cancel_check,
            local_tools_allowed=request.local_tools_allowed,
            allow_web=request.allow_web,
            soft_timeout=request.soft_timeout,
            config_values=request.config_values,
            config_reset=request.config_reset,
            permission_mode=request.permission_mode,
            permission_mode_default=request.permission_mode_default,
        )


class FailedTransport:
    """探测/配置阶段就失败的一轮：不启动任何进程，只把原因作为终态返回。

    profile 与 cli 相同（旧的 ``transport_error`` 分支也保持正文用 ``delta``、会话续用按
    cli 判断），所以 daemon 不需要为「失败」再写一条特殊路径。
    """

    profile: ClassVar[TransportProfile] = CLI_PROFILE

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def run(
        self,
        request: TurnRequest,
        sink: TurnEventSink,
        *,
        cancel_check: CancelCheck | None = None,
    ) -> RunResult:
        return RunResult(
            exit_code=127,
            stdout="",
            stderr=self.reason,
            duration_s=0.0,
            error_code="auth" if "认证" in self.reason else "crash",
        )


# ---------------------------------------------------------------- 工厂
@dataclass(frozen=True)
class TransportSelection:
    """一次唤醒选中的传输，以及「这一轮还能不能降级」的判定。"""

    transport: AgentTransport
    requested: str
    acp_command: str = ""
    error: str = ""
    fallback_reason: str = ""
    _cli_fallback: Callable[[], AgentTransport] | None = field(default=None, repr=False)

    def fallback_after_failure(
        self, active: AgentTransport, result: RunResult
    ) -> tuple[AgentTransport, str] | None:
        """auto + 正在跑 ACP + 起不来 → 返回 (cli 实现, 给人看的原因)。

        显式 acp 不降级（错误由 daemon 落 error 事件）；已经降级过（active 不是 ACP）也不再降。
        `session/prompt` 已经发出后的失败（agent 报错、上下文过长等）不降级：那说明 adapter
        已经正常跑进模型回合，CLI 重跑只会再撞同一错误并丢掉原始报错。
        """
        if self.requested != TRANSPORT_AUTO or not active.profile.is_acp:
            return None
        if result.prompt_started:
            return None
        if result.error_code not in ACP_FALLBACK_ERROR_CODES:
            return None
        if self._cli_fallback is None:
            return None
        hint = ACP_FAILURE_HINTS.get(result.error_code, result.error_code)
        return self._cli_fallback(), hint


def select_transport(
    cli: str,
    preset: CliPreset,
    *,
    configured: str = "",
    acp_command: str = "",
    cli_runner: Callable[..., Awaitable[RunResult]] | None = None,
    acp_runner: Callable[..., Awaitable[RunResult]] | None = None,
    detect: Callable[..., Mapping[str, Any]] | None = None,
    resolve: Callable[..., str] | None = None,
    dsh_overlay_resolver: Callable[[], DshOverlay | None] | None = None,
) -> TransportSelection:
    """按配置/探测选出一条传输。**探测与降级判定都在这里，daemon 不再关心实现细节。**

    行为与抽边界前逐字等价（DSH 例外，见下）：
    - ``transport=cli`` → 直接 cli，绝不调用探测（DSH 不接受 ``cli``，解析即报错）；
    - ``transport=auto``（默认）→ 有 adapter 走 ACP；没有就 cli，并把原因写进 ``fallback_reason``；
      **DSH 没有聊天 CLI 降级路径**：auto 同样探测，探测不到/起不来一律写 ``error``（fail-closed）；
    - ``transport=acp`` → adapter 缺失/配置错写进 ``error``（该轮错误，不静默改道）；
    - 未知 transport / 强制 acp 但 CLI 没有 adapter / DSH 强制 cli → ``resolve_transport`` 的 ValueError 进 ``error``。

    只有 claude / codex 会拿到 ``_cli_fallback``；DSH 的 ACP 在 prompt 前崩溃也不降级到
    ``dsh -p``（该 CLI 没有 ACP 会话语义，降级只会每轮失败）。

    DSH 额外把用户本机 DSH profile 里的自定义模型/provider（``llm-pi-ai``）与默认模型
    继承到 ``dsh --profile acp``：由 :mod:`app.agent.listener.acp.dsh_config` 合成最小
    ``--patch`` overlay 追加在启动参数末尾；不静默套官方默认模型（见该模块文档）。
    """
    detect_fn = detect or detect_adapter
    resolve_fn = resolve or resolve_transport
    acp_only = cli in ACP_ONLY_CLIS

    def make_cli() -> AgentTransport:
        return CliTransport(preset, runner=cli_runner)

    active: AgentTransport = make_cli()
    error = ""
    fallback_reason = ""
    requested = TRANSPORT_CLI
    detected_command = ""
    try:
        requested = resolve_fn(cli, configured=configured)
    except ValueError as exc:
        error = str(exc)

    if not error and requested != TRANSPORT_CLI and cli in ACP_CLI_NAMES:
        detection = detect_fn(cli, configured=acp_command)
        if detection["available"]:
            executable = str(detection["path"])
            argv = adapter_argv(cli, executable)
            overlay: DshOverlay | None = None
            if cli == "dsh":
                overlay_resolver = dsh_overlay_resolver or resolve_dsh_overlay
                try:
                    overlay = overlay_resolver()
                except DshOverlayError as exc:
                    error = str(exc)
                if overlay is not None and overlay.error:
                    error = overlay.error
                elif not error and overlay is not None and overlay.patch_path:
                    # --patch 是官方 launcher 的可见层 overlay（后于 profile/home patch 生效）。
                    argv = (*argv, "--patch", overlay.patch_path)
            if not error:
                # AcpTransport.run 需要 command；单个可执行文件仍传 str 兼容既有 runner 桩。
                command: str | tuple[str, ...] = argv[0] if len(argv) == 1 else argv
                profile = NATIVE_PROFILE if requested == TRANSPORT_NATIVE else ACP_PROFILE
                active = AcpTransport(
                    cli=cli,
                    command=command,
                    runner=acp_runner if profile is not NATIVE_PROFILE else None,
                    profile=profile,
                )
                detected_command = " ".join(argv)
                logger.info(
                    "transport=%s adapter=%s source=%s",
                    profile.name,
                    detected_command,
                    detection.get("source", ""),
                )
        elif acp_only or requested in (TRANSPORT_ACP, TRANSPORT_NATIVE):
            # 显式 acp/native，或只能走 ACP 的 DSH（连 auto 都不降级）：缺失/配置错 fail-closed。
            error = str(detection["reason"])
        else:
            fallback_reason = f"ACP 不可用：{detection['reason']}，已降级 cli"
            logger.warning("transport=cli %s", fallback_reason)

    if error:
        active = FailedTransport(error)
    logger.info(
        "transport=%s（请求 %s）adapter=%s",
        active.profile.name,
        requested,
        detected_command or "-",
    )
    return TransportSelection(
        transport=active,
        requested=requested,
        acp_command=detected_command,
        error=error,
        fallback_reason=fallback_reason,
        _cli_fallback=None if acp_only else make_cli,
    )
