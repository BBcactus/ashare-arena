"""`wake_queue` → `event_delivery` 的 agent 镜像（item 425 · 设计 §5.1 Phase 2）。

纯函数测「状态词汇 / 投递方式」；真库测「入队即写账本、认领与收尾推进状态、
重复入队不产第二行」——`ON CONFLICT DO NOTHING` 与批量 `UPDATE` 假表测不出来。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from app.shared.events.domain.models import WakeStatus
from app.shared.events.infrastructure.wake_delivery import (
    AGENT_CONSUMER_KIND,
    delivery_mode,
    delivery_status,
)


def test_every_wake_status_has_a_delivery_status() -> None:
    """状态机全量覆盖：新增唤醒状态时账本必须同时表态，否则会静默不同步。"""
    assert [s.value for s in WakeStatus if delivery_status(s.value) is None] == []


def test_unknown_wake_status_returns_none() -> None:
    assert delivery_status("no_such_status") is None


def test_human_directive_is_targeted() -> None:
    """人在对话里点名 → 定向（设计 §5.2）。"""
    assert delivery_mode("human.directive") == "targeted"


def test_subscription_events_are_subscription_mode() -> None:
    assert delivery_mode("market.limit_up") == "subscription"
    assert delivery_mode("risk.stop_loss") == "subscription"


# -- 真库：入队即写账本 + 状态推进 -------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
async def test_wake_mirrors_into_agent_delivery_rows() -> None:
    """入队写 delivered 行（payload 带 wake_id）→ 认领 claimed → 收尾 acked。"""
    from app.shared.events.infrastructure.sql_store import SqlEventStore
    from app.shared.infra.db import session_scope

    agent_id = uuid.uuid4()
    dedupe = f"test-wake-delivery:{uuid.uuid4().hex}"
    try:
        async with session_scope() as session:
            event_id = (
                await session.execute(
                    text(
                        "INSERT INTO event (type, severity, subject_type, subject_id, "
                        "payload, dedupe_key, origin, trace_id, as_of) "
                        "VALUES ('market.limit_up', 1, 'stock', '600519.SH', '{}'::jsonb, "
                        ":dedupe, 'rule', 't', now()) RETURNING id"
                    ),
                    {"dedupe": dedupe},
                )
            ).scalar_one()
            store = SqlEventStore(session)
            assert await store.enqueue_wake(
                event_id=event_id, agent_id=agent_id, priority=1
            )
            # 重复入队被唯一键挡下：账本也不能多出一行（幂等）。
            assert not await store.enqueue_wake(
                event_id=event_id, agent_id=agent_id, priority=1
            )
            wake_id = (
                await session.execute(
                    text(
                        "SELECT id FROM wake_queue "
                        "WHERE event_id = :event_id AND agent_id = :agent_id"
                    ),
                    {"event_id": event_id, "agent_id": agent_id},
                )
            ).scalar_one()

            rows = await store.list_deliveries_for_event(event_id)
            assert [
                (row.consumer_kind, row.consumer_id, row.mode, row.status)
                for row in rows
            ] == [(AGENT_CONSUMER_KIND, str(agent_id), "subscription", "delivered")]
            assert rows[0].payload == {"wake_id": wake_id}
            assert rows[0].wake_id == wake_id

            claimed = await store.claim_wakes(
                limit=5, now=rows[0].delivered_at, agent_id=agent_id
            )
            assert [item.id for item in claimed] == [wake_id]
            assert (await store.list_deliveries_for_event(event_id))[0].status == (
                "claimed"
            )

            await store.update_wake(wake_id, status=WakeStatus.DONE.value)
            done = (await store.list_deliveries_for_event(event_id))[0]
            assert done.status == "acked"
            assert done.consumed_at is not None
            assert done.acked_at is not None

            await session.execute(
                text("DELETE FROM event_delivery WHERE event_id = :event_id"),
                {"event_id": event_id},
            )
            await session.execute(
                text("DELETE FROM wake_queue WHERE event_id = :event_id"),
                {"event_id": event_id},
            )
            await session.execute(
                text("DELETE FROM event WHERE dedupe_key = :dedupe"),
                {"dedupe": dedupe},
            )
    except ProgrammingError:
        pytest.skip("本地库缺 event_delivery / wake_queue（需 alembic upgrade head）")
    except DBAPIError:
        pytest.skip("本地无可用 PG（与其他 *_db 用例同口径）")
