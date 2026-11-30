"""静默时段资讯累计（item 323）：静默窗口内的资讯不丢唤醒，累计到窗口结束一起投。

改造前 `publish.py` 命中 `quiet_hours` 直接 `skip + continue`：事件照旧落库，但既不叫醒
也不累计，窗口结束后没人补投。这里用一次性 PG16 事务钉住四条行为：

1. 静默期连来 3 条资讯 → 0 次唤醒、1 个批次，`run_after` 是静默结束时刻；到点整批投出。
2. `quiet_hours=[s,s]`（不静默）恢复即时投递。
3. 静默窗口与 `coalesce_ms` 叠加 → 只产生一个批次，`due` 取两者较晚者。
4. 开了实时行情的 agent：静默期资讯照样累计、行情事件不叫醒；窗口外行情仍能正常唤醒；
   未认领的资讯批与到期行情批可以合批，资讯不会被吞。

全部动作在 `begin()` 外层事务里，结束统一 rollback，不写共享库真实数据。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.application.publish import PublishEvent
from app.shared.events.application.wake import ClaimWakes
from app.shared.events.domain.market_feed import MARKET_FEED
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ

DAY = datetime(2026, 11, 30, tzinfo=CN_TZ)
NEXT_MORNING = DAY + timedelta(days=1)


def _at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute)


@asynccontextmanager
async def _session():
    """一次性 PG16：外层事务 + savepoint 模式，退出统一回滚。"""
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001 - 本机无库时跳过，而不是把用例判红
        pytest.skip(f"静默资讯累计用例需要真库：{exc}")
    transaction = await conn.begin()
    session = AsyncSession(
        bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await conn.close()


async def _subscribe(
    store: SqlEventStore,
    agent_id: UUID,
    *,
    budget: dict,
    on: list[str] | None = None,
) -> None:
    await store.upsert_policy(
        WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=on or ["market.*"],
            subscribe_where={},
            priority=1,
            budget=budget,
        )
    )


async def _publish(
    publisher: PublishEvent, agent_id: UUID, key: str, now: datetime, *, event_type: str = "market.news_flash"
):
    """发一条定向给该 agent 的事件（定向避免污染共享库里其他 agent 的队列）。"""
    payload = {"target_agent_id": str(agent_id), "title": key}
    if event_type == MARKET_FEED:
        payload["modules"] = {"indexes": {"items": []}}
    return await publisher.execute(
        NewEvent(
            type=event_type,
            subject_type="news" if event_type == "market.news_flash" else "agent",
            subject_id=key,
            dedupe_key=f"{agent_id}-{key}",
            as_of=now,
            payload=payload,
        ),
        now=now,
        commit=False,
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_hours_accumulate_news_into_one_wake() -> None:
    quiet_agent, loud_agent = uuid4(), uuid4()
    async with _session() as session:
        store = SqlEventStore(session)
        await _subscribe(store, quiet_agent, budget={"quiet_hours": [23, 8]})
        await _subscribe(store, loud_agent, budget={"quiet_hours": [0, 0]})
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        start = _at(DAY, 23, 30)

        for index in range(3):
            receipt = await _publish(
                publisher, quiet_agent, f"q{index}", start + timedelta(minutes=3 * index)
            )
            assert receipt.created is True
            assert receipt.woken_agents == []
            assert receipt.batched_agents == [quiet_agent]
            assert receipt.skipped_reasons == {}

        # 不静默的 agent 同一时刻恢复即时投递（run_after=23:45，下一次窗口）
        loud = await _publish(publisher, loud_agent, "loud", start)
        assert loud.woken_agents == [loud_agent]
        assert loud.batched_agents == []

        wakes = await store.list_wakes(agent_id=quiet_agent)
        assert len(wakes) == 1
        batch = wakes[0]
        assert batch.status == "queued"
        assert batch.run_after == _at(NEXT_MORNING, 8)
        assert len(await store.news_batch_events(batch.id)) == 3

        # 静默期内不可认领
        claimed = await ClaimWakes(store).execute(
            now=start + timedelta(minutes=5), agent_id=quiet_agent, commit=False
        )
        assert claimed == []

        # 静默结束：一个 wake 带走整个窗口累计的 3 条资讯
        claimed = await ClaimWakes(store).execute(
            now=_at(NEXT_MORNING, 8), agent_id=quiet_agent, commit=False
        )
        assert len(claimed) == 1
        wake, _run = claimed[0]
        members = await store.news_batch_events(wake.id)
        assert sorted(event.subject_id for event in members) == ["q0", "q1", "q2"]


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_window_and_coalesce_use_later_due() -> None:
    agent_id, lone_agent = uuid4(), uuid4()
    async with _session() as session:
        store = SqlEventStore(session)
        await _subscribe(
            store, agent_id, budget={"quiet_hours": [23, 8], "coalesce_ms": 20 * 60 * 1000}
        )
        await _subscribe(
            store, lone_agent, budget={"quiet_hours": [23, 8], "coalesce_ms": 20 * 60 * 1000}
        )
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        # 23:30 / 23:35：普通窗口 23:45 + 20min = 00:05，早于静默结束 08:00 → due=08:00
        await _publish(publisher, agent_id, "a", _at(DAY, 23, 30))
        await _publish(publisher, agent_id, "b", _at(DAY, 23, 35))
        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        assert wakes[0].run_after == _at(NEXT_MORNING, 8)
        assert len(await store.news_batch_events(wakes[0].id)) == 2

        # 07:50 仍在静默：普通窗口 08:00 + 20min = 08:20，晚于静默结束 → due 取 08:20。
        # 没有待领批次可并（另一个 agent），单独成批。
        await _publish(publisher, lone_agent, "solo", _at(NEXT_MORNING, 7, 50))
        wakes = await store.list_wakes(agent_id=lone_agent)
        assert [wake.run_after for wake in wakes] == [_at(NEXT_MORNING, 8, 20)]
        assert len(await store.news_batch_events(wakes[0].id)) == 1

        # 同一 agent 07:50 再来一条：并进 08:00 的待领批，不会为了等 08:20 再开一条
        await _publish(publisher, agent_id, "c", _at(NEXT_MORNING, 7, 50))
        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        assert wakes[0].run_after == _at(NEXT_MORNING, 8)
        assert len(await store.news_batch_events(wakes[0].id)) == 3


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_news_merges_into_batch_from_previous_window() -> None:
    """静默开始前那个窗口的资讯批还没领走时，静默期资讯并进去，窗口结束只投一次。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session)
        await _subscribe(store, agent_id, budget={"quiet_hours": [23, 8]})
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        # 22:50 的资讯按 15 分钟窗口在 23:00 到期，发布时还没进静默 → 自己一条批
        await _publish(publisher, agent_id, "before", _at(DAY, 22, 50))
        wakes = await store.list_wakes(agent_id=agent_id)
        assert [wake.run_after for wake in wakes] == [_at(DAY, 23)]

        # 23:05 已在静默：并进那个还没被领走的批，而不是再开一条 08:00 的
        receipt = await _publish(publisher, agent_id, "inside", _at(DAY, 23, 5))
        assert receipt.batched_agents == [agent_id]
        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        assert len(await store.news_batch_events(wakes[0].id)) == 2

        # 认领遇静默顺延到 08:00，一次带走两条
        assert await ClaimWakes(store).execute(
            now=_at(DAY, 23, 30), agent_id=agent_id, commit=False
        ) == []
        claimed = await ClaimWakes(store).execute(
            now=_at(NEXT_MORNING, 8), agent_id=agent_id, commit=False
        )
        assert len(claimed) == 1
        members = await store.news_batch_events(claimed[0][0].id)
        assert sorted(event.subject_id for event in members) == ["before", "inside"]


