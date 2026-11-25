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
    SYSTEM_CHANNEL_REUSED,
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
) -> None:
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
        channel = (
            SYSTEM_CHANNEL_REUSED
            if kwargs["resume_session_id"]
            else SYSTEM_CHANNEL_ACP_NEW
        )
        channels.append(channel)
        callback = kwargs.get("on_system_prompt")
        if callback is not None:
            await callback(channel)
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


def _listener(tmp_path: Path, *, transport: str, contexts: list[Any]):
    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=7, cli="claude", workdir=tmp_path, transport=transport
        )
    )
    client = FakeTurnClient()
    listener.client = client
    pending = list(contexts)

    async def fake_context(item: dict) -> tuple:
        return (pending.pop(0), {}, [], [])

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
