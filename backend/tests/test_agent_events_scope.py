"""`GET /events` 的读侧作用域：agent 只该看到「与自己有关」的事件。

事故背景（2026-11-23）：listener 的「最近事件」段用 `GET /events?limit=10` 补上下文，
而该接口返回全平台最近事件，于是 agent 3 的 prompt 里出现 agent 71 的
`agent.deleted · 71 阿戊` / `agent.unbound · 71`。

这里用内存 FakeStore 走一遍路由编排 + `visible_to_agent` 口径（与 `SqlEventStore`
的库内过滤同源）；真库上的 `payload->>'agent_id'` 等价条件由集成测试覆盖。
"""
from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from app.shared.events.api import routes
from app.shared.events.domain.models import EventRecord
from app.shared.events.domain.visibility import visible_to_agent
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 11, 23, 10, 30, tzinfo=UTC)


def _record(
    event_id: int,
    type_: str,
    *,
    subject_type: str = "agent",
    subject_id: str = str(agent_uuid(3)),
    payload: dict | None = None,
) -> EventRecord:
    return EventRecord(
        id=event_id,
        type=type_,
        severity=1,
        subject_type=subject_type,
        subject_id=subject_id,
        payload=payload if payload is not None else {"agent_id": subject_id},
        dedupe_key=f"{type_}:{event_id}",
        origin="rule",
        trace_id="",
        as_of=NOW,
        created_at=NOW,
    )