@pytest.mark.asyncio(loop_scope="session")
async def test_feed_agent_accumulates_news_but_market_stays_silent() -> None:
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session)
        await _subscribe(
            store,
            agent_id,
            budget={"quiet_hours": [23, 8], "market_feed": {"minutes": 5, "modules": ["indexes", "news"]}},
            on=[MARKET_FEED, "market.news_flash"],
        )
        await session.execute(
            text(
                "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
                """VALUES (:agent, 'listener', '["event_receipts"]'::jsonb)"""
            ),
            {"agent": agent_id},
        )
        publisher = PublishEvent(
            store, wake_cooldowns={"market.news_flash": 900}, market_feed_open=True
        )

        news = await _publish(publisher, agent_id, "feed-news", _at(DAY, 23, 30))
        assert news.batched_agents == [agent_id] and news.woken_agents == []

        quote = await _publish(
            publisher, agent_id, "feed-quote", _at(DAY, 23, 31), event_type=MARKET_FEED
        )
        assert quote.woken_agents == [] and quote.batched_agents == []
        assert quote.skipped_reasons == {agent_id: "quiet_hours"}

        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        assert wakes[0].run_after == _at(NEXT_MORNING, 8)
        members = await store.news_batch_events(wakes[0].id)
        assert [event.subject_id for event in members] == ["feed-news"]

        # 静默结束：资讯批正常投出（行情事件没被一起叫醒）
        claimed = await ClaimWakes(store).execute(
            now=_at(NEXT_MORNING, 8), agent_id=agent_id, commit=False
        )
        assert len(claimed) == 1

        # 窗口外行情恢复即时唤醒（资讯批已认领，不能再被它合批）
        market_open = await _publish(
            publisher, agent_id, "feed-quote-2", _at(NEXT_MORNING, 8), event_type=MARKET_FEED
        )
        assert market_open.woken_agents == [agent_id]


