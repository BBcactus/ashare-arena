"""撮合跳过可见性（roadmap #17）真库回归：有界 UPDATE、读路径与终态清空。

为什么必须真库：节流条件写在一条 `UPDATE ... WHERE` 里（原因变化 / 超过阈值 /
仍在途），并发语义与行回写只有真 Postgres 能验；读路径经
`portfolio.list_orders/get_order` 的序列化也要走真仓储。

**必须真库**：不做「DB 不可达则 skip」探测；本地用 `ARENA_TEST_DATABASE_URL`
指向 `alembic upgrade head` 后的临时库。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application import portfolio as portfolio_uc
from app.trading.domain.models import Account, Order, OrderStatus
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.identity_fixtures import principal_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600900"
NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)


async def _seed(principal_id: UUID) -> tuple[UUID, int]:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("100000.00"),
            )
        )
        assert account.id is not None
        order = await repo.add_order(
            Order(
                account_id=account.id,
                code=CODE,
                side=Side.BUY,
                price=Decimal("10.00"),
                qty=100,
                submitted_at=NOW,
            )
        )
        assert order.id is not None
        return account.id, order.id


async def _cleanup(account_id: UUID) -> None:
    async with session_scope() as session:
        for table in ("oms_trade", "oms_ledger", "oms_order_trigger", "oms_order"):
            await session.execute(
                text(f"delete from {table} where account_id = :aid"),
                {"aid": account_id},
            )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )


async def _row(order_id: int) -> tuple[str | None, datetime | None, str]:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        order = await repo.get_order(order_id)
        assert order is not None
        return order.last_match_skip, order.last_match_at, str(order.status)


async def test_record_skip_writes_and_read_paths_expose_it():
    principal = principal_uuid(7171)
    account_id, order_id = await _seed(principal)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.record_match_skip(
                order_id, reason="book.stale", at=NOW, min_interval_seconds=60
            )

        skip, at, status = await _row(order_id)
        assert (skip, at, status) == ("book.stale", NOW, "submitted")

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            account = await repo.get_account(account_id)
            assert account is not None
            listed = await portfolio_uc.list_orders(
                repo, Settings(), account=account
            )
            item = listed.to_dict()["fact"]["items"][0]
            assert item["last_match_skip"] == "book.stale"
            assert item["last_match_at"] == NOW.isoformat()

            detail = await portfolio_uc.get_order(
                repo, Settings(), order_id, principal_id=principal
            )
            fact = detail.to_dict()["fact"]
            assert fact["last_match_skip"] == "book.stale"
            assert fact["last_match_at"] == NOW.isoformat()
    finally:
        await _cleanup(account_id)


async def test_sql_update_is_bounded_by_reason_change_and_interval():
    account_id, order_id = await _seed(principal_uuid(7172))
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.record_match_skip(
                order_id, reason="book.stale", at=NOW, min_interval_seconds=60
            )

        # 同原因、3 秒后：WHERE 不命中，不写。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert not await repo.record_match_skip(
                order_id,
                reason="book.stale",
                at=NOW + timedelta(seconds=3),
                min_interval_seconds=60,
            )
        assert await _row(order_id) == ("book.stale", NOW, "submitted")

        # 原因变化：立即写。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.record_match_skip(
                order_id,
                reason="book.missing",
                at=NOW + timedelta(seconds=3),
                min_interval_seconds=60,
            )
        assert await _row(order_id) == (
            "book.missing",
            NOW + timedelta(seconds=3),
            "submitted",
        )

        # 同原因、超过阈值：刷新时间戳。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.record_match_skip(
                order_id,
                reason="book.missing",
                at=NOW + timedelta(seconds=64),
                min_interval_seconds=60,
            )
        assert await _row(order_id) == (
            "book.missing",
            NOW + timedelta(seconds=64),
            "submitted",
        )
    finally:
        await _cleanup(account_id)


async def test_terminal_order_clears_columns_and_rejects_late_skip_write():
    account_id, order_id = await _seed(principal_uuid(7173))
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.record_match_skip(
                order_id, reason="book.stale", at=NOW, min_interval_seconds=60
            )

        # 撤单（终态）在同一事务里清空两列。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            order = await repo.get_order_for_update(order_id)
            assert order is not None
            order.enter_terminal(OrderStatus.CANCELLED, at=NOW + timedelta(seconds=1))
            await repo.save_order(order)
        skip, at, status = await _row(order_id)
        assert status == "cancelled"
        assert (skip, at) == (None, None)

        # 迟到的跳过写入：状态已终态，UPDATE 的 WHERE 不命中，不得“复活”原因。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert not await repo.record_match_skip(
                order_id,
                reason="book.missing",
                at=NOW + timedelta(seconds=2),
                min_interval_seconds=60,
            )
        assert await _row(order_id) == (None, None, "cancelled")
    finally:
        await _cleanup(account_id)


async def test_legacy_null_order_reads_as_null():
    account_id, order_id = await _seed(principal_uuid(7174))
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            order = await repo.get_order(order_id)
            assert order is not None
            payload = order.to_payload()
            assert payload["last_match_skip"] is None
            assert payload["last_match_at"] is None
    finally:
        await _cleanup(account_id)