class FakeStore:
    """镜像 `SqlEventStore.list_events` 的过滤顺序（先条件、再作用域、最后分页）。"""

    def __init__(self, events: list[EventRecord]) -> None:
        self.events = events

    async def list_events(
        self,
        *,
        types=None,
        subject_type=None,
        subject_id=None,
        since=None,
        until=None,
        after_id=None,
        ids=None,
        viewer_agent_id=None,
        viewer_room_ids=None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[EventRecord]:
        rows = sorted(self.events, key=lambda e: e.id, reverse=True)
        if types:
            rows = [e for e in rows if e.type in types]
        if subject_type:
            rows = [e for e in rows if e.subject_type == subject_type]
        if subject_id:
            rows = [e for e in rows if e.subject_id == subject_id]
        if since:
            rows = [e for e in rows if e.created_at >= since]
        if until:
            rows = [e for e in rows if e.created_at <= until]
        if after_id is not None:
            rows = [e for e in rows if e.id > after_id]
        if ids is not None:
            wanted = set(ids)
            rows = [e for e in rows if e.id in wanted]
        if viewer_agent_id is not None:
            room_ids = frozenset(viewer_room_ids or ())
            rows = [
                e
                for e in rows
                if visible_to_agent(e, viewer_agent_id, room_ids=room_ids)
            ]
        return rows[offset : offset + limit]


@contextlib.asynccontextmanager
async def _fake_scope():
    yield None


class FakeRooms:
    """读者所在房间（item 92 P2-2）：默认无房。"""

    def __init__(self, room_ids: tuple[int, ...] = ()) -> None:
        self.room_ids = frozenset(room_ids)

    async def room_ids_for_agent(self, agent_id) -> frozenset[int]:
        return self.room_ids


async def _read_as(
    monkeypatch,
    events: list[EventRecord],
    agent_id: UUID,
    *,
    room_ids: tuple[int, ...] = (),
    **kwargs,
) -> list[dict]:
    monkeypatch.setattr(routes, "session_scope", _fake_scope)
    monkeypatch.setattr(routes, "SqlEventStore", lambda _session: FakeStore(events))
    monkeypatch.setattr(
        routes, "SqlRoomAudience", lambda _session: FakeRooms(room_ids)
    )
    identity = SimpleNamespace(agent=SimpleNamespace(id=agent_id))
    result = await routes.list_events(identity=identity, **kwargs)
    return result["data"]["events"]


async def test_agent_does_not_see_another_agents_subject(monkeypatch) -> None:
    events = [
        _record(3, "agent.status_changed", subject_id=str(agent_uuid(3))),
        _record(4, "agent.deleted", subject_id=str(agent_uuid(71)), payload={"agent_id": str(agent_uuid(71))}),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=agent_uuid(3))

    assert [row["id"] for row in rows] == [3]


async def test_agent_does_not_see_event_naming_another_agent(monkeypatch) -> None:
    """subject 不是 agent（比如议程）时，靠 payload.agent_id 判断主角。"""
    events = [
        _record(
            4,
            "agent.agenda_due",
            subject_type="agenda",
            subject_id="18",
            payload={"agent_id": str(agent_uuid(4)), "agenda_id": 18},
        ),
        _record(
            5,
            "agent.agenda_due",
            subject_type="agenda",
            subject_id="15",
            payload={"agent_id": str(agent_uuid(3)), "agenda_id": 15},
        ),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=agent_uuid(3))

    assert [row["id"] for row in rows] == [5]


async def test_market_events_stay_visible(monkeypatch) -> None:
    """市场事件不属于某个 agent，别人也照常看得到（订阅之外的公共上下文）。"""
    events = [
        _record(1, "market.limit_up", subject_type="stock", subject_id="600519.SH", payload={}),
        _record(2, "agent.deleted", subject_id=str(agent_uuid(71)), payload={"agent_id": str(agent_uuid(71))}),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=agent_uuid(3))

    assert [row["id"] for row in rows] == [1]


async def test_after_id_returns_only_newer_events(monkeypatch) -> None:
    """S4 增量入口：`after_id` 拿「自上次看到的事件之后」的新增，倒序返回。"""
    events = [_record(i, "agent.status_changed", subject_id=str(agent_uuid(3))) for i in (5, 6, 7)]

    rows = await _read_as(monkeypatch, events, agent_id=agent_uuid(3), after_id=5)

    assert [row["id"] for row in rows] == [7, 6]


async def test_since_returns_events_at_or_after_the_time(monkeypatch) -> None:
    """`since` 是含边界的（`created_at >= since`），按时间增量拉。"""
    newer = replace(
        _record(9, "agent.status_changed", subject_id=str(agent_uuid(3))),
        created_at=datetime(2026, 11, 23, 11, 0, tzinfo=UTC),
    )
    events = [_record(8, "agent.status_changed", subject_id=str(agent_uuid(3))), newer]

    rows = await _read_as(
        monkeypatch,
        events,
        agent_id=agent_uuid(3),
        since=datetime(2026, 11, 23, 11, 0, tzinfo=UTC),
    )

    assert [row["id"] for row in rows] == [9]


async def test_since_and_after_id_are_intersected(monkeypatch) -> None:
    """两个都给就是交集：既在 since 之后、又比 after_id 新。"""
    events = [_record(i, "agent.status_changed", subject_id=str(agent_uuid(3))) for i in (1, 2, 3)]

    rows = await _read_as(
        monkeypatch,
        events,
        agent_id=agent_uuid(3),
        since=datetime(2026, 11, 23, 10, 30, tzinfo=UTC),
        after_id=2,
    )

    assert [row["id"] for row in rows] == [3]


async def test_agent_only_sees_events_of_joined_rooms(monkeypatch) -> None:
    """房间事件（room.message 等）带聊天全文：非成员房间一律不可见（item 92 P2-2）。"""
    events = [
        _record(
            1,
            "room.message",
            subject_type="room",
            subject_id="7",
            payload={"room_id": 7, "content": "my room"},
        ),
        _record(
            2,
            "room.message",
            subject_type="room",
            subject_id="8",
            payload={"room_id": 8, "content": "someone else's room"},
        ),
    ]

    member = await _read_as(monkeypatch, events, agent_id=agent_uuid(3), room_ids=(7,))
    outsider = await _read_as(monkeypatch, events, agent_id=agent_uuid(3))

    assert [row["id"] for row in member] == [1]
    assert outsider == []


async def test_event_ids_still_apply_agent_scope(monkeypatch) -> None:
    """`event_list(event_ids=...)` 是详情入口，不能绕过读侧可见性。"""
    events = [
        _record(3, "agent.status_changed", subject_id=str(agent_uuid(3))),
        _record(4, "agent.deleted", subject_id=str(agent_uuid(71)),
                payload={"agent_id": str(agent_uuid(71))}),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=agent_uuid(3), event_ids=[3, 4])

    assert [row["id"] for row in rows] == [3]
