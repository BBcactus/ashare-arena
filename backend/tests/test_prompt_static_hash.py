"""item 227 追加：system 段只在会话新建时注入一次，static 指纹变了就换会话。

owner 的要求（原话）：「每次新会话或切换会话时，system_prompt 只要添加一次就够了，
不然没法命中前缀缓存，systemprompt 不要轻易随便改动，要改和添加就切换会话」。

三条门禁：

1. 第二次唤醒走复用且 **ACP 请求里没有** `systemPrompt`（复用轮 `system_channel=reused`）；
2. static 文本变一个字符 → 下一次唤醒换新会话并注入，`progress` 里有说明；
3. CLI 路径两次唤醒传的 system 文本逐字节相同（前缀缓存的前提）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agent.listener import daemon as daemon_mod
from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    cli_static_key,
    decode_record,
    encode_record,
    reuse_verdict,
)
from app.agent.listener.prompt import (
    SYSTEM_CHANNEL_ACP_NEW,
    SYSTEM_CHANNEL_INLINE,
    SYSTEM_CHANNEL_REUSED,
    EventDelta,
    SystemPromptState,
    split_prompt,
    static_fingerprint,
)
from app.agent.listener.runner import RunResult
from tests.test_listener import FakeTurnClient, _ctx


def _static_hash(ctx: Any) -> str:
    return static_fingerprint(split_prompt(ctx).static)


def _install_fake_acp(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict],
    channels: list[str],
    *,
    session_id: str = "sess-acp",
    scripted_channels: list[str] | None = None,
) -> None:
    """装假 ACP 传输。

    `scripted_channels` 按调用顺序预置通道（用一条 pop 一条），用于复现「adapter
    不支持 systemPrompt → inline」；用完后回到真实语义按 resume 有无推导。
    """
    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "kind": cli,
            "version": "",
            "reason": "找到 /fake/claude-agent-acp",
            "source": "PATH",
        },
    )

    async def fake_acp(**kwargs: Any) -> RunResult:
        calls.append(kwargs)
        # 真 transport 由 initialize 能力 + 有没有 resume 决定通道，这里等价复现：
        # 复用轮 = reused（一个字节的 systemPrompt 都不发），新会话 = 注入一次。
        # 预置通道用完前优先用它，用来复现「adapter 不支持 systemPrompt → inline」。
        channel = scripted_channels.pop(0) if scripted_channels else (
            SYSTEM_CHANNEL_REUSED
            if kwargs["resume_session_id"]
            else SYSTEM_CHANNEL_ACP_NEW
        )
        channels.append(channel)
        callback = kwargs.get("on_system_prompt")
        if callback is not None:
            # 与真 transport 同形：复用轮沿用 `resume_session_id`，新开会话用新 id，
            # inline 轮没有会话（NULL）
            context_session_id = (
                ""
                if channel == SYSTEM_CHANNEL_INLINE
                else (kwargs["resume_session_id"] or session_id)
            )
            await callback(
                SystemPromptState(
                    channel=channel, context_session_id=context_session_id
                )
            )
        await kwargs["on_text"]("本轮没有动作。")
        return RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.1,
            session_id=session_id,
            stop_reason="end_turn",
            session_reused=bool(kwargs["resume_session_id"]),
        )

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)


def _listener(
    tmp_path: Path, *, transport: str, contexts: list[Any], cli: str = "claude"
):
    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=7, cli=cli, workdir=tmp_path, transport=transport
        )
    )
    client = FakeTurnClient()
    listener.client = client
    pending = list(contexts)

    async def fake_context(item: dict) -> tuple:
        return (pending.pop(0), EventDelta(window=2, new=2, since_last_wake=True))

    listener._context = fake_context  # type: ignore[method-assign]
    return listener, client


async def test_second_wake_reuses_session_without_system_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一次新建并注入；第二次复用，通道记 `reused`（transport 不再发 systemPrompt）。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s1"})
    listener, client = _listener(tmp_path, transport="acp", contexts=[ctx, ctx])
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = {
        "session_id": "wake:95",
        "run_id": 51,
        "agent_id": 7,
        "event_payload": {"batch_id": "turn-s1"},
    }
    first = await listener._run_session(item)
    assert first is not None and first.outcome == "acted"
    record = decode_record(client.session_id)
    assert record is not None and record.session_id == "sess-acp"
    assert record.static_hash == _static_hash(ctx)  # 指纹落进会话记录

    second = await listener._run_session(item)
    assert second is not None and second.outcome == "acted"

    assert calls[0]["resume_session_id"] == ""
    assert calls[1]["resume_session_id"] == "sess-acp"
    assert channels == [SYSTEM_CHANNEL_ACP_NEW, SYSTEM_CHANNEL_REUSED]
    # 复用轮不再带一份「复用时的 static 段」：transport 侧根本不会发 systemPrompt
    assert "resume_system_prompt" not in calls[1]
    # 审计：第二轮系统通道是 reused，且本轮没有注入字数
    second_reports = [r for r in client.reported if r["session_id"] == "wake:95"][-2:]
    assert {r["system_channel"] for r in second_reports} == {SYSTEM_CHANNEL_REUSED}
    assert {r["system_chars"] for r in second_reports} == {0}


async def test_static_change_opens_new_session_and_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """static 变一个字符：不 resume、新开会话重新注入，并在本轮进度里说明。"""
    first_ctx = _ctx(agent_name="阿武", event_payload={"batch_id": "turn-s2"})
    changed_ctx = _ctx(agent_name="阿虎", event_payload={"batch_id": "turn-s2"})
    assert _static_hash(first_ctx) != _static_hash(changed_ctx)

    listener, client = _listener(
        tmp_path, transport="acp", contexts=[first_ctx, changed_ctx]
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = {
        "session_id": "wake:96",
        "run_id": 52,
        "agent_id": 7,
        "event_payload": {"batch_id": "turn-s2"},
    }
    await listener._run_session(item)
    old_record = decode_record(client.session_id)
    assert old_record is not None

    await listener._run_session(item)

    # 不做 resume、直接新开并注入（会话里的 system 提示词是旧的，续上等于两套契约）
    assert calls[1]["resume_session_id"] == ""
    assert channels[-1] == SYSTEM_CHANNEL_ACP_NEW
    progress = [
        payload["message"]
        for _, event in client.batches
        if event["kind"] == "progress"
        for payload in [event["payload"]]
    ]
    assert any("system 段变更" in message and "已换新会话" in message for message in progress)
    new_record = decode_record(client.session_id)
    assert new_record is not None
    assert new_record.static_hash == _static_hash(changed_ctx)
    assert new_record.static_hash != old_record.static_hash


async def test_cli_system_prompt_text_is_byte_identical_across_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 每轮新进程，但 `--append-system-prompt` 的文本必须逐字节稳定。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s3"})
    listener, client = _listener(tmp_path, transport="cli", contexts=[ctx, ctx])
    commands: list[tuple[str, ...]] = []

    async def fake_run(
        preset,
        prompt,
        *,
        cwd,
        env=None,
        timeout=0,
        command=None,
        on_line=None,
        on_progress=None,
        on_session=None,
        on_thinking=None,
        on_block=None,
        cancel_check=None,
        token_limit=None,
        on_usage=None,
    ):
        commands.append(tuple(command or ()))
        return RunResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_s=0.1,
            session_id="sid-1",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    item = {
        "session_id": "wake:97",
        "run_id": 53,
        "agent_id": 7,
        "event_payload": {"batch_id": "turn-s3"},
    }
    await listener._run_session(item)
    await listener._run_session(item)

    assert commands[0][-2] == "--append-system-prompt"
    assert commands[1][-2] == "--append-system-prompt"
    # 逐字节相同：带了时间戳/轮次/随机值就会在这里红
    assert commands[0][-1] == commands[1][-1]
    assert commands[0][-1] == split_prompt(ctx).static
    # 指纹一致 → 第二次照样 --resume，没有被误判成「system 段变了」
    assert "--resume" in commands[1]
    assert client.static_hashes[cli_static_key("claude")] == _static_hash(ctx)


def test_reuse_verdict_treats_legacy_record_without_hash_as_changed() -> None:
    """老记录没有 `sh`：按不一致处理（换一次会话），不能当成一致。"""
    ctx = _ctx()
    record = decode_record(
        encode_record(
            SessionRecord(
                session_id="sess-old",
                workdir="w",
                ended_at=1.0,
                stop_reason="end_turn",
            )
        )
    )
    assert record is not None and record.static_hash == ""
    verdict = reuse_verdict(
        record, workdir="w", now=2.0, minutes=0, static_hash=_static_hash(ctx)
    )
    assert verdict.startswith("system 段变更")
    # 不传 static_hash 的调用方（老测试/其它路径）行为不变
    assert reuse_verdict(record, workdir="w", now=2.0, minutes=0) == ""


# -- item 227 追加：没有真注入过的轮次不许写指纹 ---------------------------------


def _run_item(batch: str) -> dict:
    return {
        "session_id": f"wake:{batch}",
        "run_id": 60,
        "agent_id": 7,
        "event_payload": {"batch_id": batch},
    }


async def test_inline_round_does_not_record_static_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inline 轮（本轮没往 session/new 带 systemPrompt）落库不写指纹。

    会话记录里的 `sh` 是「这个会话里已经有 system 提示词」的凭据；inline 轮根本
    没注入过，记了就会让下一轮把「没注入」当成「注入过、可复用」，而复用路径刻意
    不带 systemPrompt——两轮都拿不到角色契约（agent 4 / codex 的事故）。
    """
    ctx = _ctx(event_payload={"batch_id": "turn-s4"})
    listener, client = _listener(
        tmp_path, transport="acp", contexts=[ctx], cli="codex"
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(
        monkeypatch, calls, channels, scripted_channels=[SYSTEM_CHANNEL_INLINE]
    )

    await listener._run_session(_run_item("turn-s4"))

    record = decode_record(client.session_id)
    assert record is not None and record.session_id == "sess-acp"
    assert record.static_hash == ""


async def test_inline_round_then_capable_round_opens_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inline 轮没记指纹 → 下一轮能力恢复时必须判「system 段变更」并新开会话。

    复现线上时序：19:53 inline 轮（旧探测误判 codex 不支持 systemPrompt）落了指纹，
    20:06 拿相同指纹 session/load 复用，复用不带 systemPrompt → 整轮丢契约。
    修好后记录里没有指纹，复用闸判变更，重新 session/new 注入一次。
    """
    ctx = _ctx(event_payload={"batch_id": "turn-s5"})
    listener, client = _listener(
        tmp_path, transport="acp", contexts=[ctx, ctx], cli="codex"
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(
        monkeypatch, calls, channels, scripted_channels=[SYSTEM_CHANNEL_INLINE]
    )

    item = _run_item("turn-s5")
    await listener._run_session(item)
    first = decode_record(client.session_id)
    assert first is not None and first.static_hash == ""

    await listener._run_session(item)

    # 上一轮没注入过 → 不能复用；这一轮按新会话走，真正注入 system 段
    assert calls[1]["resume_session_id"] == ""
    assert channels == [SYSTEM_CHANNEL_INLINE, SYSTEM_CHANNEL_ACP_NEW]
    progress = [
        payload["message"]
        for _, event in client.batches
        if event["kind"] == "progress"
        for payload in [event["payload"]]
    ]
    assert any("system 段变更" in message and "已换新会话" in message for message in progress)
    fresh = decode_record(client.session_id)
    assert fresh is not None and fresh.static_hash == _static_hash(ctx)


async def test_acp_new_and_reused_rounds_keep_static_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acp_session_new` / `reused` 两轮指纹照旧落库（reused 沿用会话里的那次注入）。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s6"})
    listener, client = _listener(tmp_path, transport="acp", contexts=[ctx, ctx])
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-s6")
    await listener._run_session(item)
    assert channels == [SYSTEM_CHANNEL_ACP_NEW]
    created = decode_record(client.session_id)
    assert created is not None and created.static_hash == _static_hash(ctx)

    await listener._run_session(item)
    assert channels == [SYSTEM_CHANNEL_ACP_NEW, SYSTEM_CHANNEL_REUSED]
    reused = decode_record(client.session_id)
    assert reused is not None and reused.static_hash == _static_hash(ctx)


def _fake_cli_run(commands: list[tuple[str, ...]]):
    async def fake_run(
        preset,
        prompt,
        *,
        cwd,
        env=None,
        timeout=0,
        command=None,
        on_line=None,
        on_progress=None,
        on_session=None,
        on_thinking=None,
        on_block=None,
        cancel_check=None,
        token_limit=None,
        on_usage=None,
    ):
        commands.append(tuple(command or ()))
        return RunResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_s=0.1,
            session_id=f"sid-{len(commands)}",
        )

    return fake_run


async def test_cli_inline_round_does_not_record_static_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex CLI 没有 system 提示词入口：inline 轮不落指纹，下一轮也就不续用。

    续用只发增量 prompt（`build_resume_sections` 不含静态段），inline 客户端复用
    等于整轮缺角色契约；所以「记录无指纹 → 判变更 → 新会话全量 prompt」是自洽的，
    代价是这类客户端放弃跨轮 resume（要续用就得先有 system 通道）。
    """
    ctx = _ctx(event_payload={"batch_id": "turn-s7"})
    listener, client = _listener(
        tmp_path, transport="cli", contexts=[ctx, ctx], cli="codex"
    )
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(daemon_mod, "run_cli_streaming", _fake_cli_run(commands))

    item = _run_item("turn-s7")
    await listener._run_session(item)
    assert client.static_hashes[cli_static_key("codex")] == ""

    await listener._run_session(item)
    # 上一轮有会话号，但没指纹 → 不续用；否则这轮用户消息里没有静态段
    assert "resume" not in commands[1]


async def test_cli_inline_by_mode_does_not_record_static_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ARENA_PROMPT_SYSTEM=off` 时 claude 也退回 inline：同样不落指纹。"""
    monkeypatch.setenv("ARENA_PROMPT_SYSTEM", "off")
    ctx = _ctx(event_payload={"batch_id": "turn-s8"})
    listener, client = _listener(tmp_path, transport="cli", contexts=[ctx])
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(daemon_mod, "run_cli_streaming", _fake_cli_run(commands))

    await listener._run_session(_run_item("turn-s8"))

    assert commands[0][-2] != "--append-system-prompt"
    assert client.static_hashes[cli_static_key("claude")] == ""



# -- item 243 S1a：静态段只由「角色」决定，不随唤醒来源变 ----------------------


def test_static_section_ignores_wake_access() -> None:
    """owner 直接对话（full）与平台唤醒（held）拼出的静态段必须逐字节相同。

    改前 `_tools` 里混了一句随 `access` 变的 `order_place` 说明：同一 agent 的
    `static_hash` 每换一次唤醒来源就翻转，续用闸判「system 段变更」→ 放弃复用、
    `session/new` 重发全量（实测 15 次全量里 10 次是它）。授权差异属于「现在什么
    情况」，必须落在动态段。
    """
    human = _ctx(origin="human:12", access="full")
    platform = _ctx(origin="rule:limit_up", access="held")

    assert split_prompt(human).static == split_prompt(platform).static
    assert _static_hash(human) == _static_hash(platform)
    # 反过来：授权差异不能丢——agent 得知道这一轮能干什么
    assert split_prompt(human).dynamic != split_prompt(platform).dynamic
    held_dynamic = split_prompt(platform).dynamic
    full_dynamic = split_prompt(human).dynamic
    assert "risk.autoexec_disabled" in held_dynamic
    assert "risk.autoexec_disabled" not in full_dynamic


# -- item 243 S1b：`run_prompt.context_session_id` 的来源 -----------------------


async def test_report_carries_context_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新开会话与复用会话都上报实际用的 ACP 会话 id（两轮同一个 id）。"""
    ctx = _ctx(event_payload={"batch_id": "turn-c1"})
    listener, client = _listener(tmp_path, transport="acp", contexts=[ctx, ctx])
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels, session_id="sess-ctx")

    item = _run_item("turn-c1")
    await listener._run_session(item)  # 新开会话
    await listener._run_session(item)  # 复用上一轮

    # 第一轮 full；第二轮 full（used=false 备选）+ resume 各一条
    assert [r["variant"] for r in client.reported] == ["full", "full", "resume"]
    assert {r["context_session_id"] for r in client.reported} == {"sess-ctx"}
    # 两轮都没走 load 失败路径
    assert [r["session"]["load_failed"] for r in client.reported] == [False] * 3


async def test_report_context_session_id_is_null_without_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inline 轮（没用 system 通道、也没有会话号）落 NULL，不编造空串。"""
    ctx = _ctx(event_payload={"batch_id": "turn-c2"})
    listener, client = _listener(tmp_path, transport="acp", contexts=[ctx], cli="codex")
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(
        monkeypatch, calls, channels, scripted_channels=[SYSTEM_CHANNEL_INLINE]
    )

    await listener._run_session(_run_item("turn-c2"))

    assert [r["context_session_id"] for r in client.reported] == [None]
