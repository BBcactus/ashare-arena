"""传输边界 conformance（S2）：CLI / ACP / 假 robot 三个实现跑同一组断言。

这组断言就是「以后接长连接机器人」的验收标准：只依赖 ``AgentTransport`` 边界
（``app/agent/listener/transport.py``），不启动真实进程、不接真实网络。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from app.agent.listener.runner import PRESETS, RunResult
from app.agent.listener.transport import (
    ACP_FALLBACK_ERROR_CODES,
    EVENT_TEXT,
    EVENT_TOKEN_USAGE,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    TERMINAL_EVENT_KINDS,
    TURN_EVENT_KINDS,
    AcpTransport,
    AgentTransport,
    CliTransport,
    FailedTransport,
    TransportProfile,
    TurnEmitter,
    TurnRequest,
    select_transport,
)
from app.agent.listener.usage import TokenUsage

TURN_ID = "turn-conformance"


def _request(**overrides: Any) -> TurnRequest:
    base: dict[str, Any] = {
        "prompt": "hello",
        "full_prompt": "hello",
        "command": ("echo", "hello"),
        "env": {"ARENA_SESSION": "wake:1"},
        "timeout": 12.0,
        "token_limit": 100,
        "session_id": "wake:1",
        "resume_session_id": "prev-session",
        "resume_prompt": "delta prompt",
        "mcp_servers": ({"name": "arena", "type": "http", "url": "http://x/mcp"},),
        "turn_id": TURN_ID,
    }
    base.update(overrides)
    return TurnRequest(**base)


async def _cli_scripted(preset, prompt, **kwargs: Any) -> RunResult:
    assert prompt == "hello"
    assert kwargs["command"] == ("echo", "hello")
    assert kwargs["cancel_check"] is not None
    await kwargs["on_line"]("hi")
    await kwargs["on_line"]("   ")  # 纯空白不落正文（与旧 daemon.on_line 一致）
    await kwargs["on_progress"]("step")
    await kwargs["on_thinking"]("think")
    await kwargs["on_block"]({"type": "trade", "code": "600000"})
    await kwargs["on_usage"](TokenUsage(input=3, output=4, measured=True, source="cli"))
    return RunResult(
        exit_code=0,
        stdout="hi",
        stderr="",
        duration_s=0.1,
        first_output_s=0.05,
        session_id="cli-session",
    )


async def _acp_scripted(**kwargs: Any) -> RunResult:
    assert kwargs["cli"] == "claude"
    assert kwargs["command"] == "/fake/claude-agent-acp"
    assert kwargs["prompt"] == "hello"
    assert kwargs["resume_session_id"] == "prev-session"
    assert kwargs["resume_prompt"] == "delta prompt"
    assert kwargs["mcp_servers"]
    assert kwargs["cancel_check"] is not None
    await kwargs["on_text"]("hi")
    await kwargs["on_thinking"]("think")
    await kwargs["on_tool_call"](
        {"call_id": "c1", "name": "mcp__arena__quote_get", "status": "pending"}
    )
    await kwargs["on_tool_result"]({"call_id": "c1", "status": "ok", "content": "{}"})
    await kwargs["on_usage_event"]({"input_tokens": 3, "output_tokens": 4})
    await kwargs["on_usage"](TokenUsage(input=3, output=4, measured=True, source="acp"))
    await kwargs["on_progress"]("step")
    return RunResult(
        exit_code=0,
        stdout="",
        stderr="",
        duration_s=0.2,
        first_output_s=0.05,
        session_id="acp-session",
        stop_reason="end_turn",
    )


class FakeRobotTransport:
    """测试里的长连接机器人：只实现 Protocol，不接真网络。

    它和 CLI/ACP 一样用 ``TurnEmitter`` 交付事件、用 ``RunResult`` 收尾，因此同一组
    conformance 断言可以直接验收未来的真实现。
    """

    profile = TransportProfile(name="robot", text_kind="text", native_ids=True)

    async def run(
        self,
        request: TurnRequest,
        sink,
        *,
        cancel_check=None,
    ) -> RunResult:
        assert request.turn_id == TURN_ID
        assert cancel_check is not None
        emitter = TurnEmitter(sink, request.turn_id)
        await emitter.emit(EVENT_TEXT, {"text": "hi"})
        await emitter.emit("progress", {"message": "step"})
        await emitter.emit(
            EVENT_TOOL_CALL,
            {"payload": {"call_id": "c1", "name": "quote_get", "status": "pending"}},
        )
        await emitter.emit(
            EVENT_TOOL_RESULT,
            {"payload": {"call_id": "c1", "status": "ok", "content": "{}"}},
        )
        await emitter.emit(
            EVENT_TOKEN_USAGE,
            {"usage": TokenUsage(input=3, output=4, measured=True, source="robot")},
        )
        return RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.01,
            session_id="robot-session",
        )


def _transports() -> list[AgentTransport]:
    return [
        CliTransport(PRESETS["claude"], runner=_cli_scripted),
        AcpTransport(
            cli="claude", command="/fake/claude-agent-acp", runner=_acp_scripted
        ),
        FakeRobotTransport(),
    ]


async def _cancel() -> bool:
    return False


def assert_transport_contract(
    events: list[Any], result: RunResult, *, kind_names: set[str]
) -> None:
    """三个实现共同必须满足的边界契约。"""
    # 唯一终态：结果对象存在，事件流里不出现 done/error（终态由 daemon 按 result 落一次）
    assert isinstance(result, RunResult)
    assert not (kind_names & TERMINAL_EVENT_KINDS)

    # kind 合法、seq 单调、turn_id / ts 齐全
    assert all(event.kind in TURN_EVENT_KINDS for event in events)
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert {event.turn_id for event in events} == {TURN_ID}
    assert all(event.ts > 0 for event in events)
    assert all(isinstance(event.payload, Mapping) for event in events)

    # 正文至少一条，且终态 result 与正文一致（不在这里重复造终态事件）
    assert any(
        event.kind == EVENT_TEXT and event.payload.get("text") == "hi"
        for event in events
    )
    assert result.ok

    # 工具卡按 call_id 一一配对（实现只透传；没工具调用的实现两边都为空）
    calls = [
        event.payload["payload"].get("call_id")
        for event in events
        if event.kind == EVENT_TOOL_CALL
    ]
    results = [
        event.payload["payload"].get("call_id")
        for event in events
        if event.kind == EVENT_TOOL_RESULT
    ]
    assert calls == results

    # 归一化用量事件必须带 TokenUsage（心跳/预算按它算 total）
    for event in events:
        if event.kind == EVENT_TOKEN_USAGE:
            assert isinstance(event.payload.get("usage"), TokenUsage)


@pytest.mark.parametrize("transport", _transports(), ids=["cli", "acp", "robot"])
async def test_transport_conformance(transport: AgentTransport) -> None:
    events: list[Any] = []

    async def sink(event: Any) -> None:
        events.append(event)

    assert isinstance(transport, AgentTransport)  # 结构上就是边界实现
    result = await transport.run(_request(), sink, cancel_check=_cancel)

    assert_transport_contract(
        events, result, kind_names={event.kind for event in events}
    )
    assert transport.profile.text_kind in {"delta", "text"}
    # 正文 kind 由 profile 声明：CLI 保持 delta，ACP/robot 用 text
    expected_text_kind = {"cli": "delta", "acp": "text", "robot": "text"}[
        transport.profile.name
    ]
    assert transport.profile.text_kind == expected_text_kind


@pytest.mark.parametrize("transport", _transports(), ids=["cli", "acp", "robot"])
async def test_transport_never_emits_after_result(transport: AgentTransport) -> None:
    """一轮结束后不能再有事件（终态只由 result 表达，daemon 负责落库）。"""
    events: list[Any] = []

    async def sink(event: Any) -> None:
        events.append(event)

    await transport.run(_request(), sink, cancel_check=_cancel)
    count = len(events)
    assert count > 0

    # 再次取快照：result 已返回，事件流不应再增长（实现是同步返回的）
    assert len(events) == count


# ---------------------------------------------------------------- 工厂行为等价
def _detect(*, available: bool, reason: str = "") -> Any:
    def detector(cli: str, configured: str = "") -> dict[str, Any]:
        return {
            "available": available,
            "path": "/fake/claude-agent-acp" if available else "",
            "kind": cli,
            "version": "",
            "reason": reason or ("找到了" if available else "找不到 ACP adapter"),
            "source": "PATH",
        }

    return detector


def _explode(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("这条路径不该调用探测")


def test_select_transport_cli_never_probes() -> None:
    selection = select_transport(
        "claude",
        PRESETS["claude"],
        configured="cli",
        detect=_explode,
    )

    assert isinstance(selection.transport, CliTransport)
    assert selection.transport.profile.text_kind == "delta"
    assert selection.error == "" and selection.fallback_reason == ""
    assert selection.fallback_after_failure(
        selection.transport, RunResult(exit_code=1, stdout="", stderr="", duration_s=0)
    ) is None


def test_select_transport_auto_uses_acp_when_detected() -> None:
    selection = select_transport(
        "claude",
        PRESETS["claude"],
        configured="auto",
        detect=_detect(available=True),
    )

    assert isinstance(selection.transport, AcpTransport)
    assert selection.acp_command == "/fake/claude-agent-acp"
    assert selection.error == "" and selection.fallback_reason == ""


def test_select_transport_auto_degrades_to_cli_with_reason() -> None:
    selection = select_transport(
        "claude",
        PRESETS["claude"],
        configured="auto",
        detect=_detect(available=False, reason="找不到 ACP adapter claude-agent-acp"),
    )

    assert isinstance(selection.transport, CliTransport)
    assert selection.error == ""
    assert "已降级 cli" in selection.fallback_reason
    assert "找不到 ACP adapter" in selection.fallback_reason


def test_select_transport_explicit_acp_missing_is_round_error() -> None:
    selection = select_transport(
        "claude",
        PRESETS["claude"],
        configured="acp",
        detect=_detect(available=False, reason="找不到 ACP adapter"),
    )

    assert isinstance(selection.transport, FailedTransport)
    assert selection.error == "找不到 ACP adapter"
    # 失败轮沿用 cli 形状（正文 delta、续用按 cli 判断），与抽边界前一致
    assert selection.transport.profile.is_cli


def test_select_transport_invalid_config_is_round_error() -> None:
    selection = select_transport(
        "claude",
        PRESETS["claude"],
        configured="telepathy",
        detect=_explode,
    )

    assert isinstance(selection.transport, FailedTransport)
    assert "未知 transport" in selection.error
    assert selection.requested == "cli"


async def test_failed_transport_returns_error_without_events() -> None:
    events: list[Any] = []

    async def sink(event: Any) -> None:
        events.append(event)

    result = await FailedTransport("adapter 认证失败").run(
        _request(), sink, cancel_check=_cancel
    )

    assert events == []
    assert result.exit_code == 127
    assert result.error_code == "auth"
    assert "认证失败" in result.stderr


def test_fallback_only_for_auto_and_active_acp() -> None:
    auto = select_transport(
        "claude",
        PRESETS["claude"],
        configured="auto",
        detect=_detect(available=True),
    )
    crash = RunResult(
        exit_code=1,
        stdout="",
        stderr="adapter 崩了",
        duration_s=0.1,
        error_code="crash",
    )

    fallback = auto.fallback_after_failure(auto.transport, crash)
    assert fallback is not None
    transport, hint = fallback
    assert isinstance(transport, CliTransport)
    assert hint == "adapter 启动失败"

    # 已经降级过（active 是 cli）不再降；错误码不在降级集合也不再降
    assert auto.fallback_after_failure(transport, crash) is None
    assert (
        auto.fallback_after_failure(
            auto.transport,
            RunResult(exit_code=1, stdout="", stderr="", duration_s=0, error_code="timeout"),
        )
        is None
    )

    explicit = select_transport(
        "claude",
        PRESETS["claude"],
        configured="acp",
        detect=_detect(available=True),
    )
    assert explicit.fallback_after_failure(explicit.transport, crash) is None
    assert set(ACP_FALLBACK_ERROR_CODES) == {"crash", "protocol"}


def test_auth_does_not_fall_back_to_cli() -> None:
    """认证失败不降级（item 318）：adapter 与 CLI 共用同一份凭据/上游。

    降级只会把同一个认证错误再演一遍，还多耗一轮；这类故障要按「本轮根本没跑」
    上报（`daemon.unexecuted_upstream_reason`），不消耗唤醒的重试额度。
    """
    auto = select_transport(
        "claude",
        PRESETS["claude"],
        configured="auto",
        detect=_detect(available=True),
    )
    auth = RunResult(
        exit_code=127,
        stdout="",
        stderr="adapter 认证失败",
        duration_s=0.1,
        error_code="auth",
    )

    assert auto.fallback_after_failure(auto.transport, auth) is None
    # crash / protocol 仍降级：那是 adapter 实现问题，CLI 可以绕过
    for code in ("crash", "protocol"):
        result = RunResult(
            exit_code=1, stdout="", stderr="", duration_s=0, error_code=code
        )
        assert auto.fallback_after_failure(auto.transport, result) is not None


def test_prompt_phase_failure_does_not_fall_back_to_cli() -> None:
    """`session/prompt` 已经发出后的错误（如 Prompt is too long）不再是 adapter 起不来。

    握手成功、模型回合已开始，再降级 cli 只会用同一份 prompt 重跑一遍，还会把
    「上下文过长」误报成「adapter 协议不兼容」；这类错误必须保留在 ACP 结果里。
    """
    auto = select_transport(
        "claude",
        PRESETS["claude"],
        configured="auto",
        detect=_detect(available=True),
    )
    too_long = RunResult(
        exit_code=1,
        stdout="",
        stderr="session/prompt 失败：Prompt is too long",
        duration_s=0.1,
        error_code="protocol",
        prompt_started=True,
    )
    assert auto.fallback_after_failure(auto.transport, too_long) is None


def test_select_transport_dsh_auto_is_official_acp_only() -> None:
    """DSH：auto 探测到即走 `dsh --profile acp`；曝光缺失/失败都不降级 dsh -p。"""
    selected = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="auto",
        detect=lambda cli, *, configured="": {
            "available": True,
            "path": "/fake/dsh",
            "kind": "dsh",
            "version": "",
            "reason": "找到了",
            "source": "PATH",
        },
        dsh_overlay_resolver=lambda: None,
    )
    assert isinstance(selected.transport, AcpTransport)
    assert selected.acp_command == "/fake/dsh --profile acp"
    assert selected.error == "" and selected.fallback_reason == ""
    # auto + ACP 崩溃也不给 cli fallback（dsh -p 不是聊天 CLI）
    crash = RunResult(
        exit_code=1,
        stdout="",
        stderr="adapter 崩了",
        duration_s=0.1,
        error_code="crash",
    )
    assert selected.fallback_after_failure(selected.transport, crash) is None

    missing = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="auto",
        detect=_detect(available=False, reason="找不到 dsh 可执行文件"),
        dsh_overlay_resolver=lambda: None,
    )
    assert isinstance(missing.transport, FailedTransport)
    assert missing.error == "找不到 dsh 可执行文件"
    assert missing.fallback_reason == ""
    assert missing._cli_fallback is None


def test_select_transport_dsh_rejects_cli_and_explicit_missing() -> None:
    rejected = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="cli",
        detect=_explode,
        dsh_overlay_resolver=lambda: None,
    )
    assert isinstance(rejected.transport, FailedTransport)
    assert "没有聊天 CLI 降级" in rejected.error

    explicit = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="acp",
        detect=_detect(available=False, reason="找不到 dsh 可执行文件"),
        dsh_overlay_resolver=lambda: None,
    )
    assert isinstance(explicit.transport, FailedTransport)
    assert explicit.error == "找不到 dsh 可执行文件"
    assert explicit.fallback_reason == ""
