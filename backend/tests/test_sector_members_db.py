"""板块成分替换的**真 session** 原子性（P0.1）。

共享 `AsyncSession` 上不开 savepoint；删除 + 插入同处外层事务，插入失败由调用方
整体回滚，旧成员不会丢。用探针板块代码，用例结束清理。
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.marketdata.infrastructure import sync_repository
from app.marketdata.infrastructure.models import (
    SectorMember,
    SectorMemberSnapshot,
    SectorMemberSnapshotBatch,
    SectorMeta,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
BOARD = "BKTST_MEMBERS"
NOW = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)


async def _cleanup() -> None:
    """删掉探针板块的全部痕迹：成员 + 当日快照（明细先于 batch，FK 指向 batch）。"""
    async with session_scope() as session:
        await session.execute(
            delete(SectorMember).where(SectorMember.board_code == BOARD)
        )
        await session.execute(
            delete(SectorMemberSnapshot).where(SectorMemberSnapshot.board_code == BOARD)
        )
        await session.execute(
            delete(SectorMemberSnapshotBatch).where(
                SectorMemberSnapshotBatch.board_code == BOARD
            )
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
async def test_replace_after_commit_does_not_false_alarm_on_real_session():
    """真 `AsyncSession`：commit / rollback 后 `in_transaction()` 为 False 是正常的。

    入口不要求已有事务（首条写会自动开事务）；旧实现用粘滞的 `_transaction_seen`
    区分「没跑过 SQL」与「事务已结束」，commit 后的第一次成分替换会误抛。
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
            # 先读一次再 commit：模拟任务在同一个 session 上先读板块清单
            await session.execute(text("select 1"))
            repo = SqlSyncRepository(session)
            await session.commit()
            assert session.in_transaction() is False

            written = await repo.replace_sector_members(
                BOARD, "测试板块", ["000002"], ingested_at=NOW
            )
            await session.commit()

        assert written == 1
        assert await _members() == {"000002"}

        async with session_scope() as session:
            await session.execute(text("select 1"))
            repo = SqlSyncRepository(session)
            await session.rollback()
            assert session.in_transaction() is False

            # rollback 后同样允许下一轮重新开事务写（不是「拒写」）
            written = await repo.replace_sector_members(
                BOARD, "测试板块", ["000003"], ingested_at=NOW
            )
            await session.commit()

        assert written == 1
        assert await _members() == {"000003"}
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


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_chunk_boundary_rollback_is_detected_on_real_session(monkeypatch):
    """真 `AsyncSession`：chunk 之间被兄弟协程回滚并 autobegin 新事务，守卫必须识别。

    这是 P2 的核心用例：rollback 之后的下一条 SQL 会让 `in_transaction()` 重新变 True，
    只看 `in_transaction()` 的守卫在真 session 上永远测不出回滚（死代码）。这里在第 1 个
    chunk 写完后真的 `rollback()` + `begin()`（等价于兄弟协程回滚后又开了新事务），断言：
    守卫按 `get_transaction()` 身份发现事务已换、抛错，且第 2 个 chunk 一条都不写；
    第 1 个 chunk 与 DELETE 已随回滚消失，旧成员保留。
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

        monkeypatch.setattr(
            sync_repository,
            "_chunks",
            lambda rows, size=1: (rows[i : i + 1] for i in range(0, len(rows), 1)),
        )

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            real_execute = session.execute
            member_inserts = 0

            async def execute(stmt, *args, **kwargs):
                nonlocal member_inserts
                result = await real_execute(stmt, *args, **kwargs)
                if not stmt.is_delete and getattr(stmt.table, "name", "") == "sector_member":
                    member_inserts += 1
                    if member_inserts == 1:
                        # 兄弟协程在这一 chunk 之后回滚，并在自己的下一句写时 autobegin。
                        await session.rollback()
                        await session.begin()
                return result

            monkeypatch.setattr(session, "execute", execute)

            with pytest.raises(RuntimeError, match="外层事务被回滚"):
                await repo.replace_sector_members(
                    BOARD, "测试板块", ["000002", "000003"], ingested_at=NOW
                )
            await session.rollback()

        # 第 2 个 chunk 一个都没写（守卫在写之前抛）；第 1 个已随回滚消失。
        assert member_inserts == 1
        assert await _members() == {"600000"}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_savepoint_rollback_between_chunks_is_detected_on_real_session(monkeypatch):
    """真 `AsyncSession`：savepoint 回滚时根事务身份不变，守卫也要能识别。

    兄弟协程在 `begin_nested()` 的 savepoint 里回滚时，`get_transaction()` 仍返回
    同一个根事务；只看根身份会漏报，后续 chunk 会继续写进一个新事务。这里在第 1 个
    chunk 后真的回滚 savepoint，断言守卫按 `get_nested_transaction()` 身份止损。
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

        monkeypatch.setattr(
            sync_repository,
            "_chunks",
            lambda rows, size=1: (rows[i : i + 1] for i in range(0, len(rows), 1)),
        )

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await session.execute(text("select 1"))
            nested = await session.begin_nested()
            real_execute = session.execute
            member_inserts = 0

            async def execute(stmt, *args, **kwargs):
                nonlocal member_inserts
                result = await real_execute(stmt, *args, **kwargs)
                if not stmt.is_delete and getattr(stmt.table, "name", "") == "sector_member":
                    member_inserts += 1
                    if member_inserts == 1:
                        # 只回滚 savepoint：根事务身份不变，旧守卫会漏报。
                        await nested.rollback()
                return result

            monkeypatch.setattr(session, "execute", execute)

            with pytest.raises(RuntimeError, match="外层事务被回滚"):
                await repo.replace_sector_members(
                    BOARD, "测试板块", ["000002", "000003"], ingested_at=NOW
                )
            # 根事务确实没被换掉：这正是旧守卫漏报的前提。
            assert session.get_transaction() is not None
            assert session.get_nested_transaction() is None
            await session.rollback()

        assert member_inserts == 1
        assert await _members() == {"600000"}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_sector_members_by_board_filters_kind_and_orders_deterministically():
    """`sector_meta.kind` 过滤：概念/无类型板块不混入行业映射，输出按 board_code、code 升序。

    隔离 schema 建表后 DROP，不触碰共享测试库业务数据。
    """
    settings = get_settings()
    schema = f"sector_members_{uuid.uuid4().hex[:12]}"
    admin_engine = create_async_engine(settings.database_url)
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - 连不上库（无 PG）时跳过
        await admin_engine.dispose()
        pytest.skip(f"需要真库：{exc}")
    scoped = create_async_engine(
        settings.database_url,
        connect_args={"server_settings": {"search_path": f'"{schema}", pg_catalog'}},
    )
    try:
        async with scoped.begin() as conn:
            for table in (SectorMeta.__table__, SectorMember.__table__):
                await conn.run_sync(lambda sync_conn, t=table: t.create(sync_conn))
            await conn.execute(
                text(
                    "INSERT INTO sector_meta (board_code, board_name, kind, ingested_at) VALUES "
                    "('BKI002', '行业二', 'industry', now()), "
                    "('BKI001', '行业一', 'industry', now()), "
                    "('BKC001', '概念一', 'concept', now()), "
                    "('BKNULL', '无类型', NULL, now())"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO sector_member (board_code, code, ingested_at) VALUES "
                    "('BKI002', '600000', now()), "
                    "('BKI001', '600000', now()), "
                    "('BKC001', '600000', now()), "
                    "('BKNULL', '000001', now()), "
                    "('BKI001', '000001', now())"
                )
            )
        session_factory = async_sessionmaker(scoped, expire_on_commit=False)
        async with session_factory() as session:
            repo = SqlSyncRepository(session)
            industry = await repo.sector_members_by_board(kind="industry")
            assert industry == {
                "BKI001": ["000001", "600000"],
                "BKI002": ["600000"],
            }
            assert "BKC001" not in industry and "BKNULL" not in industry
            # 不传 kind 保持既有全量口径
            everything = await repo.sector_members_by_board()
            assert set(everything) == {"BKI001", "BKI002", "BKC001", "BKNULL"}
    finally:
        try:
            async with admin_engine.connect() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                await conn.commit()
        finally:
            await scoped.dispose()
            await admin_engine.dispose()
