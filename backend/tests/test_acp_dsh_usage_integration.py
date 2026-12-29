"""DSH 本地会话日志真实 token 用量接入测试（item 570）。

用 `tests/fake_dsh_acp_peer.py` 模拟官方 DSH ACP + canonical 本地会话日志
（`<DSH_HOME>/sessions/<projectKey>/<encodedSessionId>/session.v4.jsonl.zstd`），
覆盖 legacy（每轮一进程）与 native（常驻连接）两条传输：

- 正常：本地日志逐轮真实分项 → `measured=True` / `source=dsh_session`，
  同时保留 `usage_update` 上报的上下文 `context_used/size`；
- 缺字段 / 损坏 / 无日志 / 失败轮 / 未写完：保持未计量，绝不写 0 或假值；
- 重试：多次 attempt 聚合；
- 复用/resume：只认 baseline 之后的新轮次，不把旧轮当本轮；
- 并发：同一 `DSH_HOME` 下多个会话互不串轮。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from app.agent.listener.acp import transport
from app.agent.listener.acp.native_runtime import (
    close_native_acp_runtimes,
    run_native_acp_streaming,
)
from app.agent.listener.acp.transport import run_acp_streaming
from app.agent.listener.runner import RunResult
from app.agent.listener.usage import TokenUsage

SCRIPT = Path(__file__).with_name("fake_dsh_acp_peer.py")


def _behavior(store: Path, **behavior: Any) -> None:
    store.mkdir(parents=True, exist_ok=True)
    (store / "behavior.json").write_text(json.dumps(behavior), encoding="utf-8")


def _env(dsh_home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["DSH_HOME"] = str(dsh_home)
    return env


async def _legacy(
    store: Path,
    cwd: Path,
    env: dict[str, str],
    *,
    prompt: str = "你好",
    resume_session_id: str = "",
    timeout: float = 10,
) -> tuple[RunResult, list[TokenUsage], list[dict[str, Any]]]:
    snapshots: list[TokenUsage] = []
    events: list[dict[str, Any]] = []

    async def on_usage(usage: TokenUsage) -> None:
        snapshots.append(usage)

    async def on_usage_event(payload: dict[str, Any]) -> None:
        events.append(payload)

    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(SCRIPT), str(store)),
        prompt=prompt,
        prompt_dynamic=prompt,
        resume_session_id=resume_session_id,
        resume_prompt=prompt,
        resume_prompt_dynamic=prompt,
        cwd=cwd,
        session_id="wake:1",
        env=env,
        timeout=timeout,
        on_usage=on_usage,
        on_usage_event=on_usage_event,
    )
    return result, snapshots, events


async def _native(
    store: Path,
    cwd: Path,
    env: dict[str, str],
    *,
    prompt: str = "你好",
    resume_session_id: str = "",
    timeout: float = 10,
) -> tuple[RunResult, list[TokenUsage], list[dict[str, Any]]]:
    snapshots: list[TokenUsage] = []
    events: list[dict[str, Any]] = []

    async def on_usage(usage: TokenUsage) -> None:
        snapshots.append(usage)

    async def on_usage_event(payload: dict[str, Any]) -> None:
        events.append(payload)

    result = await run_native_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(SCRIPT), str(store)),
        prompt=prompt,
        prompt_dynamic=prompt,
        resume_session_id=resume_session_id,
        resume_prompt=prompt,
        resume_prompt_dynamic=prompt,
        cwd=cwd,
        session_id="wake:1",
        env=env,
        timeout=timeout,
        on_usage=on_usage,
        on_usage_event=on_usage_event,
    )
    return result, snapshots, events


def _setup(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    dsh_home = tmp_path / "dsh-home"
    return cwd, store, dsh_home, _env(dsh_home)


async def test_legacy_dsh_reads_local_usage_and_preserves_context(tmp_path: Path) -> None:
    cwd, store, dsh_home, env = _setup(tmp_path)
    _behavior(
        store,
        dsh_log={
            "context": {"used": 1500, "size": 1_000_000},
            "usage": {
                "inputTokens": 1200,
                "outputTokens": 80,
                "cacheReadTokens": 300,
                "cacheWriteTokens": 100,
                "totalTokens": 1680,
            },
        },
    )

    result, snapshots, events = await _legacy(store, cwd, env)

    assert result.error_code == "" and result.ok
    usage = result.token_usage
    assert isinstance(usage, TokenUsage)
    assert usage.measured is True
    assert usage.source == "dsh_session"
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (1200, 80, 300, 100)
    assert usage.total == 1680
    assert usage.context_used == 1500
    assert usage.context_size == 1_000_000
    assert usage.context_source == "acp_usage_update"
    assert isinstance(usage.context_at, float)
    wire = usage.wire()
    assert wire["token_input"] == 1200
    assert wire["token_output"] == 80
    assert wire["token_cache_read"] == 300
    assert wire["token_cache_write"] == 100
    assert wire["usage_source"] == "dsh_session"
    assert wire["context_used"] == 1500
    assert wire["context_size"] == 1_000_000
    assert wire["context_source"] == "acp_usage_update"
    assert snapshots[-1] == usage
    local_events = [event for event in events if event.get("source") == "dsh_session"]
    assert local_events
    assert local_events[-1]["measured"] is True
    assert local_events[-1]["input_tokens"] == 1200
    assert local_events[-1]["output_tokens"] == 80
    assert local_events[-1]["cache_read_tokens"] == 300
    assert local_events[-1]["cache_write_tokens"] == 100
    assert local_events[-1]["model"] == "deepseek-v4-flash"
    # 本地事件带上已观测的上下文窗口，保持与 ACP payload 同形。
    assert local_events[-1]["context_used"] == 1500
    assert local_events[-1]["context_size"] == 1_000_000
    assert local_events[-1]["context_source"] == "acp_usage_update"
    log_path = next(dsh_home.rglob("session.v4.jsonl.zstd"))
    assert log_path.exists()


async def test_native_dsh_reads_local_usage_and_keeps_turns_apart(tmp_path: Path) -> None:
    cwd, store, dsh_home, env = _setup(tmp_path)
    first_usage = {
        "inputTokens": 100,
        "outputTokens": 10,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "totalTokens": 110,
    }
    _behavior(
        store,
        dsh_log={
            "context": {"used": 900, "size": 500_000},
            "usage": first_usage,
        },
    )
    try:
        first, first_snapshots, _ = await _native(store, cwd, env)
        assert first.error_code == "" and first.ok
        usage = first.token_usage
        assert usage.measured is True and usage.source == "dsh_session"
        assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (100, 10, 0, 0)
        assert usage.total == 110
        assert usage.context_used == 900 and usage.context_size == 500_000
        assert usage.context_source == "acp_usage_update"
        assert first_snapshots[-1] == usage
        sid = first.session_id
        assert sid

        # 同一常驻进程复用会话：只认 baseline 之后的新轮次，不能把第一轮再算一遍。
        second_usage = {
            "inputTokens": 200,
            "outputTokens": 20,
            "cacheReadTokens": 500,
            "cacheWriteTokens": 30,
            "totalTokens": 750,
        }
        _behavior(
            store,
            dsh_log={
                "context": {"used": 1400, "size": 500_000},
                "usage": second_usage,
            },
        )
        second, second_snapshots, _ = await _native(
            store, cwd, env, resume_session_id=sid, prompt="第二轮"
        )
        assert second.error_code == "" and second.ok
        assert second.session_reused is True
        usage2 = second.token_usage
        assert usage2.measured is True and usage2.source == "dsh_session"
        assert (usage2.input, usage2.output, usage2.cache_read, usage2.cache_write) == (
            200,
            20,
            500,
            30,
        )
        assert usage2.total == 750
        assert usage2.context_used == 1400 and usage2.context_size == 500_000
        assert second_snapshots[-1] == usage2
        # 本地日志按轮次追加了第二个独立 zstd frame。
        log_path = next(dsh_home.rglob("session.v4.jsonl.zstd"))
        data = log_path.read_bytes()
        assert len(data) > 0
    finally:
        await close_native_acp_runtimes()


async def test_legacy_dsh_resume_reads_only_new_turn(tmp_path: Path) -> None:
    cwd, store, _dsh_home, env = _setup(tmp_path)
    _behavior(
        store,
        dsh_log={
            "usage": {
                "inputTokens": 11,
                "outputTokens": 1,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 12,
            }
        },
    )
    first, _, _ = await _legacy(store, cwd, env)
    assert first.ok and first.token_usage.measured is True
    assert first.token_usage.total == 12
    sid = first.session_id
    assert sid

    _behavior(
        store,
        dsh_log={
            "usage": {
                "inputTokens": 22,
                "outputTokens": 2,
                "cacheReadTokens": 3,
                "cacheWriteTokens": 4,
                "totalTokens": 31,
            }
        },
    )
    second, _, _ = await _legacy(store, cwd, env, resume_session_id=sid, prompt="第二轮")
    assert second.ok and second.session_reused is True
    assert second.token_usage.measured is True
    assert second.token_usage.total == 31
    assert (
        second.token_usage.input,
        second.token_usage.output,
        second.token_usage.cache_read,
        second.token_usage.cache_write,
    ) == (22, 2, 3, 4)


async def test_dsh_retry_aggregates_attempts(tmp_path: Path) -> None:
    cwd, store, _dsh_home, env = _setup(tmp_path)
    _behavior(store, dsh_log={"mode": "retry"})

    result, _, _ = await _legacy(store, cwd, env)

    assert result.ok
    usage = result.token_usage
    assert usage.measured is True and usage.source == "dsh_session"
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (
        1700,
        100,
        400,
        100,
    )
    assert usage.total == 2300


async def test_dsh_delayed_flush_is_polled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd, store, _dsh_home, env = _setup(tmp_path)
    _behavior(store, dsh_log={"mode": "delay", "delay_seconds": 0.3})
    try:
        started = time.monotonic()
        result, _, _ = await _native(store, cwd, env)
        elapsed = time.monotonic() - started
    finally:
        await close_native_acp_runtimes()

    assert result.ok
    assert elapsed >= 0.25
    assert result.token_usage.measured is True
    assert result.token_usage.total == 1680


@pytest.mark.parametrize(
    ("log_cfg", "wait"),
    [
        # 缺 cacheWrite 且 total 差额无法归因：不能猜成 0。
        (
            {
                "context": {"used": 700, "size": 200_000},
                "usage": {
                    "inputTokens": 100,
                    "outputTokens": 10,
                    "cacheReadTokens": 20,
                    "totalTokens": 200,
                },
            },
            None,
        ),
        # 日志损坏：终态不可用，不应干等轮询超时。
        ({"mode": "corrupt", "context": {"used": 700, "size": 200_000}}, None),
        # 没有本地日志（无对应会话记录）。
        ({"mode": "no_log"}, None),
        # 失败轮：只有空 attempt，没有 usage。
        ({"mode": "no_usage", "context": {"used": 700, "size": 200_000}}, None),
        # 轮次一直没写完（无 turn/end）：等待超时后保持未计量。
        ({"mode": "no_turn_end", "context": {"used": 700, "size": 200_000}}, 0.25),
    ],
)
async def test_dsh_unusable_log_stays_unmeasured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_cfg: dict[str, Any],
    wait: float | None,
) -> None:
    cwd, store, _dsh_home, env = _setup(tmp_path)
    if wait is not None:
        monkeypatch.setattr(transport, "DSH_USAGE_WAIT_SECONDS", wait)
    _behavior(store, dsh_log=log_cfg)

    started = time.monotonic()
    result, snapshots, events = await _legacy(store, cwd, env)
    elapsed = time.monotonic() - started

    assert result.error_code == ""
    usage = result.token_usage
    assert usage.measured is False
    assert usage.total == 0
    assert not any(event.get("measured") for event in events)
    assert not any(snapshot.measured for snapshot in snapshots)
    # 上下文窗口用量仍按 ACP usage_update 透传（有上报时）。
    context = log_cfg.get("context")
    if context and str(log_cfg.get("mode") or "") != "no_log":
        assert usage.context_used == context["used"]
        assert usage.context_size == context["size"]
        assert usage.context_source == "acp_usage_update"
    if wait is not None:
        assert elapsed >= 0.2


async def test_dsh_native_missing_field_stays_unmeasured(tmp_path: Path) -> None:
    cwd, store, _dsh_home, env = _setup(tmp_path)
    _behavior(
        store,
        dsh_log={
            "context": {"used": 640, "size": 100_000},
            "usage": {"inputTokens": 100, "outputTokens": 10, "totalTokens": 130},
        },
    )
    try:
        result, _, events = await _native(store, cwd, env)
    finally:
        await close_native_acp_runtimes()

    assert result.ok
    usage = result.token_usage
    assert usage.measured is False
    assert not any(event.get("measured") for event in events)
    assert usage.context_used == 640 and usage.context_size == 100_000
    assert usage.context_source == "acp_usage_update"


async def test_concurrent_sessions_share_dsh_home_without_crosstalk(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    dsh_home = tmp_path / "dsh-home"
    env = _env(dsh_home)
    store_a = tmp_path / "store-a"
    store_b = tmp_path / "store-b"
    _behavior(
        store_a,
        dsh_log={
            "usage": {
                "inputTokens": 111,
                "outputTokens": 10,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 121,
            }
        },
    )
    _behavior(
        store_b,
        dsh_log={
            "mode": "delay",
            "delay_seconds": 0.2,
            "usage": {
                "inputTokens": 222,
                "outputTokens": 20,
                "cacheReadTokens": 30,
                "cacheWriteTokens": 0,
                "totalTokens": 272,
            },
        },
    )

    result_a, result_b = await asyncio.gather(
        _legacy(store_a, cwd, env, prompt="A"),
        _legacy(store_b, cwd, env, prompt="B"),
    )

    first, second = result_a[0], result_b[0]
    assert first.ok and second.ok
    assert first.token_usage.measured is True and first.token_usage.total == 121
    assert second.token_usage.measured is True and second.token_usage.total == 272
    assert first.session_id != second.session_id
    log_files = list(dsh_home.rglob("session.v4.jsonl.zstd"))
    assert len(log_files) == 2
