"""agent 侧「为什么没叫醒我」（L2）：`wake_skip_list` 的用例与调用形态。

守住三条口径：
1. **只读落表原因**：`subscription_skip` 有的才返回，`created_at` 用发布时刻；
2. **空结果不是 0**：gap 必须说明「未订阅 / 定向排除 / 级别上限 / 赛内收敛不落表」；
3. **过滤不静默**：类型写错直接报 `event.type_unknown`，不返回空页。
"""
from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from app.agent.api import mcp_server
from app.agent.api import routes as agent_routes
from app.agent.application.wake_skips import (
    DEFAULT_LIMIT,
    EMPTY_GAP,
    ListWakeSkips,
    normalize_event_type,
)
from app.agent.domain.feed import SkipEntry
from app.shared.events.domain.models import EventRecord
from app.shared.kernel.errors import InvalidArgument
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 12, 7, 10, 30, tzinfo=UTC)


def _event(event_id: int, event_type: str, created_at: datetime | None = None) -> EventRecord:
    at = created_at or NOW
    return EventRecord(
        id=event_id,
        type=event_type,
        severity=1,
        subject_type="stock",
        subject_id="600519.SH",
        payload={"code": "600519"},
        dedupe_key=f"k{event_id}",
        origin="rule",
        trace_id=f"trace-{event_id}",
        as_of=at,
        created_at=at,
    )


class FakePort:
    """只实现 page_skips；记录收到的过滤条件，验证透传而不是重算。"""

    def __init__(self, entries: list[SkipEntry]) -> None:
        self.entries = entries
        self.calls: list[dict[str, Any]] = []

    async def page_skips(
        self,
        agent_id: UUID,
        *,
        limit: int,
        event_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[SkipEntry]:
        self.calls.append(
            {
                "agent_id": agent_id,
                "limit": limit,
                "event_type": event_type,
                "since": since,
                "until": until,
            }
        )
        return self.entries[:limit]


async def test_returns_reason_and_publish_time() -> None:
    port = FakePort([SkipEntry(event=_event(9, "market.limit_up"), reason="wake_cooldown")])

    result = await ListWakeSkips(port).execute(agent_uuid(3))

    assert result.gap is None
    item = result.fact["items"][0]
    assert item["event_id"] == 9
    assert item["type"] == "market.limit_up"
    assert item["reason"] == "wake_cooldown"
    # 发布时刻按北京时间出口；as_of 是事件事实时点，两者都保留
    assert item["created_at"] == "2026-12-07T18:30:00+08:00"
    assert item["as_of"] == "2026-12-07T18:30:00+08:00"
    assert result.fact["count"] == 1
    assert result.evidence and "subscription_skip" in result.evidence


async def test_empty_result_is_a_gap_not_zero() -> None:
    port = FakePort([])

    result = await ListWakeSkips(port).execute(agent_uuid(3))

    assert result.fact["items"] == []
    assert result.fact["count"] == 0
    assert result.gap == EMPTY_GAP
    assert "未订阅" in result.gap and "不落表" in result.gap


async def test_filters_are_passed_through_not_reimplemented() -> None:
    port = FakePort([])
    since = NOW - timedelta(hours=1)
    until = NOW + timedelta(hours=1)

    await ListWakeSkips(port).execute(
        agent_uuid(3), limit=5, event_type="market.*", since=since, until=until
    )

    call = port.calls[0]
    assert call["limit"] == 5
    assert call["event_type"] == "market.*"
    assert call["since"] == since
    assert call["until"] == until


async def test_limit_defaults_to_one_screen() -> None:
    port = FakePort([])

    await ListWakeSkips(port).execute(agent_uuid(3))

    assert port.calls[0]["limit"] == DEFAULT_LIMIT == 20


@pytest.mark.parametrize("bad", ["market.nope", "market.*.x", "*"])
def test_unknown_event_type_is_rejected(bad: str) -> None:
    with pytest.raises(InvalidArgument) as exc:
        normalize_event_type(bad)

    assert exc.value.code == "event.type_unknown"


def test_wildcard_prefix_is_accepted() -> None:
    assert normalize_event_type("market.*") == "market.*"
    assert normalize_event_type("market.limit_up") == "market.limit_up"
    assert normalize_event_type(None) == ""


async def test_invalid_limit_and_time_window_are_rejected() -> None:
    port = FakePort([])
    with pytest.raises(InvalidArgument):
        await ListWakeSkips(port).execute(agent_uuid(3), limit=0)
    with pytest.raises(InvalidArgument):
        await ListWakeSkips(port).execute(agent_uuid(3), limit=101)
    with pytest.raises(InvalidArgument):
        await ListWakeSkips(port).execute(
            agent_uuid(3), since=NOW, until=NOW - timedelta(seconds=1)
        )


# ---------------------------------------------------------------- REST 编排


@contextlib.asynccontextmanager
async def _fake_scope():
    yield None


async def test_route_reads_own_agent_id(monkeypatch: pytest.MonkeyPatch) -> None:
    port = FakePort([SkipEntry(event=_event(9, "market.limit_up"), reason="quiet_hours")])
    monkeypatch.setattr(agent_routes, "session_scope", _fake_scope)
    monkeypatch.setattr(agent_routes, "SqlAgentActionRepository", lambda _session: port)
    identity = SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(3)))

    data = await agent_routes.list_wake_skips(identity=identity, event_type="market.*")

    assert port.calls[0]["agent_id"] == agent_uuid(3)
    assert port.calls[0]["event_type"] == "market.*"
    assert data["data"]["fact"]["count"] == 1
    assert data["data"]["gap"] is None


# ---------------------------------------------------------------- MCP 调用形态


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        box.update(method=method, path=path, **kwargs)
        return {"fact": {"items": [], "count": 0}, "gap": "stub", "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)
    return box


async def test_mcp_defaults_stay_minimal(captured: dict[str, Any]) -> None:
    await mcp_server.wake_skip_list()

    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/agent/wake-skips"
    assert captured["params"] == {"limit": 20}


async def test_mcp_passes_filters(captured: dict[str, Any]) -> None:
    await mcp_server.wake_skip_list(
        event_type="market.*",
        since="2026-12-07T09:30:00+08:00",
        until="2026-12-07T15:00:00+08:00",
        limit=50,
    )

    assert captured["params"] == {
        "limit": 50,
        "event_type": "market.*",
        "since": "2026-12-07T09:30:00+08:00",
        "until": "2026-12-07T15:00:00+08:00",
    }
