"""真库往返：owner 留的事项，到点真的进事件流 + 唤醒队列（item 127）。

单测里 `AgendaDispatcher` 用的是 Fake 存储；这里换**真 SQL**（`SqlAgentRepository` +
`SqlEventStore`）在隔离 schema 里跑一遍，证明「到点真的叫醒 agent」不是 Fake 的幻觉：
`agenda_item` → `event(type=agent.agenda_due)` → `wake_queue(agent_id=...)`。

隔离 schema：只在里面建 agenda_item / event / run_record / wake_policy / wake_queue 五张表，跑完就
DROP——不碰公共 `alembic_version` 与别的 worker 正在用的业务表。连不上库就 skip。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text

from app.agent.application.wake import AgendaDispatcher
from app.agent.application.workspace import AddOwnerAgenda
from app.agent.domain.agenda_origin import owner_origin
from app.agent.domain.models import AgendaStatus
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from tests.identity_fixtures import agent_uuid, user_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCHEMA = "test_owner_agenda_db"
AGENT_ID = agent_uuid(7)
USER_ID = user_uuid(3)
CN = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 24, 9, 0, tzinfo=CN)
DUE = datetime(2026, 11, 24, 9, 30, tzinfo=NOW.tzinfo)
AFTER_DUE = DUE + timedelta(seconds=30)


class LiveSchema:
    """真库 + 隔离 schema（连不上就跳过，与 `tests/conftest.py` 同口径）。"""

    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034 - 只当上下文用
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.agent.infrastructure.models import AgendaItem as AgendaRow
        from app.core.config import settings
        from app.shared.events.infrastructure.models import (
            Event,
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
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
            await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
            await conn.execute(text(f"SET search_path TO {SCHEMA}"))
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        AgendaRow.__table__,
                        Event.__table__,
                        # 投递闸要按 agent 汇总当日 token（`token_billed`），没有这张表
                        # 就说明这个 schema 与真实依赖不一致
                        RunRecordRow.__table__,
                        WakePolicy.__table__,
                        WakeQueue.__table__,
                    ],
                )
            )
            # 这个 agent 订阅了 «议程到期»：真实链路里由 identity 默认订阅写入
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


async def _events(session: Any) -> list[tuple[str, dict]]:
    rows = (
        await session.execute(
            text("SELECT type, payload FROM event ORDER BY id")
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


async def test_owner_entry_reaches_real_event_stream_and_wake_queue() -> None:
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    async with LiveSchema() as live:
        repo = SqlAgentRepository(live.session)
        created = await AddOwnerAgenda(repo).execute(
            agent_id=AGENT_ID,
            owner_user_id=USER_ID,
            title="开盘前看竞价",
            body="603000 竞价如果跌破 12.8 就别动，先等 09:35 的回封。",
            due_at=DUE,
            now=NOW,
        )
        await live.session.commit()
        assert created["created"] is True
        assert created["created_by"] == owner_origin(USER_ID)

        # 到点之前：一条事件都不该有
        assert await AgendaDispatcher(repo, SqlEventStore(live.session)).execute(now=AFTER_DUE - timedelta(minutes=5)) == 0
        await live.session.commit()
        assert await _events(live.session) == []

        dispatched = await AgendaDispatcher(repo, SqlEventStore(live.session)).execute(now=AFTER_DUE)
        await live.session.commit()
        assert dispatched == 1

        events = await _events(live.session)
        assert [event[0] for event in events] == ["agent.agenda_due"]
        payload = events[0][1]
        assert payload["from_owner"] is True
        assert payload["created_by"] == f"owner:{USER_ID}"
        assert payload["body"].startswith("603000 竞价")
        assert payload["agent_id"] == str(AGENT_ID)

        wakes = (
            await live.session.execute(
                text("SELECT agent_id, status FROM wake_queue ORDER BY id")
            )
        ).all()
        assert wakes == [(AGENT_ID, "queued")], "到点必须真的进这个 agent 的唤醒队列"

        agenda = await repo.get_agenda(created["agenda_id"])
        assert agenda is not None and agenda.status is AgendaStatus.DUE


async def test_wake_false_never_touches_event_stream() -> None:
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    async with LiveSchema() as live:
        repo = SqlAgentRepository(live.session)
        created = await AddOwnerAgenda(repo).execute(
            agent_id=AGENT_ID,
            owner_user_id=USER_ID,
            title="只是提醒自己",
            due_at=DUE,
            wake=False,
            now=NOW,
        )
        await live.session.commit()

        assert await AgendaDispatcher(repo, SqlEventStore(live.session)).execute(now=AFTER_DUE) == 0
        await live.session.commit()
        assert await _events(live.session) == []
        assert (
            await live.session.execute(text("SELECT count(*) FROM wake_queue"))
        ).scalar_one() == 0
        agenda = await repo.get_agenda(created["agenda_id"])
        assert agenda is not None and agenda.status is AgendaStatus.DONE
