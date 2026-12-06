"""`wake_skip_list` 的 SQL 契约：过滤、排序、时间窗都落在真库上。

为什么要真库：`subscription_skip` 自己没有时间列，排序/时间窗必须 join `event`；
假仓储按列表切片「天然排好」，验不出 `order_by(event.created_at desc)` 和
`event_type LIKE 'market.%'` 的真实行为。

库连不上整个文件 skip（同其它 `*_db.py`；worktree 用主 checkout 的 `.env`）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.wake_skips import ListWakeSkips
from app.agent.infrastructure.feed_repository import SqlAgentActionRepository
from app.shared.events.infrastructure.models import Event, SubscriptionSkip
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
#: 探针 agent：不建外键，用 993 段避开真 agent（同其它 `*_db.py` 的约定）。
PROBE_AGENT_ID = agent_uuid(993279)
T0 = datetime(2026, 12, 7, 1, 30, tzinfo=UTC)  # 北京时间 09:30


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from subscription_skip where agent_id = :aid"), {"aid": PROBE_AGENT_ID}
        )
        await session.execute(
            text("delete from event where dedupe_key like :prefix"), {"prefix": "probe-wake-skip:%"}
        )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"wake_skip 真库契约需要 Postgres（backend/.env 的 DATABASE_URL）：{exc}")
    await _cleanup()
    yield
    await _cleanup()


def _event(seq: int, event_type: str, at: datetime) -> Event:
    return Event(
        type=event_type,
        severity=1,
        subject_type="stock",
        subject_id="600519.SH",
        payload={"code": "600519"},
        dedupe_key=f"probe-wake-skip:{seq}",
        origin="rule",
        trace_id=f"probe-wake-skip-{seq}",
        as_of=at - timedelta(minutes=5),  # 事实时点故意早于发布时刻
        created_at=at,
    )


async def _seed() -> dict[str, int]:
    """三条落表 + 一条只有事件没有跳过（证明没被跳过的不会混进来）。"""
    async with session_scope() as session:
        rows = [
            _event(1, "market.limit_up", T0),
            _event(2, "market.limit_down", T0 + timedelta(minutes=10)),
            _event(3, "agent.agenda_due", T0 + timedelta(minutes=20)),
            _event(4, "market.limit_up", T0 + timedelta(minutes=30)),
        ]
        session.add_all(rows)
        await session.flush()
        session.add_all(
            [
                SubscriptionSkip(agent_id=PROBE_AGENT_ID, event_id=rows[0].id, reason="wake_cooldown"),
                SubscriptionSkip(agent_id=PROBE_AGENT_ID, event_id=rows[1].id, reason="quiet_hours"),
                SubscriptionSkip(agent_id=PROBE_AGENT_ID, event_id=rows[2].id, reason="wake_budget"),
            ]
        )
        await session.commit()
        return {"limit_up": rows[0].id, "limit_down": rows[1].id, "agenda": rows[2].id}


async def _read(**kwargs):
    async with session_scope() as session:
        return await ListWakeSkips(SqlAgentActionRepository(session)).execute(
            PROBE_AGENT_ID, **kwargs
        )


async def test_orders_by_publish_time_desc(db: None) -> None:
    ids = await _seed()

    result = await _read()

    # 发布时刻倒序：议程（+20min）> 跌停（+10min）> 涨停（+0min）；+30min 那条没跳过。
    assert [item["event_id"] for item in result.fact["items"]] == [
        ids["agenda"],
        ids["limit_down"],
        ids["limit_up"],
    ]
    assert result.fact["items"][0]["reason"] == "wake_budget"


async def test_wildcard_filters_by_domain(db: None) -> None:
    ids = await _seed()

    result = await _read(event_type="market.*")

    assert [item["event_id"] for item in result.fact["items"]] == [
        ids["limit_down"],
        ids["limit_up"],
    ]


async def test_exact_type_filter(db: None) -> None:
    ids = await _seed()

    result = await _read(event_type="agent.agenda_due")

    assert [item["event_id"] for item in result.fact["items"]] == [ids["agenda"]]


async def test_time_window_uses_publish_time_not_as_of(db: None) -> None:
    ids = await _seed()

    # event.as_of 都是 created_at - 5min；按 as_of 过滤会把 +0min 那条也带进来
    result = await _read(since=T0 + timedelta(minutes=5), until=T0 + timedelta(minutes=15))

    assert [item["event_id"] for item in result.fact["items"]] == [ids["limit_down"]]


async def test_no_skip_rows_is_a_gap(db: None) -> None:
    ids = await _seed()

    result = await _read(event_type="agent.agenda_due", since=T0 + timedelta(hours=1))

    assert result.fact["items"] == []
    assert result.gap and "不落表" in result.gap
    assert ids["agenda"]  # 数据确实存在，只是被时间窗排除