@pytest.mark.asyncio(loop_scope="session")
async def test_due_market_event_attaches_without_swallowing_news() -> None:
    """静默窗口在盘中结束（11:30 午休资讯累计到 13:00）：13:00 的行情批并入同一批。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(
            store,
            agent_id,
            budget={"quiet_hours": [11, 13], "market_feed": {"minutes": 5, "modules": ["indexes", "news"]}},
            on=[MARKET_FEED, "market.news_flash"],
        )
        await session.execute(
            text(
                "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
                """VALUES (:agent, 'listener', '["event_receipts"]'::jsonb)"""
            ),
            {"agent": agent_id},
        )
        publisher = PublishEvent(
            store, wake_cooldowns={"market.news_flash": 900}, market_feed_open=True
        )

        await _publish(publisher, agent_id, "held-news", _at(DAY, 11, 50))
        # 静默结束的同一时刻（13:00 开市），行情 tick 到期：并入待领的资讯批，而不是把资讯顶掉
        tick = await _publish(
            publisher, agent_id, "due-quote", _at(DAY, 13), event_type=MARKET_FEED
        )
        assert tick.batched_agents == [agent_id]
        assert tick.woken_agents == []

        claimed = await ClaimWakes(store).execute(
            now=_at(DAY, 13), agent_id=agent_id, commit=False
        )
        assert len(claimed) == 1
        wake, _run = claimed[0]
        subjects = {event.subject_id for event in await store.news_batch_events(wake.id)}
        assert subjects == {"held-news", "due-quote"}


# ------------------------------------------------------- 实时行情与资讯互斥（item 325）


async def _feed_agent(session: AsyncSession) -> tuple[UUID, SqlEventStore]:
    agent_id = uuid4()
    store = SqlEventStore(session, event_receipts=True)
    await _subscribe(
        store,
        agent_id,
        budget={"market_feed": {"minutes": 5, "modules": ["indexes", "news"]}},
        on=[MARKET_FEED, "market.news_flash"],
    )
    await session.execute(
        text(
            "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
            """VALUES (:agent, 'listener', '["event_receipts"]'::jsonb)"""
        ),
        {"agent": agent_id},
    )
    return agent_id, store


@pytest.mark.asyncio(loop_scope="session")
async def test_feed_subscription_merges_news_into_market_wake_in_session() -> None:
    """盘中：结算行情 tick 已在队列里时，资讯作为成员并入那一个 wake，不再单独开批。"""
    async with _session() as session:
        agent_id, store = await _feed_agent(session)
        publisher = PublishEvent(
            store, wake_cooldowns={"market.news_flash": 900}, market_feed_open=True
        )
        now = _at(DAY, 10)

        quote = await _publish(publisher, agent_id, "quote", now, event_type=MARKET_FEED)
        assert quote.woken_agents == [agent_id]

        news = await _publish(publisher, agent_id, "news", now)
        assert news.batched_agents == [agent_id] and news.woken_agents == []

        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        claimed = await ClaimWakes(store).execute(now=now, agent_id=agent_id, commit=False)
        assert len(claimed) == 1
        wake, _run = claimed[0]
        members = await store.news_batch_events(wake.id)
        assert {event.subject_id for event in members} == {"quote", "news"}
        # 同一事件只认一份状态：资讯只归属这一个 wake
        owners = await session.scalars(
            text(
                "SELECT b.wake_id FROM news_batch_event b JOIN event e ON e.id = b.event_id "
                "WHERE b.agent_id = :agent AND e.subject_id = 'news'"
            ),
            {"agent": agent_id},
        )
        assert list(owners) == [wake.id]


@pytest.mark.asyncio(loop_scope="session")
async def test_after_close_news_returns_to_independent_batch() -> None:
    """收盘后（行情停止投递）：资讯恢复独立批次，同窗口仍合并成一次唤醒。"""
    async with _session() as session:
        agent_id, store = await _feed_agent(session)
        publisher = PublishEvent(
            store, wake_cooldowns={"market.news_flash": 900}, market_feed_open=False
        )
        close = _at(DAY, 15, 30)

        first = await _publish(publisher, agent_id, "after-close-1", close)
        assert first.woken_agents == [agent_id]
        second = await _publish(
            publisher, agent_id, "after-close-2", close + timedelta(minutes=3)
        )
        assert second.batched_agents == [agent_id]

        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        assert wakes[0].run_after == _at(DAY, 15, 45)
        assert len(await store.news_batch_events(wakes[0].id)) == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_news_only_subscription_keeps_own_batch_in_session() -> None:
    """只订资讯、没订实时行情：盘中照旧走独立资讯批（行为与改造前一致）。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session)
        await _subscribe(store, agent_id, budget={}, on=["market.news_flash"])
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        now = _at(DAY, 10)

        receipt = await _publish(publisher, agent_id, "news-only", now)
        assert receipt.woken_agents == [agent_id]
        assert receipt.batched_agents == []
        wakes = await store.list_wakes(agent_id=agent_id)
        assert len(wakes) == 1
        assert wakes[0].run_after == _at(DAY, 10, 15)
