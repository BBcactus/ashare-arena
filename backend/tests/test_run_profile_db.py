"""item 111 / S3 的真库契约：角色档位怎么流到认领回执、心跳 token 落到哪一列。

为什么必须真库：
- `SqlRoleCatalog.run_profile_of_agent` 是 **agent.role → role.name 的 join**，
  假仓储测不出「join 写错列」；
- `SqlRunHeartbeat.touch_runs(tokens=...)` 用的是 `CASE WHEN id IN (...) THEN ...`，
  只有 Postgres 才能证明它按 run 逐条写、不误伤别的 run。

隔离 schema（只建 run_record / agent / role）：跑完 DROP，不碰公共 `alembic_version`
与别的 worker 正在用的业务表。连不上库就 skip（与 conftest 同口径）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Self

import pytest
from sqlalchemy import text

from app.identity.infrastructure.models import Agent
from app.shared.events.infrastructure.models import RunRecord as RunRecordRow
from app.strategy.infrastructure.models import RoleRow
from tests.identity_fixtures import agent_uuid, principal_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCHEMA = "test_run_profile_db"
CN = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=CN)


class LiveSchema:
    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> Self:
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.core.config import settings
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
                        RunRecordRow.__table__,
                        Agent.__table__,
                        RoleRow.__table__,
                    ],
                )
            )
        self.session = AsyncSession(self.engine)
        await self.session.execute(text(f"SET search_path TO {SCHEMA}"))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.session.close()
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await self.engine.dispose()

    async def seed(self, *, role: str, name: str, kind: str, run_profile: dict) -> int:
        await self.session.execute(
            text(
                "INSERT INTO role (name, mandate, kind, run_profile, source) "
                "VALUES (:name, '{}'::jsonb, :kind, CAST(:profile AS jsonb), 'preset')"
            ),
            {"name": role, "kind": kind, "profile": __import__("json").dumps(run_profile)},
        )
        agent_id = (
            (
                await self.session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace) "
                        "VALUES (:principal, :name, :role, :ns) RETURNING id"
                    ),
                    {
                        "principal": principal_uuid(900 + len(name)),
                        "name": name,
                        "role": role,
                        "ns": f"ns-test-{name}",
                    },
                )
            ).scalar_one()
        )
        await self.session.commit()
        return agent_id


async def test_run_profile_flows_from_role_to_agent() -> None:
    """研究角色 3600s / 续 1 次：认领回执拿到的就是它（不是 900）。"""
    async with LiveSchema() as db:
        agent_id = await db.seed(
            role="研究猿",
            name="研究员一号",
            kind="research",
            run_profile={"run_timeout_seconds": 3600, "resume_limit": 1},
        )

        from app.identity.infrastructure.role_catalog import SqlRoleCatalog

        profile = await SqlRoleCatalog(db.session).run_profile_of_agent(agent_id)

    assert profile == {
        "kind": "research",
        "run_profile": {"run_timeout_seconds": 3600, "resume_limit": 1},
    }


async def test_run_profile_of_unknown_agent_is_none() -> None:
    async with LiveSchema() as db:
        from app.identity.infrastructure.role_catalog import SqlRoleCatalog

        assert await SqlRoleCatalog(db.session).run_profile_of_agent(agent_uuid(12345)) is None


async def test_heartbeat_writes_token_live_per_run() -> None:
    """心跳带 token：只写自己的、且在跑的 run；不传 tokens 时不动这一列。"""
    async with LiveSchema() as db:
        from app.shared.events.infrastructure.heartbeat import SqlRunHeartbeat
        from app.shared.events.infrastructure.sql_store import SqlEventStore

        store = SqlEventStore(db.session)
        mine = await store.open_run(
            agent_id=agent_uuid(7), session_id="wake:301", origin="schedule", access="held"
        )
        other = await store.open_run(
            agent_id=agent_uuid(8), session_id="wake:302", origin="schedule", access="held"
        )

        beat = SqlRunHeartbeat(db.session)
        touched = await beat.touch_runs(
            agent_id=agent_uuid(7), run_ids=[mine.id, other.id], now=NOW, tokens={mine.id: 1234}
        )
        await db.session.commit()

        row = (
            await db.session.execute(
                text("SELECT token_live FROM run_record WHERE id = :id"), {"id": mine.id}
            )
        ).scalar_one()
        theirs = (
            await db.session.execute(
                text("SELECT token_live FROM run_record WHERE id = :id"), {"id": other.id}
            )
        ).scalar_one()

        assert touched == 1  # 别的 agent 的 run 不归我管
        assert row == 1234
        assert theirs == 0

        # 老 listener 不带 run_tokens：心跳照打，进度列保持原值（不能被打回 0）
        await beat.touch_runs(agent_id=agent_uuid(7), run_ids=[mine.id], now=NOW + timedelta(seconds=30))
        await db.session.commit()
        again = (
            await db.session.execute(
                text("SELECT token_live FROM run_record WHERE id = :id"), {"id": mine.id}
            )
        ).scalar_one()
        assert again == 1234
