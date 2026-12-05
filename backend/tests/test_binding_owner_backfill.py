"""S8 比赛账户绑定回填 `owner_user_id`：报名自动绑定要写、存量要回填。

两层：

1. **写路径**（真库）：`TradingAccountAdapter.ensure_account` 的比赛自动绑定必须把
   agent 的归属用户写进 `agent_account_binding.owner_user_id`，否则 S6 的
   `scope=owner` 跨 agent 只读（只认这一列）永远读不到比赛账户。
2. **迁移**（临时表）：`20261276_binding_owner_backfill` 按 `agent_id` join `agent`
   回填存量 NULL 行；agent 已删 / 无 owner 的行保持 NULL，重复执行 0 行。
"""
from __future__ import annotations

import importlib.util
import pathlib
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.competition.infrastructure.adapters import TradingAccountAdapter
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_contest_entry_fee_pool import INITIAL, POOL, _drop, _seed_agent

pytestmark = pytest.mark.asyncio(loop_scope="session")

#: `capital_account.contest_id` 没有 FK，取一个不会撞真实赛事的号即可。
CONTEST_ID = 2_147_000_800

MIGRATION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261276_binding_owner_backfill.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("_binding_owner_backfill", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_ensure_account_writes_binding_owner_user_id() -> None:
    """报名自动绑定写 owner_user_id，且 scope=owner 的按 owner 查询能命中它。"""
    seeded = await _seed_agent(pool_available=POOL)
    adapter = TradingAccountAdapter(settings, None)  # type: ignore[arg-type]
    account_id = await adapter.ensure_account(
        seeded.agent_principal_id,
        INITIAL,
        agent_id=seeded.agent_id,
        contest_id=CONTEST_ID,
    )
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            binding = await repo.get_binding(seeded.agent_id, account_id)
            owner_bindings = await repo.list_bindings_by_owner(seeded.owner_user_id)

        assert binding is not None
        assert binding.owner_user_id == seeded.owner_user_id
        # 跨 agent 只读的入口：按 owner 查得到刚报名的比赛账户
        assert [b.account_id for b in owner_bindings] == [account_id]
    finally:
        await _drop([], seeded)


async def test_ensure_binding_keeps_null_when_agent_has_no_owner() -> None:
    """平台公共 agent（owner_user_id 为 NULL）不写归属，绑定保持可空。"""
    tag = f"s8-noowner-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        agent_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                ),
                {"pid": agent_principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        await session.commit()

    adapter = TradingAccountAdapter(settings, None)  # type: ignore[arg-type]
    account_id = await adapter.ensure_account(
        agent_principal_id,
        Decimal("100000.00"),
        agent_id=agent_id,
        contest_id=CONTEST_ID + 1,
    )
    try:
        async with session_scope() as session:
            binding = await SqlTradingRepository(session).get_binding(agent_id, account_id)
        assert binding is not None
        assert binding.owner_user_id is None
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM agent_account_binding WHERE account_id = :aid"),
                {"aid": str(account_id)},
            )
            await session.execute(
                text("DELETE FROM capital_account WHERE id = :aid"),
                {"aid": str(account_id)},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": str(agent_id)}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"),
                {"pid": str(agent_principal_id)},
            )


async def test_migration_backfills_null_owner_and_is_idempotent() -> None:
    """临时表模拟存量：能确定归属的回填，agent 已删/无 owner 的留 NULL。"""
    module = _load_migration()
    owner = uuid.uuid4()
    owned_agent = uuid.uuid4()
    ownerless_agent = uuid.uuid4()
    deleted_agent = uuid.uuid4()

    def _run(conn) -> None:
        conn.execute(
            text("CREATE TEMP TABLE agent (id uuid PRIMARY KEY, owner_user_id uuid)")
        )
        conn.execute(
            text(
                "CREATE TEMP TABLE agent_account_binding "
                "(id int PRIMARY KEY, agent_id uuid, owner_user_id uuid)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO agent (id, owner_user_id) VALUES "
                "(:owned, :owner), (:ownerless, NULL)"
            ),
            {"owned": owned_agent, "ownerless": ownerless_agent, "owner": owner},
        )
        conn.execute(
            text(
                "INSERT INTO agent_account_binding (id, agent_id, owner_user_id) VALUES "
                "(1, :owned, NULL), "
                "(2, :ownerless, NULL), "
                "(3, :deleted, NULL), "
                "(4, :owned, :owner)"
            ),
            {
                "owned": owned_agent,
                "ownerless": ownerless_agent,
                "deleted": deleted_agent,
                "owner": owner,
            },
        )

        # 能确定归属的 1 行回填；无 owner / agent 已删 / 本来就有 owner 的都不动
        assert module.backfill_binding_owner(conn) == 1
        assert conn.execute(
            text("SELECT id, owner_user_id FROM agent_account_binding ORDER BY id")
        ).all() == [
            (1, owner),
            (2, None),
            (3, None),
            (4, owner),
        ]
        # 重复执行是 no-op
        assert module.backfill_binding_owner(conn) == 0

    # 专用 NullPool engine：临时表只活在这条连接上，不受全局连接池的事件循环影响。
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.run_sync(_run)
            await conn.rollback()
    finally:
        await engine.dispose()
