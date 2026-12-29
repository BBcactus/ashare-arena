"""真库回归（item 94）：09:25 开盘竞价结算必须同时落成交与结算台账。

背景：迁移 `20261279_auction_matching` 把 `oms_auction_settlement.id` 建成了
`uuid NOT NULL` 且无默认值，而模型是 bigint 自增。全新库上
`SqlTradingRepository.upsert_auction_settlement` 的 INSERT 不带 id，直接
`NotNullViolation`——竞价成交已提交、结算台账缺失，异常冒到结算任务层。
本用例走真实 `SettleOpenAuction` + `SqlTradingRepository`（不是 FakeRepo），
断言 `oms_trade`（`match_type=open_auction`）与 `oms_auction_settlement` 行都落库。
修复前的 schema（迁移 20261283 之前）上本用例必红。

**必须真库**：同 `test_trading_order_atomicity_db.py`，连不上测试库直接失败。
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.shared.events.infrastructure.models import Event
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from app.trading.application.auction import SettleOpenAuction
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.infrastructure.models import OmsAuctionSettlement, OmsTrade
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    _cleanup,
    _cleanup_settlements,
    _seed_account,
    _seed_security,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600000"
#: 本用例验的是「`auction_daily` 没有该日快照时用 live quote 兜底」这条路径。
#: `auction_daily` 是当日采集快照表（真库范围 2026-11-09 起），所以必须用采集
#: 范围之外的交易日：用 2026-11-19 会命中真库真实快照（600000=10.72），注入的
#: 10.00 限价买不到，用例在开发库上假红、在空测试库上假绿。2010-11-18 是周四，
#: 不在 `holidays.json`（2025–2027）里，按交易日历是交易日。
TODAY = date(2010, 11, 18)
AUCTION_PLACE_NOW = datetime(2010, 11, 18, 9, 16, 0, tzinfo=CN_TZ)
AUCTION_QUOTE_AS_OF = datetime(2010, 11, 18, 9, 24, 30, tzinfo=CN_TZ)
AUCTION_SETTLE_NOW = datetime(2010, 11, 18, 9, 25, 10, tzinfo=CN_TZ)


class _AuctionMarket(FakeMarket):
    async def auction_quote(self, code: str):
        return await self.quote(code)


async def test_auction_settle_lands_trade_and_settlement_row() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security(CODE)
    account_id = await _seed_account(principal_id)
    try:
        quote = replace(_quote(), as_of=AUCTION_QUOTE_AS_OF)
        market = _AuctionMarket(quote, _book())
        async with session_scope() as session:
            placed = await place_order(
                SqlTradingRepository(session),
                market,
                _settings(),
                PlaceOrderCommand(
                    code=CODE, side="buy", price=Decimal("10.00"), qty=100
                ),
                principal_id=principal_id,
                now=AUCTION_PLACE_NOW,
            )
        assert placed.ok, placed

        async with session_scope() as session:
            summary = await SettleOpenAuction(
                SqlTradingRepository(session), market, _settings()
            ).execute(now=AUCTION_SETTLE_NOW)
        assert summary.filled_orders == 1, summary
        assert summary.filled_qty == 100, summary

        async with session_scope() as session:
            trades = (
                (
                    await session.execute(
                        select(OmsTrade).where(OmsTrade.account_id == account_id)
                    )
                )
                .scalars()
                .all()
            )
            assert [(t.code, t.match_type, t.qty) for t in trades] == [
                (CODE, "open_auction", 100)
            ], trades

            settlement = (
                await session.execute(
                    select(OmsAuctionSettlement).where(
                        OmsAuctionSettlement.trade_date == TODAY,
                        OmsAuctionSettlement.code == CODE,
                    )
                )
            ).scalar_one()
            assert isinstance(settlement.id, int), "id 必须是 bigint 自增（item 94）"
            assert settlement.status == "settled"
            assert settlement.source == "quote"
            assert settlement.auction_price == Decimal("10.000")
            assert settlement.filled_orders == 1
            assert settlement.filled_qty == 100
            assert settlement.gap == ""

            events = (
                (
                    await session.execute(
                        select(Event).where(
                            Event.type == "trading.auction_settled",
                            Event.subject_id == CODE,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(events) == 1, events
            assert events[0].payload["account_id"] == str(account_id)
            assert events[0].payload["status"] == "settled"
            assert events[0].payload["filled_orders"] == 1
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
        await _cleanup_settlements((CODE,), trade_date=TODAY)
