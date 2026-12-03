"""板块成分替换的**真 session** 原子性（P0.1）。

共享 `AsyncSession` 上不开 savepoint；删除 + 插入同处外层事务，插入失败由调用方
整体回滚，旧成员不会丢。用探针板块代码，用例结束清理。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, text

from app.marketdata.infrastructure import sync_repository
from app.marketdata.infrastructure.models import SectorMember
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
BOARD = "BKTST_MEMBERS"
NOW = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(SectorMember).where(SectorMember.board_code == BOARD)
        )
        await session.commit()


async def _members() -> set[str]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(SectorMember.code).where(SectorMember.board_code == BOARD)
            )
        ).scalars().all()
        return set(rows)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_insert_failure_rolls_back_delete_and_keeps_old_members(monkeypatch):
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    SectorMember(
                        board_code=BOARD,
                        code="600000",
                        board_name="测试板块",
                        source="test",
                        ingested_at=NOW,
                    ),
                    SectorMember(
                        board_code=BOARD,
                        code="000001",
                        board_name="测试板块",
                        source="test",
                        ingested_at=NOW,
                    ),
                ]
            )
            await session.commit()

        real_insert = sync_repository.insert

        def _failing_insert(table):
            if table is SectorMember:
                raise RuntimeError("insert boom")
            return real_insert(table)

        monkeypatch.setattr(sync_repository, "insert", _failing_insert)
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            with pytest.raises(RuntimeError, match="insert boom"):
                await repo.replace_sector_members(
                    BOARD,
                    "测试板块",
                    ["600000", "000002"],
                    ingested_at=NOW,
                )
            # 等价于调用方 session_scope 收尾时的 rollback
            await session.rollback()

        assert await _members() == {"600000", "000001"}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_rolled_back_session_refuses_sector_member_writes():
    """真 `AsyncSession`：rollback 后 `in_transaction()` 为 False，写方法必须拒写。

    裸 `execute` 在已回滚的 session 上会**悄悄开一个新事务**，兄弟协程的写入就会在
    外层收尾后单独提交（半批成分）。守卫必须真的可达，而不是绑定方法恒真。
    """
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:
        async with session_scope() as session:
            session.add(
                SectorMember(
                    board_code=BOARD,
                    code="600000",
                    board_name="测试板块",
                    source="test",
                    ingested_at=NOW,
                )
            )
            await session.commit()

        async with session_scope() as session:
            await session.execute(text("select 1"))
            assert session.in_transaction() is True
            # 仓储在事务内构造（生产里也同样：task 先读板块清单再写成分）
            repo = SqlSyncRepository(session)
            await session.rollback()
            assert session.in_transaction() is False
            with pytest.raises(RuntimeError, match="外层事务已回滚"):
                await repo.replace_sector_members(
                    BOARD, "测试板块", ["000002"], ingested_at=NOW
                )

        # 守卫在 DELETE 之前拦下：旧成员原样保留，没有被清空
        assert await _members() == {"600000"}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_replace_commits_deduped_members():
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            written = await repo.replace_sector_members(
                BOARD,
                "测试板块",
                ["600000", "600000", "000009"],
                ingested_at=NOW,
            )
            await session.commit()

        assert written == 2
        assert await _members() == {"600000", "000009"}
    finally:
        await _cleanup()
