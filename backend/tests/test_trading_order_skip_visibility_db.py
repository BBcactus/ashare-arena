"""撮合跳过可见性（roadmap #17）真库回归：有界 UPDATE、读路径与终态清空。

为什么必须真库：节流条件写在一条 `UPDATE ... WHERE` 里（原因变化 / 超过阈值 /
仍在途），并发语义与行回写只有真 Postgres 能验；读路径经
`portfolio.list_orders/get_order` 的序列化也要走真仓储。

**必须真库**：不做「DB 不可达则 skip」探测；本地用 `ARENA_TEST_DATABASE_URL`
指向 `alembic upgrade head` 后的临时库。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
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
from app.trading.application.matching import OrderMatcher
from app.trading.domain.models import (
    Account,
    BookLevel,
    BookView,
    MatchSummary,
    Order,
    OrderStatus,
    Position,
    QuoteView,
)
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
        for table in (
            "oms_trade",
            "oms_ledger",
            "oms_order_trigger",
            "oms_order",
            "oms_position",
        ):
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

# ---------------------------------------------------------------------------
# 评审修复轮：plan.gaps 落库路径与「数据恢复后清旧原因」


def _quote_for(code: str, *, as_of: datetime = NOW) -> QuoteView:
    return QuoteView(
        code=code,
        name="测试股",
        price=Decimal("10.00"),
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=as_of,
        ingested_at=as_of,
        trade_date=as_of.date(),
        volume=1_000_000,
        source="test",
    )


def _book_for(
    *, bids: tuple[tuple[str, int], ...], asks: tuple[tuple[str, int], ...], ts: datetime
) -> BookView:
    return BookView(
        code=CODE,
        bids=tuple(BookLevel(Decimal(p), q) for p, q in bids),
        asks=tuple(BookLevel(Decimal(p), q) for p, q in asks),
        ts=ts,
        ingested_at=ts,
        trade_date=ts.date(),
        source="test",
    )


def _real_matcher(principal_id: UUID, book: BookView) -> OrderMatcher:
    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            yield SqlTradingRepository(session)

    return OrderMatcher(
        scope,
        None,  # type: ignore[arg-type]  # _apply 直接收 quote/book，不经过 market
        Settings(dev_principal_id=principal_id, matcher_force_session=True),
    )


async def _seed_sell_with_position(principal_id: UUID) -> tuple[UUID, int]:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal("0.00"),
                cash=Decimal("0.00"),
                withdrawable_cash=Decimal("0.00"),
            )
        )
        assert account.id is not None
        await repo.save_position(
            Position(
                account_id=account.id,
                code=CODE,
                qty_total=3000,
                qty_available=3000,
                frozen_qty=3000,
                cost_price=Decimal("9.0000"),
                last_price=Decimal("9.9000"),
            )
        )
        order = await repo.add_order(
            Order(
                account_id=account.id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("9.50"),
                qty=3000,
                submitted_at=NOW,
            )
        )
        assert order.id is not None
        return account.id, order.id


async def test_plan_gap_without_fill_is_persisted():
    """数据可用、限价内无成交：plan gap `book.no_fill_in_limit` 落库并在读路径可见。"""
    principal = principal_uuid(7175)
    account_id, order_id = await _seed(principal)
    try:
        book = _book_for(
            bids=(("10.00", 500),), asks=(("10.10", 500),), ts=NOW
        )
        matcher = _real_matcher(principal, book)
        summary = MatchSummary()
        order = Order(
            account_id=account_id,
            code=CODE,
            side=Side.BUY,
            price=Decimal("10.00"),
            qty=100,
            id=order_id,
            submitted_at=NOW,
        )

        await matcher._apply(
            order=order,
            quote=_quote_for(CODE),
            book=book,
            now=NOW,
            summary=summary,
        )

        assert summary.skipped == {f"{CODE}:book.no_fill_in_limit": 1}
        assert await _row(order_id) == ("book.no_fill_in_limit", NOW, "submitted")
    finally:
        await _cleanup(account_id)


async def test_recovery_partial_fill_clears_stale_skip():
    """`book.stale` → 盘口恢复 → 部分成交：旧原因清空、时间刷新（评审对抗实测）。"""
    principal = principal_uuid(7176)
    account_id, order_id = await _seed_sell_with_position(principal)
    try:
        stale_book = _book_for(bids=(("9.99", 1000),), asks=(), ts=NOW - timedelta(seconds=11))
        await _real_matcher(principal, stale_book)._apply(
            order=Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("9.50"),
                qty=3000,
                id=order_id,
                submitted_at=NOW,
            ),
            quote=_quote_for(CODE),
            book=stale_book,
            now=NOW,
            summary=MatchSummary(),
        )
        assert await _row(order_id) == ("book.stale", NOW, "submitted")

        recovered = NOW + timedelta(seconds=3)
        fresh_book = _book_for(bids=(("9.99", 1000),), asks=(), ts=recovered)
        summary = MatchSummary()
        await _real_matcher(principal, fresh_book)._apply(
            order=Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("9.50"),
                qty=3000,
                id=order_id,
                submitted_at=NOW,
            ),
            quote=_quote_for(CODE, as_of=recovered),
            book=fresh_book,
            now=recovered,
            summary=summary,
        )

        assert summary.filled_orders == 1
        assert await _row(order_id) == (None, recovered, "partial")
    finally:
        await _cleanup(account_id)
