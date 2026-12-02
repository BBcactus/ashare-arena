"""源目录种子（P1）：幂等 + 不覆盖管理员改动 + 目录删源只停用不删行。

三条用例都在**外层事务里跑完再整体回滚**，不往共享开发库留行：
`AsyncSession(bind=conn, join_transaction_mode="create_savepoint")` 让种子内部的
`session.commit()` 只释放 savepoint，最后 `trans.rollback()` 全部撤销。
"""
from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, AsyncTransaction

from app.marketdata.domain.source_catalog import BUILTIN_SOURCES
from app.marketdata.infrastructure.models import MarketSource, MarketSourceCapability
from app.marketdata.infrastructure.source_catalog_seed import (
    REMOVED_NOTE,
    seed_source_catalog,
)
from app.shared.infra.db import get_engine

# 与应用同一条事件循环：engine 的连接池不能跨 loop 复用
pytestmark = pytest.mark.asyncio(loop_scope="session")

EXPECTED_CAPABILITIES = sum(len(spec.capabilities) for spec in BUILTIN_SOURCES)


async def _session() -> tuple[AsyncSession, AsyncTransaction]:
    conn = await get_engine().connect()
    trans = await conn.begin()
    return AsyncSession(bind=conn, join_transaction_mode="create_savepoint"), trans


async def test_seed_is_idempotent() -> None:
    session, trans = await _session()
    try:
        try:
            first = await seed_source_catalog(session)
        except ProgrammingError:  # 迁移还没跑（干净 worktree / 新环境）
            pytest.skip("market_source 表不存在，先跑 alembic upgrade head")
        assert first["sources_inserted"] >= 1
        assert first["capabilities_inserted"] >= 1

        counts = {
            "sources": len(
                (await session.execute(select(MarketSource))).scalars().all()
            ),
            "capabilities": len(
                (await session.execute(select(MarketSourceCapability))).scalars().all()
            ),
        }
        assert counts["capabilities"] >= EXPECTED_CAPABILITIES

        again = await seed_source_catalog(session)
        assert again == {
            "sources_inserted": 0,
            "sources_updated": 0,
            "sources_disabled": 0,
            "capabilities_inserted": 0,
        }, "第二次 seed 不应写任何行"
        assert (
            len((await session.execute(select(MarketSource))).scalars().all())
            == counts["sources"]
        )
        assert (
            len((await session.execute(select(MarketSourceCapability))).scalars().all())
            == counts["capabilities"]
        )
    finally:
        await session.close()
        await trans.rollback()


async def test_seed_does_not_overwrite_manual_priority() -> None:
    session, trans = await _session()
    try:
        try:
            await seed_source_catalog(session)
        except ProgrammingError:
            pytest.skip("market_source 表不存在，先跑 alembic upgrade head")
        row = await session.get(MarketSource, "eastmoney")
        assert row is not None
        managed_priority = row.priority + 7
        row.priority = managed_priority
        row.enabled = False
        await session.flush()

        again = await seed_source_catalog(session)
        assert again["sources_inserted"] == 0
        session.expire_all()
        kept = await session.get(MarketSource, "eastmoney")
        assert kept is not None
        assert kept.priority == managed_priority, "seed 不能覆盖管理员改过的优先级"
        assert kept.enabled is False, "seed 不能把管理员停用的源重新打开"
    finally:
        await session.close()
        await trans.rollback()


async def test_seed_disables_source_removed_from_catalog() -> None:
    session, trans = await _session()
    try:
        try:
            await seed_source_catalog(session)
        except ProgrammingError:
            pytest.skip("market_source 表不存在，先跑 alembic upgrade head")
        session.add(MarketSource(name="retired_source", label="已下线源", priority=99))
        await session.flush()

        stats = await seed_source_catalog(session)
        assert stats["sources_disabled"] >= 1
        session.expire_all()
        retired = await session.get(MarketSource, "retired_source")
        assert retired is not None, "目录删掉的源不物理删除"
        assert retired.enabled is False
        assert REMOVED_NOTE in (retired.notes or "")
    finally:
        await session.close()
        await trans.rollback()
