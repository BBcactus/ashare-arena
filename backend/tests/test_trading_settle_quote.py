"""成交事件带行情身份：`settle_fills` 把喂给撮合的那条 quote 透传到事件（不连库）。

2026-12-04 串号事故里，成交价 9.99 是 600601 的竞价买一，但事后既没有
`quote_tick` 落库、订单事件里也没有行情身份，复盘只能靠人肉推断。这条用例钉住
`_settle` → `order_event(quote=...)` 这条链路，防止将来有人把参数丢了。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from app.core.config import Settings
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.matching import OrderMatcher
from app.trading.domain.matching import FillPlan, MatchPlan
from app.trading.domain.models import Account, MatchSummary, Order, Position, QuoteView
from app.trading.domain.ports import MarketReadPort

NOW = datetime(2026, 12, 4, 9, 26, tzinfo=CN_TZ)
ACCOUNT_ID = uuid4()


class _Repo:
    """只实现 `_settle` 用到的写口；撮合闸门/账务计算不在这里测。"""

    def __init__(self) -> None:
        self.trades: list[Any] = []
        self.ledgers: list[Any] = []
        self.events: list[Any] = []

    async def add_trade(self, trade: Any) -> None:
        self.trades.append(trade)

    async def add_ledger(self, entry: Any) -> None:
        self.ledgers.append(entry)

    async def save_account(self, account: Account) -> None:
        pass

    async def save_position(self, position: Position) -> None:
        pass

    async def save_order(self, order: Order) -> None:
        pass

    async def emit(self, event: Any) -> None:
        self.events.append(event)

    async def get_trigger_by_child_order(self, order_id: int) -> None:
        return None


def _matcher() -> OrderMatcher:
    @asynccontextmanager
    async def scope():
        yield _Repo()

    return OrderMatcher(
        scope,
        cast(MarketReadPort, None),
        Settings(protection_enabled=False),
        task_enabled=False,
    )


def _quote() -> QuoteView:
    return QuoteView(
        code="600459",
        name="贵研铂业",
        price=Decimal("9.99"),
        prev_close=Decimal("15.55"),
        limit_up=Decimal("17.11"),
        limit_down=Decimal("14.00"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=NOW.date(),
        volume=1_000_000,
        source="tencent",
    )


async def test_settle_passes_quote_into_filled_event() -> None:
    repo = _Repo()
    order = Order(
        account_id=ACCOUNT_ID,
        code="600459",
        side=Side.BUY,
        price=Decimal("9.99"),
        qty=100,
        id=7,
    )
    account = Account(id=1, principal_id=uuid4(), cash=Decimal("100000.00"))
    position = Position(account_id=ACCOUNT_ID, code="600459")
    plan = MatchPlan(fills=(FillPlan(price=Decimal("9.99"), qty=100, amount=Decimal("999.00"), fee=None, level=1),))  # type: ignore[arg-type]

    await OrderMatcher.settle_fills(
        repo=cast(Any, repo),
        order=order,
        account=account,
        position=position,
        plan=plan,
        quote=_quote(),
        now=NOW,
        summary=MatchSummary(),
        protection_enabled=False,
    )

    assert len(repo.events) == 1
    event = repo.events[0]
    assert event.type == "trading.order_filled"
    assert event.payload["quote"] == {
        "code": "600459",
        "source": "tencent",
        "as_of": NOW.isoformat(),
        "price": "9.99",
        "prev_close": "15.55",
    }
