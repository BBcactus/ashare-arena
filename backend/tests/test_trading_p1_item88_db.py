"""真库回归（item 88 P1-1 ~ P1-5）：交易时段闸门 / T+1 / 归档 / 定向更新。

P1-1：T+1 解锁不再被开盘竞价窗口挡住——09:15 起的解锁必须在 09:25 竞价结算之前
      完成；09:25 竞价买入只锁当日买入部分，隔夜持仓 09:30 仍可卖；同日买入继续锁。
P1-2：退赛/收口撤单分页撤到没有在途委托（>200 张也全撤、冻结清零）；matcher 对
      已归档账户的残留委托只解冻作废，不再成交。
P1-3：统一交易窗口闸门——盘前/收盘后/非交易日拒单（order.session_closed），午休
      收单排队（可挂可撤）；撤单收盘后/非交易日拒（order.cancel_closed），午休允许。
      午休/收盘竞价排队单的行情新鲜度闸门放宽（行情源停在上一段连续竞价，PR #292
      评审 P1-1）：用最近可得行情作参考价，涨跌停/价格笼子照常校验。
P1-4：盯市与 T+1 解锁走定向列更新，不再整行回写覆盖并发成交的 qty_total/cost_price。
P1-5：归档前置闸门收进 `ArchiveAccount`，管理员路径与 owner 自助路径同一条：
      有持仓/在途委托 → 409 account.has_open_exposure，不退款、不归档。

为什么必须真库：分页可见性（autoflush=False）、T+1 解锁与竞价结算的先后、
身份映射下的列级更新、归档的账务副作用，只有真 Postgres + 真 `SqlTradingRepository`
能复现；行情用假桩（价格完全可控）。

**必须真库**：本文件不做「DB 不可达则 skip」探测，连不上测试库会直接失败（CI 自带
Postgres）；本地用 `ARENA_TEST_DATABASE_URL` 指向临时库（`alembic upgrade head` 后跑）。
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import func, select, text

from app.core.config import Settings
from app.marketdata.infrastructure.models import Security as SecurityRow
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.auction import SettleOpenAuction
from app.trading.application.binding import ArchiveAccount
from app.trading.application.capital import EnsureUserCapital
from app.trading.application.liquidation import LiquidateAccountAtMarket
from app.trading.application.matching import OrderMatcher, roll_t1
from app.trading.application.orders import (
    PlaceOrderCommand,
    cancel_order,
    place_order,
)
from app.trading.domain.models import Account, Order, Position
from app.trading.infrastructure.models import (
    CapitalAccount,
    OmsOrder,
    OmsPosition,
    OmsTrade,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600000"
TODAY = date(2026, 11, 19)  # 周四，非节假日
NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
AUCTION_UNLOCK = datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ)
AUCTION_SETTLE = datetime(2026, 11, 19, 9, 25, 10, tzinfo=CN_TZ)
AFTER_AUCTION = datetime(2026, 11, 19, 9, 30, tzinfo=CN_TZ)
LATE_ROLL = datetime(2026, 11, 19, 10, 30, tzinfo=CN_TZ)
PRE_OPEN = datetime(2026, 11, 19, 8, 0, tzinfo=CN_TZ)
LUNCH = datetime(2026, 11, 19, 12, 0, tzinfo=CN_TZ)
#: 午休期间生产可得的最新行情时点：东财 f86 停在 11:30（最后成交），采集器午休不采。
LUNCH_QUOTE = datetime(2026, 11, 19, 11, 30, tzinfo=CN_TZ)
CLOSING_AUCTION = datetime(2026, 11, 19, 14, 59, 30, tzinfo=CN_TZ)
#: 收盘竞价期间生产可得的最新行情时点：连续竞价 14:57 收尾。
CLOSING_QUOTE = datetime(2026, 11, 19, 14, 57, tzinfo=CN_TZ)
AFTER_CLOSE = datetime(2026, 11, 19, 15, 1, tzinfo=CN_TZ)
SATURDAY = datetime(2026, 11, 21, 10, 0, tzinfo=CN_TZ)
#: 100 股 @10.00 的冻结 = 1000.00 + 最低佣金 5.00 + 过户费 0.01
FROZEN = Decimal("1005.01")
#: 竞价结算用例专用交易日：`auction_daily` 只存当日采集快照（真库 2026-11-09 起），
#: 用 2026-11-19 会命中真库真实快照（600000=10.72），10.00 的买限价不跨越开盘价、
#: 委托不会在 09:25 被作废，用例只在空测试库上绿。2010-11-18 是周四且在
#: holidays.json（2025–2027）之外，按交易日历是交易日。
AUCTION_DAY = date(2010, 11, 18)
ARCHIVED_PLACE_NOW = datetime(2010, 11, 18, 9, 16, tzinfo=CN_TZ)
ARCHIVED_SETTLE_NOW = datetime(2010, 11, 18, 9, 25, 10, tzinfo=CN_TZ)


# ---------------------------------------------------------------- 种子 / 清理


@asynccontextmanager
async def _repo_scope():
    async with session_scope() as session:
        yield SqlTradingRepository(session)


async def _seed_security(code: str = CODE) -> bool:
    """确保 `securities` 有该代码；返回是否是本用例插入的（清理时只删自己插的）。"""
    async with session_scope() as session:
        exists = (
            await session.execute(
                text("select 1 from securities where code = :code"), {"code": code}
            )
        ).scalar_one_or_none()
        if exists:
            return False
        session.add(SecurityRow(code=code, name="浦发银行", market="SH", board="main"))
    return True


async def _seed_account(principal_id: UUID, *, cash: str = "100000.00") -> UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal(cash),
                cash=Decimal(cash),
                withdrawable_cash=Decimal(cash),
            )
        )
        assert account.id is not None
        return account.id


async def _seed_principal(principal_id: UUID) -> None:
    """归属用户：归档退款要求 `principal.kind='user'`（`resolve_user_principal`）。

    不建 principal 行时退款会被跳过（`refunded=0`），并发退款的用例必须建。
    """
    async with session_scope() as session:
        await session.execute(
            text(
                "insert into principal (id, kind, display_name) "
                "values (:pid, 'user', 'item88-test') "
                "on conflict (id) do nothing"
            ),
            {"pid": principal_id},
        )


async def _seed_position(
    account_id: UUID,
    *,
    code: str = CODE,
    qty_total: int = 100,
    qty_available: int = 0,
    cost_price: str = "10.0000",
    last_price: str = "10.00",
) -> None:
    async with session_scope() as session:
        await SqlTradingRepository(session).save_position(
            Position(
                account_id=account_id,
                code=code,
                qty_total=qty_total,
                qty_available=qty_available,
                cost_price=Decimal(cost_price),
                last_price=Decimal(last_price),
            )
        )


async def _seed_filled_buy(
    account_id: UUID,
    *,
    qty: int,
    price: str = "10.00",
    at: datetime,
    match_type: str = "continuous",
) -> int:
    """落一笔已成交买单（订单行 + 成交行）：T+1 解锁按 `oms_trade` 判当日买入。"""
    amount = Decimal(price) * qty
    async with session_scope() as session:
        order_id = (
            await session.execute(
                text(
                    "INSERT INTO oms_order "
                    "(account_id, code, side, price, qty, filled_qty, filled_amount, "
                    " status, submitted_at, filled_at) "
                    "VALUES (:acc, :code, 'buy', :price, :qty, :qty, :amount, "
                    "        'filled', :at, :at) RETURNING id"
                ),
                {
                    "acc": account_id,
                    "code": CODE,
                    "price": Decimal(price),
                    "qty": qty,
                    "amount": amount,
                    "at": at,
                },
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO oms_trade "
                "(order_id, account_id, code, side, price, qty, amount, fee, "
                " commission, stamp_tax, transfer_fee, traded_at, match_type) "
                "VALUES (:oid, :acc, :code, 'buy', :price, :qty, :amount, 0, "
                "        0, 0, 0, :at, :match_type)"
            ),
            {
                "oid": order_id,
                "acc": account_id,
                "code": CODE,
                "price": Decimal(price),
                "qty": qty,
                "amount": amount,
                "at": at,
                "match_type": match_type,
            },
        )
    return order_id


async def _cleanup(
    account_id: UUID,
    principal_id: UUID,
    *,
    security_inserted: bool,
    settlement_trade_date: date = TODAY,
) -> None:
    async with session_scope() as session:
        for table in (
            "oms_trade",
            "oms_ledger",
            "oms_order_trigger",
            "oms_order",
            "oms_position",
            "oms_roll",
            "risk_breaker",
        ):
            await session.execute(
                text(f"delete from {table} where account_id = :aid"), {"aid": account_id}
            )
        await session.execute(
            text(
                "delete from capital_transfer"
                " where account_id = :aid or principal_id = :pid"
            ),
            {"aid": account_id, "pid": principal_id},
        )
        await session.execute(
            text("delete from user_capital where principal_id = :pid"),
            {"pid": principal_id},
        )
        await session.execute(
            text("delete from audit_log where actor_id = :pid"),
            {"pid": str(principal_id)},
        )
        await session.execute(
            text("delete from event where payload->>'account_id' = :sid"),
            {"sid": str(account_id)},
        )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )
        # 竞价结算台账（唯一键 trade_date+code）与测试 principal 也要清，
        # 否则同一临时库重跑会命中「已结算」短路、principal 行残留。
        # 只清本用例交易日：真库里同一代码可能有真实结算台账，按 code 全删会误伤。
        await session.execute(
            text(
                "delete from oms_auction_settlement"
                " where code = :code and trade_date = :d"
            ),
            {"code": CODE, "d": settlement_trade_date},
        )
        await session.execute(
            text("delete from principal where id = :pid"), {"pid": principal_id}
        )
        if security_inserted:
            await session.execute(
                text("delete from securities where code = :code"), {"code": CODE}
            )


async def _position_row(account_id: UUID) -> OmsPosition | None:
    async with session_scope() as session:
        return (
            await session.execute(
                select(OmsPosition).where(
                    OmsPosition.account_id == account_id, OmsPosition.code == CODE
                )
            )
        ).scalar_one_or_none()


async def _account_row(account_id: UUID) -> CapitalAccount:
    async with session_scope() as session:
        account = await session.get(CapitalAccount, account_id)
        assert account is not None
        return account


async def _order_row(order_id: int) -> OmsOrder:
    async with session_scope() as session:
        order = await session.get(OmsOrder, order_id)
        assert order is not None
        return order


async def _place(
    principal_id: UUID,
    *,
    now: datetime = NOW,
    market: FakeMarket | None = None,
    settings: Settings | None = None,
):
    async with session_scope() as session:
        return await place_order(
            SqlTradingRepository(session),
            market or FakeMarket(_quote(), _book()),
            settings or _settings(),
            PlaceOrderCommand(code=CODE, side="buy", price=Decimal("10.00"), qty=100),
            principal_id=principal_id,
            now=now,
        )


async def _roll(now: datetime) -> list[dict]:
    async with session_scope() as session:
        return await roll_t1(SqlTradingRepository(session), None, now=now)


def _roll_entry(results: list[dict], account_id: UUID) -> dict:
    return next(r for r in results if r["account_id"] == account_id)


# ---------------------------------------------------------------- P1-1 T+1 解锁


async def test_t1_roll_at_0915_unlocks_overnight_before_auction() -> None:
    """09:15 解锁不再等 09:30：09:16 跑一轮就把隔夜持仓放成可卖（竞价结算之前）。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(account_id, qty_total=500, qty_available=0)
        results = await _roll(AUCTION_UNLOCK)

        assert _roll_entry(results, account_id)["status"] == "done"
        row = await _position_row(account_id)
        assert row is not None and row.qty_available == 500
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_t1_roll_after_auction_buy_keeps_today_buy_locked() -> None:
    """09:25 竞价买入 100 股后 09:30 解锁：隔夜 400 股可卖，当日竞价买入仍锁（T+1）。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(account_id, qty_total=500, qty_available=0)
        await _seed_filled_buy(
            account_id, qty=100, at=AUCTION_SETTLE, match_type="open_auction"
        )

        results = await _roll(AFTER_AUCTION)

        assert _roll_entry(results, account_id)["status"] == "done"
        row = await _position_row(account_id)
        assert row is not None
        assert row.qty_available == 400, "隔夜 400 股应可卖，竞价买入的 100 股应继续锁"
        assert row.qty_total == 500
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_t1_roll_late_run_keeps_same_day_buy_locked() -> None:
    """调度漏跑到 10:30：只放隔夜部分（500 − 当日买入 200 = 300），不把当日买入放成可卖。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(account_id, qty_total=500, qty_available=0)
        await _seed_filled_buy(account_id, qty=200, at=NOW)

        results = await _roll(LATE_ROLL)

        assert _roll_entry(results, account_id)["status"] == "done"
        row = await _position_row(account_id)
        assert row is not None and row.qty_available == 300
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_matcher_rolls_t1_in_auction_window_without_matching() -> None:
    """09:16 的 matcher 轮次：不撮合（scanned=0），但 T+1 解锁照跑。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(account_id, qty_total=500, qty_available=0)
        matcher = OrderMatcher(
            repo_scope=_repo_scope,
            market=object(),  # 竞价窗口不该碰行情：真碰了会 AttributeError
            settings=_settings(),
        )
        summary = await matcher.run_once(now=AUCTION_UNLOCK)

        assert summary.scanned == 0
        assert summary.filled_orders == 0
        row = await _position_row(account_id)
        assert row is not None and row.qty_available == 500
        async with session_scope() as session:
            roll = (
                await session.execute(
                    text(
                        "select status from oms_roll "
                        "where account_id = :aid and trade_date = :d"
                    ),
                    {"aid": account_id, "d": TODAY},
                )
            ).scalar_one_or_none()
        assert roll == "done"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ---------------------------------------------------------------- P1-2 分页撤单 / 归档撮合


class _NoQuoteMarket:
    """无持仓账户的清算不会取行情；真取了也返回空表。"""

    async def quotes(self, codes):
        return {}


async def test_liquidation_cancels_all_open_orders_beyond_one_page() -> None:
    """205 张在途买单：退赛收口必须全部撤掉、冻结清零（旧实现只撤前 100 张）。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id, cash="1000000.00")
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            account = await repo.get_account(account_id, for_update=True)
            assert account is not None
            for _ in range(205):
                await repo.add_order(
                    Order(
                        account_id=account_id,
                        code=CODE,
                        side=Side.BUY,
                        price=Decimal("10.00"),
                        qty=100,
                        est_fee=Decimal("0.00"),
                        submitted_at=NOW,
                    )
                )
                account.frozen_cash += Decimal("1000.00")
            await repo.save_account(account)
            await repo.commit()

        async with session_scope() as session:
            outcome = await LiquidateAccountAtMarket(
                SqlTradingRepository(session),
                _NoQuoteMarket(),
                note="测试收口",
                dedupe_prefix="test-item88-liquidate",
            ).execute(account_id=account_id, now=NOW)

        assert outcome is not None
        assert outcome.cancelled_orders == 205
        async with session_scope() as session:
            open_orders = (
                await session.execute(
                    select(func.count())
                    .select_from(OmsOrder)
                    .where(
                        OmsOrder.account_id == account_id,
                        OmsOrder.status.in_(["submitted", "partial"]),
                    )
                )
            ).scalar_one()
            cancelled = (
                await session.execute(
                    select(func.count())
                    .select_from(OmsOrder)
                    .where(
                        OmsOrder.account_id == account_id,
                        OmsOrder.status == "cancelled",
                    )
                )
            ).scalar_one()
        account_row = await _account_row(account_id)
        assert open_orders == 0, "分页没撤干净：仍有在途委托会在归档后继续撮合"
        assert cancelled == 205
        assert account_row.frozen_cash == Decimal("0.00")
        assert account_row.cash == Decimal("1000000.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_matcher_terminates_orders_of_archived_account() -> None:
    """已归档账户的残留委托：matcher 只解冻作废（cancelled），不再产生成交。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        order_id = placed.fact["id"]
        # 模拟历史残留：账户在归档闸门上线前已被归档（或归档与下单竞态）
        async with session_scope() as session:
            await session.execute(
                text("update capital_account set archived_at = now() where id = :aid"),
                {"aid": account_id},
            )

        matcher = OrderMatcher(
            repo_scope=_repo_scope,
            market=FakeMarket(_quote(), _book()),
            settings=_settings(),
        )
        summary = await matcher.run_once(now=NOW)

        assert summary.filled_trades == 0
        assert summary.filled_orders == 0
        order = await _order_row(order_id)
        account = await _account_row(account_id)
        async with session_scope() as session:
            trades = (
                await session.execute(
                    select(func.count())
                    .select_from(OmsTrade)
                    .where(OmsTrade.account_id == account_id)
                )
            ).scalar_one()
        assert order.status == "cancelled"
        assert "归档" in order.reason
        assert account.frozen_cash == Decimal("0.00"), "作废必须解冻，否则钱锁死在归档户"
        assert account.cash == Decimal("100000.00")
        assert trades == 0
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _AuctionMarket:
    """`SettleOpenAuction` 的开盘价兜底源：只实现 `auction_quote`。"""

    def __init__(self, price: Decimal, as_of: datetime) -> None:
        self._quote = replace(_quote(), price=price, as_of=as_of)

    async def auction_quote(self, code: str):
        return self._quote


async def test_auction_settle_skips_archived_account() -> None:
    """09:16 竞价挂单 → 账户归档 → 09:25 结算不成交：解冻作废，冻结归零。

    归档闸门正常挡住「有在途委托的账户」；这里模拟历史残留/归档竞态，
    结算入口必须自守（PR #292 对抗评审 P2-1）。同一用例钉住结算台账落库：
    `oms_auction_settlement.id` 是 bigint 自增（迁移 `20261283_auction_settlement_id`
    把建表时的 uuid 无默认值对齐到模型，item 94 / PR #293），仓储 upsert 不带 id
    依赖序列默认值——旧 schema 上这里会 NotNullViolation。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        market = FakeMarket(replace(_quote(), as_of=ARCHIVED_PLACE_NOW), _book())
        placed = await _place(principal_id, now=ARCHIVED_PLACE_NOW, market=market)
        assert placed.ok, placed
        order_id = placed.fact["id"]
        assert placed.fact["auction_pending"] is True

        # 模拟历史残留/竞态：账户带着在途竞价单被归档
        async with session_scope() as session:
            await session.execute(
                text("update capital_account set archived_at = now() where id = :aid"),
                {"aid": account_id},
            )

        async with session_scope() as session:
            summary = await SettleOpenAuction(
                SqlTradingRepository(session),
                _AuctionMarket(Decimal("10.00"), ARCHIVED_SETTLE_NOW),
                _settings(),
            ).execute(now=ARCHIVED_SETTLE_NOW)

        assert summary.filled_orders == 0
        assert summary.skipped == 1
        order = await _order_row(order_id)
        account = await _account_row(account_id)
        assert order.status == "cancelled"
        assert "归档" in order.reason
        # 终态 = 退出竞价池（Orca 跟踪项 107）：归档作废与撤单同一入口，标记不得残留
        assert order.auction_pending is False
        assert account.frozen_cash == Decimal("0.00"), "作废必须解冻，否则钱锁死在归档户"
        assert account.cash == Decimal("100000.00")
        async with session_scope() as session:
            trades = (
                await session.execute(
                    select(func.count())
                    .select_from(OmsTrade)
                    .where(OmsTrade.account_id == account_id)
                )
            ).scalar_one()
            ledger = (
                await session.execute(
                    text(
                        "select id, status, source, filled_orders, filled_qty, "
                        "auction_price from oms_auction_settlement "
                        "where trade_date = :d and code = :code"
                    ),
                    {"d": AUCTION_DAY, "code": CODE},
                )
            ).one_or_none()
            settled_event = (
                await session.execute(
                    text(
                        "select payload from event where type = 'trading.auction_settled' "
                        "and payload->>'account_id' = :sid"
                    ),
                    {"sid": str(account_id)},
                )
            ).scalar_one_or_none()
        assert trades == 0, "归档账户不能在竞价结算中成交"
        assert ledger is not None, "结算台账必须落库（id 列 bigint 自增）"
        ledger_id, status, source, filled_orders, filled_qty, auction_price = ledger
        assert isinstance(ledger_id, int), "台账主键是 bigint 自增（item 94 口径）"
        assert (status, source) == ("settled", "quote")
        assert (filled_orders, filled_qty) == (0, 0), "归档单不成交，台账计数为 0"
        assert auction_price == Decimal("10.000")
        assert settled_event is not None, "trading.auction_settled 事件必须发出"
        assert settled_event["status"] == "settled"
        assert settled_event["filled_orders"] == 0
        assert settled_event["code"] == CODE
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=security_inserted,
            settlement_trade_date=AUCTION_DAY,
        )


