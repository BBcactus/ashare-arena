"""事件循环停顿看门狗 + 心跳失败可见（item 569，Listener 2.2.16）。

覆盖：阈值内不报、停顿/重复/恢复状态机、后台线程在「进程仍在被调度」时持续打点并
可停、daemon 探针协程确实给看门狗打拍、心跳失败第 1 次 warning / 连续第 10 次补报 /
恢复 info 报告连续失败次数。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any

import pytest

from app.agent.listener import daemon as daemon_mod
from app.agent.listener.daemon import Listener, ListenerConfig
from app.agent.listener.loop_watchdog import LoopStallWatchdog


def _make_listener(tmp_path: Path) -> Listener:
    listener = Listener(
        ListenerConfig(
            base_url="http://test",
            api_key="",
            agent_id="00000000-0000-0000-0000-000000000569",
            cli="codex",
            workdir=tmp_path,
            transport="cli",
            model_catalog_preflight="off",
            auto_update=False,
            skill_sync=False,
            use_sse=False,
        )
    )
    listener.config.agent_dir.mkdir(parents=True, exist_ok=True)
    return listener


def test_watchdog_logs_stall_repeat_and_recovery(caplog: pytest.LogCaptureFixture) -> None:
    now = [100.0]
    log = logging.getLogger("test.listener.loop_watchdog")
    watchdog = LoopStallWatchdog(
        clock=lambda: now[0], log=log, threshold=10.0, repeat_interval=30.0
    )
    with caplog.at_level(logging.WARNING, logger="test.listener.loop_watchdog"):
        now[0] = 105.0
        watchdog.check()
        assert caplog.messages == []

        now[0] = 111.0
        watchdog.check()
        assert len(caplog.messages) == 1
        assert "事件循环停顿中" in caplog.messages[0]
        assert "11.0s" in caplog.messages[0]

        # 未到 repeat_interval 不重复刷屏
        now[0] = 130.0
        watchdog.check()
        assert len(caplog.messages) == 1

        now[0] = 141.0
        watchdog.check()
        assert len(caplog.messages) == 2
        assert "事件循环仍停顿" in caplog.messages[1]

        # 恢复：tick 后检查 → 报告总停顿 50.0s，且之后不再重复
        now[0] = 150.0
        watchdog.tick()
        watchdog.check()
        assert len(caplog.messages) == 3
        assert "事件循环恢复" in caplog.messages[2]
        assert "50.0s" in caplog.messages[2]

        now[0] = 155.0
        watchdog.tick()
        watchdog.check()
        assert len(caplog.messages) == 3


def test_watchdog_thread_repeats_while_process_alive_and_reports_recovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = logging.getLogger("test.listener.loop_watchdog.thread")
    watchdog = LoopStallWatchdog(log=log, threshold=0.03, repeat_interval=0.03, interval=0.005)
    with caplog.at_level(logging.WARNING, logger="test.listener.loop_watchdog.thread"):
        watchdog.start()
        try:
            assert watchdog.running
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if sum("仍停顿" in m for m in caplog.messages) >= 2:
                    break
                time.sleep(0.01)
            assert any("事件循环停顿中" in m for m in caplog.messages)
            # 线程在事件循环没 tick 的情况下还能连续打点 → 进程仍被调度、是循环被阻塞
            assert sum("仍停顿" in m for m in caplog.messages) >= 2

            watchdog.tick()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if any("事件循环恢复" in m for m in caplog.messages):
                    break
                time.sleep(0.01)
            assert any("事件循环恢复" in m for m in caplog.messages)
        finally:
            watchdog.stop()
        assert not watchdog.running


@pytest.mark.asyncio(loop_scope="session")
async def test_loop_lag_probe_ticks_watchdog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(daemon_mod, "PROBE_INTERVAL_SECONDS", 0.01)
    listener = _make_listener(tmp_path)

    class _CountingWatchdog:
        def __init__(self) -> None:
            self.ticks = 0

        def tick(self) -> None:
            self.ticks += 1

    watchdog = _CountingWatchdog()
    listener._loop_watchdog = watchdog  # type: ignore[assignment]
    task = asyncio.create_task(listener._loop_lag_probe())
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and watchdog.ticks < 3:
            await asyncio.sleep(0.01)
        assert watchdog.ticks >= 3
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class _FakeHeartbeatClient:
    def __init__(self, results: list[dict[str, Any] | None]) -> None:
        self.results = list(results)
        self.calls = 0
        self._on_call: Any = None

    async def heartbeat(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self.calls += 1
        result = self.results.pop(0) if self.results else {}
        if self._on_call is not None:
            self._on_call(self.calls)
        return result


@pytest.mark.asyncio(loop_scope="session")
async def test_heartbeat_loop_logs_failure_progress_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(daemon_mod, "HEARTBEAT_SECONDS", 0.01)
    listener = _make_listener(tmp_path)
    fake = _FakeHeartbeatClient([None] * 10 + [{}])
    listener.client = fake  # type: ignore[assignment]
    monkeypatch.setattr(listener, "_schedule_model_catalog_preflight", lambda **_: None)
    fake._on_call = lambda calls: listener.stop() if calls >= 11 else None

    with caplog.at_level(logging.INFO, logger="app.agent.listener.daemon"):
        await asyncio.wait_for(listener._heartbeat_loop(), 5.0)

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "app.agent.listener.daemon"
    ]
    first = [m for m in messages if "心跳失败（第 1 次）" in m]
    assert len(first) == 1
    assert "90s" in first[0]
    # 连续失败 10 次补一条 warning，中间第 2–9 次只在 DEBUG（INFO 下不可见）
    assert sum("心跳连续失败 10 次" in m for m in messages) == 1
    assert not any("连续第 2 次" in m for m in messages)
    recovery = [m for m in messages if "心跳恢复（此前连续失败 10 次）" in m]
    assert len(recovery) == 1
    assert fake.calls == 11
