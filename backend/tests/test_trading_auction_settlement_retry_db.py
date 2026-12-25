"""真库回归（A1 评审 F1）：竞价结算的 code 级台账与订单成交必须原子、可重试。

基线缺陷（`backend/app/trading/application/auction.py` 旧实现）：

1. `_settle_code` 循环结束后**无条件**写 `status="settled"`——某个账户在
   09:25 被撮合/撤单占锁（`auction.account_busy`）时，缺口委托被标成已结算，
   重跑被整段短路，只能等 09:30 matcher 清 pending 转连续竞价（成交价不再是
   定盘价），且台账 `filled_orders/filled_qty` 与真实 trade 不一致；
2. `_settle_order` 每单 `commit()`——批次中途异常时「前几张 trade/ledger 已落、
   结算台账行缺失」的半成品留在库里，重跑无法对账修复。

修复口径：一 code 一事务（批内逐单 flush、批末一次 commit）；本轮存在
account_busy / settle_failed / settle_no_fill 缺口时台账写 `partial`，重跑继续
结剩余委托并按 code 累计计数；已成交委托由 `auction_pending` 清除 +
`oms_trade (order_id) WHERE match_type='open_auction'` 唯一索引保证不二次成交。

时序全部用 advisory 持锁 / 计数注入编排，不靠 sleep 碰运气。
**必须真库**：advisory 锁、事务边界与唯一索引只有真 Postgres 能给。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.shared.kernel.trading_rules import Side
from app.trading.application.auction import (
    GAP_ACCOUNT_BUSY,
    GAP_SETTLE_FAILED,
    SettleOpenAuction,
)
from app.trading.domain.models import Account, Order
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    AUCTION_DAY,
    AUCTION_PLACE_NOW,
    AUCTION_QUOTE_AS_OF,
    AUCTION_SETTLE_NOW,
    CODE,
    _AuctionMarket,
    _cleanup,
    _cleanup_settlements,
    _seed_security,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _settle(market: FakeMarket, *, repo_override=None):
    """一次 `SettleOpenAuction.execute`（独立 session；可注入改造过的仓储）。"""
    async with session_scope() as session:
        repo = (
            SqlTradingRepository(session)
            if repo_override is None
            else repo_override(session)
        )
        return await SettleOpenAuction(repo, market, _settings()).execute(
            now=AUCTION_SETTLE_NOW
        )


def _market() -> _AuctionMarket:
    return _AuctionMarket(replace(_quote(), as_of=AUCTION_QUOTE_AS_OF), _book())


async def _seed_buyer(principal_id: uuid.UUID, *, frozen: str) -> uuid.UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("97989.98"),
                frozen_cash=Decimal(frozen),
            )
        )
        assert account.id is not None
        return account.id


async def _seed_auction_buy(account_id: uuid.UUID, *, at: datetime) -> int:
    async with session_scope() as session:
        order = await SqlTradingRepository(session).add_order(
            Order(
                account_id=account_id,
                code=CODE,
                side=Side.BUY,
                price=Decimal("10.00"),
                qty=100,
                submitted_at=at,
                auction_pending=True,
            )
        )
        assert order.id is not None
        return order.id


async def _order_row(order_id: int) -> tuple[str, int, bool]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, filled_qty, auction_pending"
                    " from oms_order where id = :oid"
                ),
                {"oid": order_id},
            )
        ).one()
    return row[0], row[1], row[2]


async def _settlement_row() -> tuple[str, int, int, str] | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, filled_orders, filled_qty, gap"
                    " from oms_auction_settlement"
                    " where trade_date = :d and code = :c"
                ),
                {"d": AUCTION_DAY, "c": CODE},
            )
        ).one_or_none()
    return None if row is None else (row[0], row[1], row[2], row[3])


async def _trades_for(order_id: int) -> list[tuple[str, Decimal]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text("select match_type, price from oms_trade where order_id = :oid"),
                {"oid": order_id},
            )
        ).all()
    return [(r[0], r[1]) for r in rows]


async def test_auction_account_busy_writes_partial_and_retry_settles_once() -> None:
    """F1①：账户 B advisory 被占 → 台账 partial 不 settled；解锁重跑按定盘价补结、不重复成交。

    注入：另一会话全程持有账户 B 的 `pg_try_advisory_xact_lock`，结算对 B 的单
    三次 `try_lock_account` 必失败（`auction.account_busy`）；账户 A 的单正常成交。
    红→绿：基线在同一场景把台账写成 `settled`（本用例第一处台账断言即红），
    且重跑被整段短路，B 的单永远停在竞价池、台账计数与真实 trade 不一致。
    """
    security_inserted = await _seed_security(CODE)
    principal_a = uuid.uuid4()
    principal_b = uuid.uuid4()
    account_a = await _seed_buyer(principal_a, frozen="1005.01")
    account_b = await _seed_buyer(principal_b, frozen="1005.01")
    order_a = await _seed_auction_buy(account_a, at=AUCTION_PLACE_NOW)
    # 时间优先：A 的单先结算（先成交），B 的单撞锁。
    order_b = await _seed_auction_buy(
        account_b, at=AUCTION_PLACE_NOW.replace(minute=17)
    )
    held = asyncio.Event()
    release = asyncio.Event()

    async def _hold_account_b() -> None:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.try_lock_account(account_b)
            held.set()
            await release.wait()
            await session.rollback()

    holder = asyncio.create_task(_hold_account_b())
    try:
        await asyncio.wait_for(held.wait(), timeout=10)
        first = await _settle(_market())
        release.set()
        await asyncio.wait_for(holder, timeout=10)

        assert any(
            GAP_ACCOUNT_BUSY in gap and str(order_b) in gap for gap in first.gaps
        ), first.gaps
        row = await _settlement_row()
        assert row is not None and row[0] == "partial", (
            f"有 account_busy 缺口的轮次不得写 settled：{row}"
        )
        assert (row[1], row[2]) == (1, 100), f"partial 轮计数=本轮已成交：{row}"
        assert GAP_ACCOUNT_BUSY in row[3], row
        # A 的成交与 partial 台账在同一事务落库。
        assert await _order_row(order_a) == ("filled", 100, False)
        assert await _trades_for(order_a) == [("open_auction", Decimal("10.000"))]
        assert await _order_row(order_b) == ("submitted", 0, True)

        # 重跑：B 的单按定盘价结掉；A 的单不二次成交（pending 已清 + 唯一索引）。
        second = await _settle(_market())
        assert second.filled_orders == 1, second
        assert await _order_row(order_b) == ("filled", 100, False)
        assert await _trades_for(order_b) == [("open_auction", Decimal("10.000"))]
        assert len(await _trades_for(order_a)) == 1, "重试轮重复成交了 A 的单"
        row = await _settlement_row()
        assert row is not None and row[0] == "settled", row
        assert (row[1], row[2]) == (2, 200), f"台账计数必须跨轮累计：{row}"
        assert row[3] == ""
    finally:
        release.set()
        if not holder.done():
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        for acc, pid in ((account_a, principal_a), (account_b, principal_b)):
            await _cleanup(acc, pid, security_inserted=security_inserted)


class _FailOnNthAddTradeRepo(SqlTradingRepository):
    """第 N 次 `add_trade` 抛错（模拟结算中途崩溃 / DB 层故障）。"""

    def __init__(self, session, *, fail_on_call: int) -> None:
        super().__init__(session)
        self._fail_on_call = fail_on_call
        self.calls = 0

    async def add_trade(self, trade):
        self.calls += 1
        if self.calls == self._fail_on_call:
            raise RuntimeError("injected: settle crashed mid-batch")
        return await super().add_trade(trade)


async def test_auction_batch_failure_leaves_no_partial_commit() -> None:
    """F1②：批次中途抛错 → 整 code 回滚，绝不出现「trade 已落、结算台账缺失」半成品。

    注入：同 code 两张买单，第 2 次 `add_trade` 抛错。红→绿：基线逐单 commit——
    第一张成交已提交、异常直接从 `execute()` 冒出来（本用例在基线红在
    `RuntimeError` 未捕获，注入移除后也能看到 trades==1 的半成品）；修复后
    execute 按 code 捕获、整批回滚、记 `auction.settle_failed:batch` 缺口，
    台账与成交零残留，重跑把两张都结掉。
    """
    security_inserted = await _seed_security(CODE)
    principal_id = uuid.uuid4()
    account_id = await _seed_buyer(principal_id, frozen="2010.02")
    order_1 = await _seed_auction_buy(account_id, at=AUCTION_PLACE_NOW)
    order_2 = await _seed_auction_buy(
        account_id, at=AUCTION_PLACE_NOW.replace(minute=17)
    )
    market = _market()
    try:
        first = await _settle(
            market, repo_override=lambda s: _FailOnNthAddTradeRepo(s, fail_on_call=2)
        )
        assert any(
            f"{CODE}:{GAP_SETTLE_FAILED}" in gap for gap in first.gaps
        ), first.gaps
        assert first.filled_orders == 0, "整批已回滚，summary 不得计数"
        async with session_scope() as session:
            trades = (
                await session.execute(
                    text(
                        "select count(*) from oms_trade"
                        " where account_id = :aid and match_type = 'open_auction'"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert trades == 0, f"批次异常后仍有 {trades} 笔成交被提交（半成品）"
        assert await _settlement_row() is None, "异常轮不得留下台账行"
        assert await _order_row(order_1) == ("submitted", 0, True)
        assert await _order_row(order_2) == ("submitted", 0, True)

        # 重跑（注入已移除）：两张都按定盘价成交，台账 settled 计数=2。
        second = await _settle(market)
        assert second.filled_orders == 2, second
        row = await _settlement_row()
        assert row is not None and row[0] == "settled" and (row[1], row[2]) == (2, 200)
        async with session_scope() as session:
            trades = (
                await session.execute(
                    text(
                        "select count(*) from oms_trade"
                        " where account_id = :aid and match_type = 'open_auction'"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert trades == 2
    finally:
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