# ---------------------------------------------------------------- P1-3 交易窗口闸门


async def test_place_rejected_before_open() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        with pytest.raises(Conflict) as exc:
            await _place(principal_id, now=PRE_OPEN)
        assert exc.value.code == "order.session_closed"
        async with session_scope() as session:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(OmsOrder)
                    .where(OmsOrder.account_id == account_id)
                )
            ).scalar_one()
        account = await _account_row(account_id)
        assert count == 0
        assert account.frozen_cash == Decimal("0.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_place_at_lunch_is_accepted_and_queued() -> None:
    """午休 12:00 用 11:30 的最新行情可下单（收单排队）：委托入队 + 冻结。

    行情 as_of 用生产真实口径（东财 f86 停在 11:30），不是 12:00——旧实现按
    60s 新鲜度闸门会把午休下单全量拒成 quote.stale（PR #292 评审 P1-1）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        market = FakeMarket(replace(_quote(), as_of=LUNCH_QUOTE), _book())
        result = await _place(principal_id, now=LUNCH, market=market)

        assert result.ok, result
        assert result.fact["status"] == "submitted"
        assert result.fact["auction_pending"] is False
        # 参考价时点透出给调用方（age≈1800s）
        assert "age≈1800s" in result.evidence
        account = await _account_row(account_id)
        assert account.frozen_cash == FROZEN
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_place_at_closing_auction_uses_last_quote() -> None:
    """14:59 用 14:57 的最新行情可下单（收盘竞价占位）：排队不撮合，但收单成立。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        market = FakeMarket(replace(_quote(), as_of=CLOSING_QUOTE), _book())
        result = await _place(principal_id, now=CLOSING_AUCTION, market=market)

        assert result.ok, result
        assert result.fact["status"] == "submitted"
        account = await _account_row(account_id)
        assert account.frozen_cash == FROZEN
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_place_in_continuous_session_rejects_stale_quote() -> None:
    """放宽只给排队阶段：连续竞价 10:00 用 09:55 的行情仍然 quote.stale。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        market = FakeMarket(
            replace(_quote(), as_of=NOW - timedelta(minutes=5)), _book()
        )
        # `_settings()` 会读部署 `.env`：本地开发常把 RISK_QUOTE_MAX_AGE_SECONDS 放宽到
        # 数小时（模拟盘要能拿隔夜行情下单），那样 5 分钟前的行情按配置就不算过期，
        # 本用例在开发库上假红、在 CI 默认值下假绿。这里钉住默认 60s 口径。
        settings = _settings().model_copy(
            update={"risk_quote_max_age_seconds": 60.0}
        )
        with pytest.raises(Conflict) as exc:
            await _place(principal_id, now=NOW, market=market, settings=settings)
        assert exc.value.code == "quote.stale"
        account = await _account_row(account_id)
        assert account.frozen_cash == Decimal("0.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_place_rejected_after_close() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        with pytest.raises(Conflict) as exc:
            await _place(principal_id, now=AFTER_CLOSE)
        assert exc.value.code == "order.session_closed"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_place_rejected_on_weekend() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        with pytest.raises(Conflict) as exc:
            await _place(principal_id, now=SATURDAY)
        assert exc.value.code == "order.session_closed"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_rejected_after_close() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        order_id = placed.fact["id"]

        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await cancel_order(
                    SqlTradingRepository(session), _settings(), order_id, now=AFTER_CLOSE
                )
        assert exc.value.code == "order.cancel_closed"
        order = await _order_row(order_id)
        account = await _account_row(account_id)
        assert order.status == "submitted"
        assert account.frozen_cash == FROZEN
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_allowed_at_lunch() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        order_id = placed.fact["id"]

        async with session_scope() as session:
            result = await cancel_order(
                SqlTradingRepository(session), _settings(), order_id, now=LUNCH
            )
        assert result.ok, result
        order = await _order_row(order_id)
        account = await _account_row(account_id)
        assert order.status == "cancelled"
        assert account.frozen_cash == Decimal("0.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_rejected_on_weekend() -> None:
    """非交易日撤单与 place 的日历闸对齐：周六 10:00 拒（order.cancel_closed）。

    order_window 只看墙钟，周六 10:00 的 phase 仍是 MORNING、can_cancel=True；
    旧实现不查交易日历，会在交易所不营业的日子立即改单状态/解冻资金
    （PR #292 评审 P2-1）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        order_id = placed.fact["id"]

        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await cancel_order(
                    SqlTradingRepository(session), _settings(), order_id, now=SATURDAY
                )
        assert exc.value.code == "order.cancel_closed"
        assert exc.value.detail["trade_date"] == "2026-11-21"
        order = await _order_row(order_id)
        account = await _account_row(account_id)
        assert order.status == "submitted"
        assert account.frozen_cash == FROZEN
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ---------------------------------------------------------------- P1-4 定向列更新


async def test_mark_to_market_does_not_clobber_concurrent_fill() -> None:
    """盯市只写 last_price：并发成交改了 qty_total/cost_price 后，旧实现整行回写会抹掉。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(
            account_id, qty_total=500, qty_available=500, cost_price="10.0000"
        )

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await repo.get_position(account_id, CODE)
            assert held is not None and held.qty_total == 500

            # T2：并发成交（独立会话整行提交）：500 → 400 股，成本抬到 11.00
            async with session_scope() as s2:
                await SqlTradingRepository(s2).save_position(
                    Position(
                        account_id=account_id,
                        code=CODE,
                        qty_total=400,
                        qty_available=0,
                        cost_price=Decimal("11.0000"),
                        last_price=Decimal("10.50"),
                    )
                )
                await s2.commit()

            # T1：pulse 盯市——只该改 last_price
            await repo.update_position_last_price(account_id, CODE, Decimal("10.87"))
            await repo.commit()

        row = await _position_row(account_id)
        assert row is not None
        assert row.last_price == Decimal("10.870")
        assert row.qty_total == 400, "盯市把并发成交的 qty_total 回写成了旧值"
        assert row.cost_price == Decimal("11.0000"), "盯市把并发成交的 cost_price 回写成了旧值"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_t1_unlock_available_update_does_not_clobber_cost_price() -> None:
    """T+1 解锁只写 qty_available：并发成交改了成本/现价后，旧实现整行回写会抹掉。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(
            account_id, qty_total=500, qty_available=0, cost_price="10.0000"
        )

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await repo.get_position(account_id, CODE)
            assert held is not None and held.qty_available == 0

            async with session_scope() as s2:
                await SqlTradingRepository(s2).save_position(
                    Position(
                        account_id=account_id,
                        code=CODE,
                        qty_total=600,
                        qty_available=0,
                        cost_price=Decimal("10.5000"),
                        last_price=Decimal("10.20"),
                    )
                )
                await s2.commit()

            await repo.update_position_available(account_id, CODE, 400)
            await repo.commit()

        row = await _position_row(account_id)
        assert row is not None
        assert row.qty_available == 400
        assert row.qty_total == 600, "解锁把并发成交的 qty_total 回写成了旧值"
        assert row.cost_price == Decimal("10.5000")
        assert row.last_price == Decimal("10.200")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ---------------------------------------------------------------- P1-5 归档前置闸门


async def test_archive_with_positions_rejected_without_side_effects() -> None:
    """有持仓 → Conflict account.has_open_exposure；不归档、不退款、流水不动。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_position(account_id, qty_total=100, qty_available=100)

        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await ArchiveAccount(SqlTradingRepository(session)).execute(
                    account_id=account_id
                )
        assert exc.value.code == "account.has_open_exposure"
        assert exc.value.detail == {"positions": 1, "open_orders": 0}

        account = await _account_row(account_id)
        assert account.archived_at is None
        assert account.cash == Decimal("100000.00")
        async with session_scope() as session:
            transfers = (
                await session.execute(
                    text(
                        "select count(*) from capital_transfer where account_id = :aid"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert transfers == 0, "被拒的归档不能退款"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_archive_with_open_orders_rejected() -> None:
    """有在途委托 → Conflict account.has_open_exposure；账户保持未归档。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed

        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await ArchiveAccount(SqlTradingRepository(session)).execute(
                    account_id=account_id
                )
        assert exc.value.code == "account.has_open_exposure"
        assert exc.value.detail == {"positions": 0, "open_orders": 1}

        account = await _account_row(account_id)
        assert account.archived_at is None
        order = await _order_row(placed.fact["id"])
        assert order.status == "submitted"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_archive_empty_account_succeeds() -> None:
    """无持仓无在途委托：归档照常放行（闸门不误伤空账户）。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            account = await ArchiveAccount(SqlTradingRepository(session)).execute(
                account_id=account_id
            )
        assert account.archived_at is not None
        assert (await _account_row(account_id)).archived_at is not None
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _LockHookRepo(SqlTradingRepository):
    """在归档拿账户咨询锁之前，注入一个已提交的并发事务（模拟闸门竞态）。

    PR #292 对抗评审 P2-2：旧实现归档不拿账户锁，闸门查询通过后并发下单/成交
    仍能提交；这里把并发事务钉在「归档即将拿锁」的时点，确定性复现窗口。
    """

    def __init__(self, session, hook) -> None:
        super().__init__(session)
        self._hook = hook
        self.fired = False

    async def try_lock_account(self, account_id: UUID) -> bool:
        if not self.fired:
            self.fired = True
            await self._hook()
        return await super().try_lock_account(account_id)


async def test_archive_serializes_with_concurrent_place() -> None:
    """闸门检查在账户锁内：并发下单先提交 → 归档看到在途委托 → 409。

    旧实现闸门通过后并发单照样入队，归档按陈旧整行写把冻结的钱一起退走
    （账户已归档 + 委托在途 + 多退 1005.01）。修复后：不归档、不退款、冻结保持。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_principal(principal_id)
    try:
        async def inject() -> None:
            placed = await _place(principal_id)  # 完整真实 place_order，独立事务提交
            assert placed.ok, placed

        async with session_scope() as session:
            repo = _LockHookRepo(session, inject)
            with pytest.raises(Conflict) as exc:
                await ArchiveAccount(repo).execute(account_id=account_id)
        assert exc.value.code == "account.has_open_exposure"
        assert exc.value.detail == {"positions": 0, "open_orders": 1}

        account = await _account_row(account_id)
        assert account.archived_at is None, "并发下单后不能再归档"
        assert account.frozen_cash == FROZEN
        assert account.cash == Decimal("100000.00")
        async with session_scope() as session:
            transfers = (
                await session.execute(
                    text(
                        "select count(*) from capital_transfer where account_id = :aid"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert transfers == 0, "被拒的归档不能退款"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_archive_refund_reads_fresh_cash_under_lock() -> None:
    """退款按锁内重读的现金算：并发卖单成交（持仓清零、回款 +1000）不被抹掉。

    旧实现用锁前读到的账户对象退款（cash=100000），并发成交的回款 1000 被
    整行回写抹掉 = 少退；修复后按库里的 101000 退，账户清零。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_principal(principal_id)
    # 归档退款要求本金池已存在（本轮起归档不再凭空建池），先建池再跑退款。
    async with session_scope() as session:
        await EnsureUserCapital(SqlTradingRepository(session)).execute(principal_id)
    try:
        await _seed_position(
            account_id, qty_total=100, qty_available=100, cost_price="10.0000"
        )

        async def inject() -> None:
            # 并发卖单全部成交：持仓清零、回款 +1000（独立事务已提交）
            async with session_scope() as s:
                await s.execute(
                    text(
                        "update capital_account set cash = cash + 1000 "
                        "where id = :aid"
                    ),
                    {"aid": account_id},
                )
                await s.execute(
                    text(
                        "update oms_position set qty_total = 0, qty_available = 0, "
                        "cost_price = 0 where account_id = :aid and code = :code"
                    ),
                    {"aid": account_id, "code": CODE},
                )

        async with session_scope() as session:
            repo = _LockHookRepo(session, inject)
            outcome = await ArchiveAccount(repo).archive(account_id=account_id)

        assert outcome.refunded == Decimal("101000.00"), "退款必须按锁内重读的现金算"
        account = await _account_row(account_id)
        assert account.archived_at is not None
        assert account.cash == Decimal("0.00")
        assert account.initial_capital == Decimal("0.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
