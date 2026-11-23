"""`GET /events` 的读侧作用域：agent 只该看到「与自己有关」的事件。

事故背景（2026-11-23）：listener 的「最近事件」段用 `GET /events?limit=10` 补上下文，
而该接口返回全平台最近事件，于是 agent 3 的 prompt 里出现 agent 71 的
`agent.deleted · 71 阿戊` / `agent.unbound · 71`。

这里用内存 FakeStore 走一遍路由编排 + `visible_to_agent` 口径（与 `SqlEventStore`
的库内过滤同源）；真库上的 `payload->>'agent_id'` 等价条件由集成测试覆盖。
"""
from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace

from app.shared.events.api import routes
from app.shared.events.domain.models import EventRecord
from app.shared.events.domain.visibility import visible_to_agent

NOW = datetime(2026, 11, 23, 10, 30, tzinfo=UTC)


def _record(
    event_id: int,
    type_: str,
    *,
    subject_type: str = "agent",
    subject_id: str = "3",
    payload: dict | None = None,
) -> EventRecord:
    return EventRecord(
        id=event_id,
        type=type_,
        severity=1,
        subject_type=subject_type,
        subject_id=subject_id,
        payload=payload if payload is not None else {"agent_id": int(subject_id)},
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
        viewer_agent_id=None,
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
        if viewer_agent_id is not None:
            rows = [e for e in rows if visible_to_agent(e, viewer_agent_id)]
        return rows[offset : offset + limit]


@contextlib.asynccontextmanager
async def _fake_scope():
    yield None


async def _read_as(monkeypatch, events: list[EventRecord], agent_id: int) -> list[dict]:
    monkeypatch.setattr(routes, "session_scope", _fake_scope)
    monkeypatch.setattr(routes, "SqlEventStore", lambda _session: FakeStore(events))
    identity = SimpleNamespace(agent=SimpleNamespace(id=agent_id))
    result = await routes.list_events(identity=identity)
    return result["data"]["events"]


async def test_agent_does_not_see_another_agents_subject(monkeypatch) -> None:
    events = [
        _record(3, "agent.status_changed", subject_id="3"),
        _record(4, "agent.deleted", subject_id="71", payload={"agent_id": 71}),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=3)

    assert [row["id"] for row in rows] == [3]


async def test_agent_does_not_see_event_naming_another_agent(monkeypatch) -> None:
    """subject 不是 agent（比如议程）时，靠 payload.agent_id 判断主角。"""
    events = [
        _record(
            4,
            "agent.agenda_due",
            subject_type="agenda",
            subject_id="18",
            payload={"agent_id": 4, "agenda_id": 18},
        ),
        _record(
            5,
            "agent.agenda_due",
            subject_type="agenda",
            subject_id="15",
            payload={"agent_id": 3, "agenda_id": 15},
        ),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=3)

    assert [row["id"] for row in rows] == [5]


async def test_market_events_stay_visible(monkeypatch) -> None:
    """市场事件不属于某个 agent，别人也照常看得到（订阅之外的公共上下文）。"""
    events = [
        _record(1, "market.limit_up", subject_type="stock", subject_id="600519.SH", payload={}),
        _record(2, "agent.deleted", subject_id="71", payload={"agent_id": 71}),
    ]

    rows = await _read_as(monkeypatch, events, agent_id=3)

    assert [row["id"] for row in rows] == [1]
