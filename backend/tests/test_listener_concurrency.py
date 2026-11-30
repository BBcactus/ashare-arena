"""listener 并发底座（`docs/design/agent-concurrency.md` 阶段 1）。

阶段 1 只换地基、不改并发行为，三条验收：

1. 记忆读-改-写整段加锁，两轮并发不丢更新（对照用例复现无锁时丢的那一半）；
2. 上限默认 1：同一时刻只有一个 run，逐条 claim，与改造前严格串行等价；
3. 上限 > 1 时状态容器按 run_id 并存，互不覆盖。

真正的并发（TaskGroup）在阶段 2，这里不碰 claim 批大小、ACP session 键和回复路由。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.agent.domain.memory_files import byte_size, sha256_of
from app.agent.listener.daemon import Listener, ListenerConfig
from app.agent.listener.memory_files import load_meta
from tests.identity_fixtures import agent_uuid

AGENT_ID = agent_uuid(7)


# --------------------------------------------------------------- 假依赖


class _RaceClient:
    """`upload_memory_file` 卡在 Event 上，精确复现「meta 已读、还没写回」的窗口。"""

    def __init__(self, listing: list[dict[str, Any]]) -> None:
        self.listing = listing
        self.upload_started = asyncio.Event()
        self.release = asyncio.Event()
        self.uploaded: list[str] = []

    async def memory_files(self, agent_id: str) -> list[dict[str, Any]]:
        return self.listing

    async def upload_memory_file(
        self, agent_id: str, *, path: str, content: str, base_version: int
    ) -> dict[str, Any]:
        self.upload_started.set()
        await self.release.wait()
        self.uploaded.append(path)
        return {
            "path": path,
            "version": base_version + 1,
            "sha256": sha256_of(content),
            "size": byte_size(content),
        }


class _NoLock:
    """空壳锁：只给「无锁会怎样」的对照用例用。"""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _server_item(path: str, content: str, version: int = 1) -> dict[str, Any]:
    return {
        "path": path,
        "content": content,
        "sha256": sha256_of(content),
        "version": version,
        "size": byte_size(content),
    }


def _listener(tmp_path: Path, **kwargs: Any) -> Listener:
    return Listener(
        ListenerConfig(agent_id=AGENT_ID, workdir=tmp_path, **kwargs)
    )


async def _race_two_turns(listener: Listener, agent_dir: Path, client: _RaceClient) -> None:
    """一轮轮末上传与下一轮唤醒下发同时发生。

    上传先读到空 meta、卡在网络等待上；此时唤醒下发按同一份空 meta 写回服务端文件。
    谁后写 meta，谁就覆盖对方的版本记录。
    """
    listener.client = client  # type: ignore[assignment]
    (agent_dir / "memory").mkdir(parents=True)
    (agent_dir / "memory" / "a.md").write_text("A1", encoding="utf-8")

    flush = asyncio.create_task(listener._flush_memory(AGENT_ID, agent_dir))
    await asyncio.wait_for(client.upload_started.wait(), timeout=1)
    sync = asyncio.create_task(listener._memory_index(AGENT_ID, agent_dir))
    # 有锁时 sync 停在锁上；无锁时它会在 flush 写回之前把 SOUL.md 记进 meta。
    for _ in range(10):
        await asyncio.sleep(0)
    client.release.set()
    await asyncio.gather(flush, sync)


# ------------------------------------------------------------ 1. 记忆锁


async def test_memory_lock_keeps_updates_from_both_turns(tmp_path, monkeypatch) -> None:
    """锁覆盖「读 meta → 网络 IO → 写 meta」整段：两轮的版本记录都保留。"""
    monkeypatch.delenv("ARENA_MEMORY_SYNC", raising=False)
    listener = _listener(tmp_path)
    agent_dir = tmp_path / "agent-dir"
    client = _RaceClient([_server_item("SOUL.md", "server soul")])

    await _race_two_turns(listener, agent_dir, client)

    files = load_meta(agent_dir)["files"]
    assert set(files) == {"memory/a.md", "SOUL.md"}
    assert files["memory/a.md"]["version"] == 1
    assert files["SOUL.md"]["version"] == 1
    assert client.uploaded == ["memory/a.md"]


async def test_memory_race_reproduces_without_lock(tmp_path, monkeypatch) -> None:
    """对照：把锁换成空壳，同一时序下先写回的 SOUL.md 会被后写的旧 meta 吞掉。

    这条用例是「旧代码确实会丢更新」的证据，也防止以后有人把锁挪出临界区后
    正例仍绿、实际已经失效。
    """
    monkeypatch.delenv("ARENA_MEMORY_SYNC", raising=False)
    listener = _listener(tmp_path)
    listener._memory_lock = _NoLock()  # type: ignore[assignment]
    agent_dir = tmp_path / "agent-dir"
    client = _RaceClient([_server_item("SOUL.md", "server soul")])

    await _race_two_turns(listener, agent_dir, client)

    files = load_meta(agent_dir)["files"]
    assert "memory/a.md" in files
    assert "SOUL.md" not in files  # 无锁时被 upload 手里的旧 meta 覆盖


# ------------------------------------------------- 2. 上限 1 = 严格串行


async def test_default_limit_one_keeps_drain_serial(tmp_path) -> None:
    """默认上限 1：逐条 claim、逐条 await，容器里永远只有当前这一轮。"""

    class _Client:
        def __init__(self) -> None:
            self.limits: list[int] = []
            self.queue = [
                {"session_id": "wake:1", "run_id": 1},
                {"session_id": "wake:2", "run_id": 2},
                {"session_id": "wake:3", "run_id": 3},
            ]

        async def claim(self, *, agent_id=None, limit=5):
            self.limits.append(limit)
            return self.queue[:limit] if self.queue else []

    client = _Client()
    listener = _listener(tmp_path)
    listener.client = client  # type: ignore[assignment]
    assert listener.config.max_concurrent_runs == 1
    assert listener._max_concurrent_runs == 1

    peak = 0
    seen: list[int] = []

    async def fake_session(item):
        nonlocal peak
        peak = max(peak, len(listener._active_runs))
        assert list(listener._active_runs) == [item["run_id"]]
        assert listener._busy is True
        await asyncio.sleep(0.01)  # 真让出事件循环：若有并发，这里会露出第二轮
        seen.append(item["run_id"])
        client.queue.remove(item)

    listener._run_session = fake_session  # type: ignore[method-assign]

    assert await listener._drain() == 3
    assert peak == 1
    assert seen == [1, 2, 3]
    assert client.limits == [1, 1, 1, 1]  # 三条 + 最后探空
    assert listener._active_runs == {}
    assert listener._busy is False


async def test_limit_is_clamped_to_at_least_one(tmp_path) -> None:
    """0 / 负数会把唤醒永久堵死：Listener 统一收敛到 1。"""
    listener = _listener(tmp_path, max_concurrent_runs=0)
    assert listener._max_concurrent_runs == 1


# --------------------------------------------- 3. 上限 > 1 时状态按键并存


async def test_limit_above_one_holds_multiple_runs(tmp_path) -> None:
    listener = _listener(tmp_path, max_concurrent_runs=2)
    assert listener._max_concurrent_runs == 2

    listener._begin_run(11)
    listener._begin_run(22)
    listener._active_tokens[11] = 120
    listener._active_tokens[22] = 340

    assert set(listener._active_runs) == {11, 22}
    assert listener._heartbeat_args() == ([11, 22], {11: 120, 22: 340})
    assert listener._busy is True

    listener._end_run(11)
    assert set(listener._active_runs) == {22}
    assert listener._heartbeat_args() == ([22], {22: 340})
    assert listener._busy is True

    listener._end_run(22)
    assert listener._active_runs == {}
    assert listener._active_tokens == {}
    assert listener._busy is False


# ------------------------------------------------------- 配置项接线


def test_max_concurrent_runs_from_env_and_cli(monkeypatch) -> None:
    from app.agent.listener.__main__ import parse_args

    monkeypatch.setenv("ARENA_MAX_CONCURRENT_RUNS", "3")
    config = parse_args(["--workdir", "."])
    assert not isinstance(config, list)
    assert config.max_concurrent_runs == 3

    config = parse_args(["--workdir", ".", "--max-concurrent-runs", "2"])
    assert not isinstance(config, list)
    assert config.max_concurrent_runs == 2

    monkeypatch.delenv("ARENA_MAX_CONCURRENT_RUNS")
    config = parse_args(["--workdir", "."])
    assert not isinstance(config, list)
    assert config.max_concurrent_runs == 1


def test_max_concurrent_runs_rejects_non_integer(monkeypatch) -> None:
    from app.agent.listener.__main__ import parse_args

    monkeypatch.setenv("ARENA_MAX_CONCURRENT_RUNS", "many")
    with pytest.raises(SystemExit):
        parse_args(["--workdir", "."])
