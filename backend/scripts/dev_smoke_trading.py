"""交易链路冒烟：真实 PG + 假行情，验证 下单→撮合→账务 全链路与对账不变量。

用法（backend/ 下）：.venv/Scripts/python.exe scripts/dev_smoke_trading.py
脚本自建 principal=999 的临时账户，跑完删掉，不动 dev 账户。
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import delete

from app.core.config import get_settings
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.application.matching import OrderMatcher, roll_t1
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.application.portfolio import get_account, list_positions
from app.trading.domain.models import Account, BookLevel, BookView, QuoteView
from app.trading.infrastructure.container import trading_repo_scope
from app.trading.infrastructure.models import (
    CapitalAccount,
    OmsLedger,
    OmsOrder,
    OmsPosition,
    OmsRoll,
    OmsTrade,
)

PRINCIPAL = 999
CODE = "600000"
NOW = datetime.now(CN_TZ).replace(microsecond=0)


class FakeMarket:
    """开盘状态：卖一 10.00 × 600，卖二 10.01 × 600。"""

    def __init__(self) -> None:
        self._quote = QuoteView(
            code=CODE,
            name="浦发银行",
            price=Decimal("10.00"),
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=NOW,
            ingested_at=NOW,
            trade_date=NOW.date(),
        )
        self._book = BookView(
            code=CODE,
            bids=(BookLevel(Decimal("9.99"), 500),),
            asks=(BookLevel(Decimal("10.00"), 600), BookLevel(Decimal("10.01"), 600)),
            ts=NOW,
            ingested_at=NOW,
            trade_date=NOW.date(),
            source="smoke",
        )

    async def quote(self, code: str) -> QuoteView:
        return self._quote

    async def quotes(self, codes):
        return {c: self._quote for c in codes}

    async def book(self, code: str) -> BookView:
        return self._book


async def main() -> None:
    settings = get_settings().model_copy(
        update={"dev_principal_id": PRINCIPAL, "matcher_force_session": True}
    )
    market = FakeMarket()

    async with trading_repo_scope() as repo:
        await repo.add_account(
            Account(
                id=None,
                principal_id=PRINCIPAL,
                initial_capital=Decimal("1000000.00"),
                cash=Decimal("1000000.00"),
                withdrawable_cash=Decimal("1000000.00"),
                source="personal",
            )
        )
        await repo.commit()

    async with trading_repo_scope() as repo:
        account = await repo.get_account_by_principal(PRINCIPAL)
        assert account is not None
        result = await place_order(
            repo,
            market,
            settings,
            PlaceOrderCommand(code=CODE, side="buy", price=Decimal("10.01"), qty=1000),
            now=NOW,
        )
        print("下单:", result.fact["status"], "冻结", result.fact["frozen_remaining"])

    matcher = OrderMatcher(trading_repo_scope, market, settings)
    summary = await matcher.run_once(now=NOW)
    print("撮合:", {"scanned": summary.scanned, "trades": summary.filled_trades, "orders": summary.filled_orders})

    async with trading_repo_scope() as repo:
        account = await repo.get_account_by_principal(PRINCIPAL)
        assert account is not None
        positions = await repo.list_positions(account.id)
        orders = await repo.list_orders(account.id)
        trades = await repo.list_trades(account.id)
        ledger = await repo.list_ledger(account.id)
        order = orders[0]
        pos = positions[0]

        gross = sum(t.amount for t in trades)
        fee_total = sum(t.fee.total for t in trades)
        expect_cash = account.initial_capital - gross - fee_total
        expect_fee = calc_fee(Side.BUY, gross)
        print("委托:", order.status.value, "成交", order.filled_qty, "均价", order.avg_fill_price)
        print("持仓:", pos.qty_total, "可用", pos.qty_available, "成本", pos.cost_price)
        print("成交笔数:", len(trades), "费用合计:", fee_total, "（按累计额重算:", expect_fee.total, "）")
        print("账本条目:", len(ledger))
        print("资金: cash", account.cash, "frozen", account.frozen_cash, "可用", account.available_cash)

        assert order.status.value == "filled", order.status
        assert order.filled_qty == 1000
        assert pos.qty_total == 1000 and pos.qty_available == 0, "T+1 当天不可卖"
        assert account.cash == expect_cash, (account.cash, expect_cash)
        assert account.frozen_cash == 0
        assert fee_total == expect_fee.total, (fee_total, expect_fee.total)
        assert len(ledger) == 2 * len(trades)
        assert len(trades) == 2, "两档各一笔"

        account_view = await get_account(repo, market, settings)
        pos_view = await list_positions(repo, market, settings)
        print("账户视图: equity", account_view.fact["equity"], "浮盈", account_view.fact["total_pnl"])
        print("持仓视图:", pos_view.fact[0]["pnl"])

        next_morning = datetime.combine(NOW.date() + timedelta(days=1), time(9, 20), CN_TZ)
        rolled = await roll_t1(repo, calendar=None, now=next_morning, force_session=True)
        print("T+1 roll:", rolled)
        positions = await repo.list_positions(account.id)
        assert positions[0].qty_available == 1000
        assert positions[0].sellable_qty == 1000

    # 清理临时账户（顺序：子表→父表）
    async with session_scope() as session:
        rows = await session.execute(
            CapitalAccount.__table__.select().where(CapitalAccount.principal_id == PRINCIPAL)
        )
        account_ids = [r.id for r in rows]
        # 同一 principal 可能因中断重跑留下多个账户，一并清掉
        for model in (OmsTrade, OmsLedger, OmsOrder, OmsPosition, OmsRoll):
            await session.execute(delete(model).where(model.account_id.in_(account_ids)))
        await session.execute(delete(CapitalAccount).where(CapitalAccount.id.in_(account_ids)))
    print("冒烟通过，临时账户已清理")


if __name__ == "__main__":
    asyncio.run(main())
