"""listener 离线兜底 outbox：断连落盘 + 重连按序幂等补发（`docs/agent-listener.md` §17）。

不连真服务端：断连用「没人监听的 127.0.0.1:9」，重连用 `httpx.MockTransport` 假服务端
（按服务端真实语义——`source_event_id` 唯一、重复静默跳过、返回 `fact.count` 实际写入数）。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from app.agent.listener.client import ArenaClient
from app.agent.listener.outbox import Outbox, OutboxFlusher
from app.agent.listener.turn import TurnWriter

#: 没人监听的端口：连上去立刻 connection refused（等价于服务端挂了）
DEAD_URL = "http://127.0.0.1:9"


def _rows(path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("SELECT * FROM outbox ORDER BY id"))
    finally:
        conn.close()


def _dead_client() -> ArenaClient:
    # 超时调短：本机把 127.0.0.1:9 当丢包（ConnectTimeout）而不是拒绝，默认 30s 太慢
    return ArenaClient(DEAD_URL, "k", timeout=0.3)


class _FakeServer:
    """假服务端：记录收到的 turn 事件，按 `source_event_id` 去重（与真实路由一致）。"""

    def __init__(self) -> None:
        self.received: list[tuple[str, dict[str, Any]]] = []
        self.requests = 0
        self._seen: set[str] = set()

    def client(self) -> ArenaClient:
        client = ArenaClient("http://fake.local", "k", timeout=2.0)
        # 直接塞一个 MockTransport 的 httpx client：走完整的 _post/_unwrap 链路，不开端口
        client._http = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), timeout=2.0
        )
        return client

    def seed(self, source_event_ids: list[str]) -> None:
        """假装服务端早就有这些事件（模拟「请求超时但其实写成功了」）。"""
        self._seen.update(source_event_ids)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        body = json.loads(request.content)
        batch_id = request.url.path.split("/")[-2]
        stored = 0
        for event in body["events"]:
            self.received.append((batch_id, event))
            if event["source_event_id"] in self._seen:
                continue
            self._seen.add(event["source_event_id"])
            stored += 1
        return httpx.Response(
            200, json={"code": 0, "data": {"fact": {"count": stored}}}
        )


async def _offline_turn(outbox: Outbox, batch_id: str = "b1") -> ArenaClient:
    """跑一轮「服务端挂着」的 turn：reset → 思考块 → 正文 → done。"""
    client = _dead_client()
    writer = TurnWriter(client, batch_id=batch_id, run_id="run-1", outbox=outbox)
    await writer.start()
    await writer.thinking("先看涨停池")
    await writer.flush_thinking()
    await writer.delta("买 600519")
    await writer.flush()
    await writer.done("买完了")
    return client


# -- 落盘 ---------------------------------------------------------------


async def test_offline_turn_events_land_in_outbox_in_order(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()

    rows = _rows(path)
    assert [row["kind"] for row in rows] == ["reset", "block", "delta", "done"]
    # 终态一定落盘（这是「回复不丢」的底线）
    assert json.loads(rows[-1]["payload_json"])["text"] == "买完了"
    assert len({row["source_event_id"] for row in rows}) == 4
    assert all(row["attempts"] == 0 for row in rows)
    assert all(row["sent_at"] is None for row in rows)
    outbox.close()


async def test_online_turn_does_not_touch_outbox(tmp_path: Path) -> None:
    """正常在线不写 outbox（少一次磁盘写，也别在没断连时留空库）。"""
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    server = _FakeServer()
    writer = TurnWriter(server.client(), batch_id="b1", run_id="run-1", outbox=outbox)
    await writer.start()
    await writer.delta("买 600519")
    await writer.flush()
    await writer.done("买完了")

    assert [event["kind"] for _, event in server.received] == ["reset", "delta", "done"]
    assert not path.exists()
    outbox.close()


async def test_same_source_event_id_enqueued_once(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    for _ in range(3):
        assert outbox.enqueue(
            "b1", kind="delta", payload={"text": "买"}, source_event_id="run-1:delta1"
        )
    assert outbox.count() == 1
    outbox.close()


# -- 补发 ---------------------------------------------------------------


async def test_replay_sends_in_order_and_clears_table(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()
    assert outbox.count() == 4

    server = _FakeServer()
    flusher = OutboxFlusher(outbox, server.client())
    assert await flusher.flush_once() == 4

    kinds = [event["kind"] for _, event in server.received]
    # 按 id 升序补发：正文增量保序，done 一定在最后
    assert kinds[:4] == ["reset", "block", "delta", "done"]
    # 补发完补一条 progress，让 owner 看得出「刚才断过」
    assert kinds[4] == "progress"
    assert "补发 4 条" in server.received[4][1]["payload"]["message"]
    assert outbox.count() == 0
    assert _rows(path) == []
    outbox.close()


async def test_replay_is_idempotent_when_server_already_has_events(
    tmp_path: Path,
) -> None:
    """服务端「已存在 = 成功」：即使一条都没写进去（count=0）也要删行，不能卡在队列里。"""
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()
    server = _FakeServer()
    server.seed([row["source_event_id"] for row in _rows(path)])

    flusher = OutboxFlusher(outbox, server.client())
    assert await flusher.flush_once() == 4
    assert outbox.count() == 0
    outbox.close()


async def test_second_flush_sends_nothing(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()
    server = _FakeServer()
    flusher = OutboxFlusher(outbox, server.client())
    await flusher.flush_once()
    requests_after_first = server.requests

    assert await flusher.flush_once() == 0
    assert server.requests == requests_after_first
    outbox.close()


async def test_outbox_survives_process_restart(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()
    outbox.close()  # 模拟进程退出

    reopened = Outbox(path)  # 模拟重启后重新构造
    assert reopened.count() == 4
    server = _FakeServer()
    flusher = OutboxFlusher(reopened, server.client())
    assert await flusher.flush_once() == 4
    assert reopened.count() == 0
    reopened.close()


async def test_failed_flush_records_attempt_and_backs_off(tmp_path: Path) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()

    flusher = OutboxFlusher(outbox, _dead_client())
    assert await flusher.flush_once() == 0
    rows = _rows(path)
    assert [row["attempts"] for row in rows] == [1, 1, 1, 1]
    assert rows[0]["last_error"]
    # 退避期内不再重试（1s 后才允许），避免把刚起来的服务端打爆
    assert await flusher.flush_once() == 0
    assert [row["attempts"] for row in _rows(path)] == [1, 1, 1, 1]
    outbox.close()


async def test_backoff_survives_absurd_attempt_count(tmp_path: Path) -> None:
    """退避指数必须夹住：老批次 attempts 能累到几万。

    退避只存在内存里，每次进程重启同一批立刻重试并 +1；服务端持续 500 时 attempts
    会无限涨（2026-12-05 实测 68958）。`2 ** attempts` 转 float 抛 OverflowError，
    抛在 except 分支里会让整轮补发每轮都死掉——退避设不上、别的批次也发不出去。
    """
    path = tmp_path / "outbox.db"
    outbox = Outbox(path)
    client = await _offline_turn(outbox)
    await client.aclose()
    conn = sqlite3.connect(str(path))
    conn.execute("UPDATE outbox SET attempts = 68958")
    conn.commit()
    conn.close()

    flusher = OutboxFlusher(outbox, _dead_client())
    assert await flusher.flush_once() == 0  # 不抛 OverflowError
    assert [row["attempts"] for row in _rows(path)] == [68959] * 4
    # 退避照样生效：刚失败的一批不会在同一秒被重试
    assert await flusher.flush_once() == 0
    assert [row["attempts"] for row in _rows(path)] == [68959] * 4
    outbox.close()


# -- 上限与丢弃 ---------------------------------------------------------


async def test_overflow_drops_oldest_and_says_so(
    tmp_path: Path, caplog: Any
) -> None:
    path = tmp_path / "outbox.db"
    outbox = Outbox(path, max_rows=3)
    with caplog.at_level(logging.WARNING):
        for seq in range(5):
            outbox.enqueue(
                "b1", kind="delta", payload={"text": str(seq)}, source_event_id=f"s{seq}"
            )
    assert [row["source_event_id"] for row in _rows(path)] == ["s2", "s3", "s4"]
    # 每插一条就修一次：两次各丢 1 条，账累计成 2
    assert any("已丢弃最旧的 1 条" in record.getMessage() for record in caplog.records)

    server = _FakeServer()
    flusher = OutboxFlusher(outbox, server.client())
    await flusher.flush_once()
    notice = server.received[-1][1]["payload"]["message"]
    assert "已丢弃 2 条" in notice
    outbox.close()
