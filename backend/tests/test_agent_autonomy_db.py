"""真库往返：周度承诺、逾期议程提醒与唤醒预算信号（item 583）。

隔离 schema（随机后缀，跑完 DROP）：在同一个 Postgres 实例里建所需表，不碰公共
`alembic_version` 与业务表。连不上库就 skip，与 `tests/test_owner_agenda_db.py` 同口径。
真 SQL 校验三件事：
1. `agent_commitment.cadence_weekday` 与 `agenda_item` 逾期计数列真的可写可读；
2. `RemindOverdueAgenda` 走 `overdue_agenda`（行锁 + 乐观计数）按宽限/间隔/上限补发，
   绑定承诺过了执行窗（`due_at + execution_window`）后停止普通提醒并置 done，
   且周度承诺在派发后补出下一周同周几的议程行；
3. `SqlEventStore.count_subscription_skips_since` 按 `event.created_at >= since` 与 reason 计数。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app.agent.application.wake import AgendaDispatcher, RemindOverdueAgenda
from app.agent.domain.commitment import Cadence
from app.agent.domain.models import AgendaStatus
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCHEMA = f"test_agent_autonomy_db_{uuid.uuid4().hex[:8]}"
AGENT_ID = agent_uuid(7)
OTHER_AGENT_ID = agent_uuid(8)
DUE = datetime(2026, 11, 23, 15, 30, tzinfo=CN_TZ)  # 周一，交易日
AFTER_DUE = DUE + timedelta(seconds=30)
GRACE = 1800.0
INTERVAL = 3600.0


class LiveSchema:
    """真库 + 隔离 schema（连不上就跳过）。"""

    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034 - 只当上下文用
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.agent.infrastructure.models import (
            AgendaItem as AgendaRow,
        )
        from app.agent.infrastructure.models import (
            AgentCommitment as CommitmentRow,
        )
        from app.core.config import settings
        from app.shared.events.infrastructure.models import (
            Event,
            EventDelivery,
            SubscriptionSkip,
            WakePolicy,
            WakeQueue,
        )
        from app.shared.events.infrastructure.models import (
            RunRecord as RunRecordRow,
        )
        from app.shared.infra.db import Base

        self.engine = create_async_engine(settings.database_url)
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            await self.engine.dispose()
            pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")
        async with self.engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
            await conn.execute(text(f"SET search_path TO {SCHEMA}"))
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        CommitmentRow.__table__,
                        AgendaRow.__table__,
                        Event.__table__,
                        EventDelivery.__table__,
                        SubscriptionSkip.__table__,
                        WakePolicy.__table__,
                        WakeQueue.__table__,
                        RunRecordRow.__table__,
                    ],
                )
            )
            await conn.execute(
                text(
                    'INSERT INTO wake_policy (agent_id, "on") '
                    """VALUES (:agent_id, '["agent.agenda_due"]'::jsonb)"""
                ),
                {"agent_id": AGENT_ID},
            )
        self.session = AsyncSession(self.engine)
        await self.session.execute(text(f"SET search_path TO {SCHEMA}"))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.session.close()
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await self.engine.dispose()


async def test_weekly_commitment_overdue_reminder_loop_uses_real_sql() -> None:
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    async with LiveSchema() as live:
        repo = SqlAgentRepository(live.session)
        events = SqlEventStore(live.session)
        commitment = await repo.create_commitment(
            commitment_id="cmt-weekly-db",
            agent_id=AGENT_ID,
            owner_user_id=None,
            room_id=None,
            title="每周复盘",
            cadence=Cadence.WEEKLY,
            cadence_weekday=1,
            due_at=DUE,
            execution_window_seconds=3600,
            created_by="agent",
        )
        persisted = await repo.get_commitment(commitment.commitment_id)
        assert persisted is not None
        assert persisted.cadence is Cadence.WEEKLY
        assert persisted.cadence_weekday == 1

        first = await repo.ensure_commitment_agenda(
            agent_id=AGENT_ID,
            commitment_id=commitment.commitment_id,
            kind="plan",
            question="每周复盘",
            due_at=DUE,
            priority=2,
            created_by="commitment:cmt-weekly-db",
        )
        await repo.commit()
        assert first.overdue_reminder_count == 0
        assert first.last_overdue_reminded_at is None

        dispatched = await AgendaDispatcher(repo, events).execute(now=AFTER_DUE)
        assert dispatched == 1
        due_row = await repo.get_agenda(first.id)
        assert due_row is not None
        assert due_row.status is AgendaStatus.DUE
        assert due_row.trigger_event_id is not None

        # 派发后周度承诺补出下一周同一周几的 pending 议程。
        pending = await repo.list_agenda(agent_id=AGENT_ID, status=AgendaStatus.PENDING)
        assert [(item.commitment_id, item.due_at) for item in pending] == [
            ("cmt-weekly-db", DUE + timedelta(days=7))
        ]

        remind = RemindOverdueAgenda(repo, events)
        # 宽限前不提醒。
        assert await remind.execute(now=DUE + timedelta(seconds=GRACE - 1)) == 0
        # 仍在执行窗内（due_at + execution_window = DUE + 3600s）：按普通逾期提醒。
        assert await remind.execute(now=DUE + timedelta(seconds=GRACE)) == 1
        row = await repo.get_agenda(first.id)
        assert row is not None
        assert row.overdue_reminder_count == 1
        assert row.last_overdue_reminded_at == DUE + timedelta(seconds=GRACE)
        # 间隔内不重复提醒。
        assert await remind.execute(now=DUE + timedelta(seconds=GRACE + 60)) == 0
        # 过了绑定承诺的执行窗（DUE + 5400s > DUE + 3600s）：不再发普通逾期提醒，
        # 置 done 交给后台核验（commitment-verify）通知 owner（item 622）。
        assert await remind.execute(now=DUE + timedelta(seconds=GRACE + INTERVAL)) == 0
        row = await repo.get_agenda(first.id)
        assert row is not None
        assert row.status is AgendaStatus.DONE
        assert row.overdue_reminder_count == 1
        rows = (
            await live.session.execute(
                text(
                    "SELECT dedupe_key, payload FROM event "
                    "WHERE type = 'agent.agenda_due' ORDER BY id"
                )
            )
        ).all()
        overdue = [(key, payload) for key, payload in rows if ":overdue:" in key]
        assert [key for key, _ in overdue] == [
            f"agenda_due:{first.id}:overdue:1",
        ]
        assert [payload["reminder_count"] for _, payload in overdue] == [1]
        assert all(payload["overdue"] is True for _, payload in overdue)
        # 超窗后更晚扫描也不会再普通提醒，且不重复建下一次。
        assert await remind.execute(now=DUE + timedelta(seconds=GRACE + 2 * INTERVAL)) == 0
        pending = await repo.list_agenda(agent_id=AGENT_ID, status=AgendaStatus.PENDING)
        assert [(item.commitment_id, item.due_at) for item in pending] == [
            ("cmt-weekly-db", DUE + timedelta(days=7))
        ]


async def test_wake_budget_signal_once_per_day_real_sql() -> None:
    from app.shared.events.application.publish import SKIP_WAKE_BUDGET, PublishEvent
    from app.shared.events.domain.catalog import WAKE_BUDGET_EXHAUSTED_TYPE
    from app.shared.events.domain.models import NewEvent
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    async with LiveSchema() as live:
        store = SqlEventStore(live.session)
        now = datetime(2026, 11, 24, 10, 0, tzinfo=CN_TZ)
        await live.session.execute(
            text(
                'UPDATE wake_policy SET "on" = \'["market.*"]\'::jsonb, '
                """budget = '{"max_wakes_per_day": 1}'::jsonb, priority = 1 """
                "WHERE agent_id = :agent_id"
            ),
            {"agent_id": AGENT_ID},
        )
        seed, created = await store.append(
            NewEvent(
                type="market.limit_up",
                subject_type="market",
                subject_id="600000",
                dedupe_key="seed-wake",
                as_of=now,
            )
        )
        assert created is True
        # 今天已经唤醒过一次（上限 1）：后续事件只会被记为 wake_budget 跳过。
        await live.session.execute(
            text(
                "INSERT INTO wake_queue (agent_id, event_id, priority, status, created_at) "
                "VALUES (:agent_id, :event_id, 1, 'done', :created_at)"
            ),
            {"agent_id": AGENT_ID, "event_id": seed.id, "created_at": now},
        )
        await live.session.commit()

        publisher = PublishEvent(store)
        first = await publisher.execute(
            NewEvent(
                type="market.limit_up",
                subject_type="market",
                subject_id="600000",
                dedupe_key="budget-p1-1",
                as_of=now,
            ),
            now=now,
        )
        assert first.woken_agents == []
        assert first.skipped_reasons == {AGENT_ID: SKIP_WAKE_BUDGET}

        second = await publisher.execute(
            NewEvent(
                type="market.limit_up",
                subject_type="market",
                subject_id="600001",
                dedupe_key="budget-p1-2",
                as_of=now,
            ),
            now=now,
        )
        assert second.skipped_reasons == {AGENT_ID: SKIP_WAKE_BUDGET}

        signals = (
            await live.session.execute(
                text(
                    "SELECT subject_type, subject_id, severity, origin, dedupe_key, payload "
                    "FROM event WHERE type = :type ORDER BY id"
                ),
                {"type": WAKE_BUDGET_EXHAUSTED_TYPE},
            )
        ).all()
        assert len(signals) == 1
        subject_type, subject_id, severity, origin, dedupe_key, payload = signals[0]
        assert subject_type == "agent"
        assert subject_id == str(AGENT_ID)
        assert severity == 2
        assert origin == "system"
        assert dedupe_key == f"{WAKE_BUDGET_EXHAUSTED_TYPE}:{AGENT_ID}:2026-11-24"
        assert payload["wakes_used"] == 1
        assert payload["daily_wake_limit"] == 1
        assert payload["wake_skip_count"] == 1

        queue_count = int(
            (
                await live.session.execute(
                    text("SELECT count(*) FROM wake_queue WHERE agent_id = :agent_id"),
                    {"agent_id": AGENT_ID},
                )
            ).scalar_one()
        )
        assert queue_count == 1  # 信号自身不入队，也不额外消耗唤醒预算
        skip_rows = (
            await live.session.execute(
                text(
                    "SELECT e.dedupe_key, s.reason FROM subscription_skip s "
                    "JOIN event e ON e.id = s.event_id WHERE s.agent_id = :agent_id"
                ),
                {"agent_id": AGENT_ID},
            )
        ).all()
        assert sorted(skip_rows) == [
            ("budget-p1-1", SKIP_WAKE_BUDGET),
            ("budget-p1-2", SKIP_WAKE_BUDGET),
        ]


async def test_count_subscription_skips_since_filters_day_and_reason() -> None:
    from app.shared.events.infrastructure.models import Event as EventRow
    from app.shared.events.infrastructure.models import SubscriptionSkip
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    async with LiveSchema() as live:
        day_start = datetime(2026, 11, 24, 0, 0, tzinfo=CN_TZ)
        events = []
        for index, (created_at, reason) in enumerate(
            [
                (day_start - timedelta(seconds=1), "wake_budget"),
                (day_start, "wake_budget"),
                (day_start + timedelta(hours=1), "wake_budget"),
                (day_start + timedelta(hours=2), "token_budget"),
            ]
        ):
            row = EventRow(
                type="market.limit_up",
                subject_type="market",
                subject_id=f"60000{index}",
                payload={},
                dedupe_key=f"skip-day-{index}",
                origin="rule",
                trace_id=f"trace-skip-{index}",
                as_of=created_at,
                created_at=created_at,
            )
            live.session.add(row)
            await live.session.flush()
            live.session.add(SubscriptionSkip(agent_id=AGENT_ID, event_id=row.id, reason=reason))
            events.append(row)
        # 另一 Agent 的同日同因跳过不应计入。
        live.session.add(
            SubscriptionSkip(
                agent_id=OTHER_AGENT_ID,
                event_id=events[2].id,
                reason="wake_budget",
            )
        )
        await live.session.commit()

        store = SqlEventStore(live.session)
        assert (
            await store.count_subscription_skips_since(AGENT_ID, day_start, reason="wake_budget")
            == 2
        )
        assert (
            await store.count_subscription_skips_since(AGENT_ID, day_start, reason="token_budget")
            == 1
        )
        assert (
            await store.count_subscription_skips_since(
                AGENT_ID,
                day_start + timedelta(hours=1),
                reason="wake_budget",
            )
            == 1
        )
