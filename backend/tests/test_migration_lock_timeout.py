"""`lock_timeout` 作用域契约：按事务 `SET LOCAL`，autocommit（CIC 所在）不受约束。

背景（评审 P1）：会话级 `SET lock_timeout` 会覆盖 `autocommit_block()`，把
`CREATE INDEX CONCURRENTLY` 打断并留下 `indisvalid=false` 的索引。修法是在每个事务
`BEGIN` 时 `SET LOCAL`——autocommit 块没有事务，CIC 只等不被打断。

这里直接测 `app/shared/infra/migration_lock_timeout.py` 的行为（不跑迁移链）：
事务内 `current_setting('lock_timeout')` 等于配置值；autocommit 引擎里是 `0`。
"""
from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.shared.infra.migration_lock_timeout import apply_per_transaction_lock_timeout


def _url() -> str:
    url = os.environ.get("ARENA_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("lock_timeout 作用域用例需要真库（ARENA_TEST_DATABASE_URL）")
    return url


async def _lock_timeout(conn) -> str:
    return str(
        await conn.scalar(text("SELECT current_setting('lock_timeout')"))
    )


def test_lock_timeout_applies_inside_transactions_only() -> None:
    url = _url()

    async def _run() -> None:
        engine = create_async_engine(url)
        apply_per_transaction_lock_timeout(engine.sync_engine, 4321)
        try:
            async with engine.connect() as conn:
                assert await _lock_timeout(conn) == "4321ms"
                # 提交后同一连接开新事务，必须重新设置（SET LOCAL 随事务结束消失）。
                await conn.commit()
                assert await _lock_timeout(conn) == "4321ms"
                await conn.commit()

            # autocommit = alembic `autocommit_block()` 的形态：SET LOCAL 是 no-op，
            # 会话值保持 0，CIC 不会因 lock_timeout 被取消。
            auto = create_async_engine(url, isolation_level="AUTOCOMMIT")
            apply_per_transaction_lock_timeout(auto.sync_engine, 4321)
            try:
                async with auto.connect() as conn:
                    assert await _lock_timeout(conn) == "0"
            finally:
                await auto.dispose()
        finally:
            await engine.dispose()

    asyncio.run(_run())
