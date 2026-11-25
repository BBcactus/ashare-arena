"""trading 五档适配器：只依赖注入的 DepthPort，不回摸 marketdata 容器属性。"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.marketdata.domain.models import Depth, DepthLevel
from app.shared.kernel.errors import DataUnavailable
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter


class _FakeDepthPort:
    def __init__(self, depth: Depth) -> None:
        self._depth = depth
        self.calls: list[str] = []

    async def get_depth(self, code: str) -> Depth:
        self.calls.append(code)
        return self._depth


def _depth(code: str = "600000") -> Depth:
    ts = datetime(2026, 11, 25, 2, 0, tzinfo=UTC)
    return Depth(
        code=code,
        bids=(
            DepthLevel(price=Decimal("9.99"), qty=300),
            DepthLevel(price=Decimal("10.01"), qty=200),
            DepthLevel(price=Decimal("10.00"), qty=0),  # 无量的档不参与撮合
        ),
        asks=(
            DepthLevel(price=Decimal("10.03"), qty=400),
            DepthLevel(price=Decimal("10.02"), qty=100),
        ),
        ts=ts,
        ingested_at=ts,
        source="fake",
    )


@pytest.mark.asyncio
async def test_book_raises_when_depth_port_missing() -> None:
    """容器没起来 / 源没装配时保持原错误语义，不静默返回空盘口。"""
    adapter = MarketDataMarketAdapter(object(), depth_port=None)  # type: ignore[arg-type]
    with pytest.raises(DataUnavailable, match="五档适配器尚未启动"):
        await adapter.book("600000")


@pytest.mark.asyncio
async def test_book_uses_injected_depth_port() -> None:
    port = _FakeDepthPort(_depth())
    adapter = MarketDataMarketAdapter(object(), depth_port=port)  # type: ignore[arg-type]

    book = await adapter.book("600000")

    assert port.calls == ["600000"]
    # bids 由高到低、asks 由低到高；qty=0 的档被过滤
    assert [level.price for level in book.bids] == [
        Decimal("10.01"),
        Decimal("9.99"),
    ]
    assert [level.price for level in book.asks] == [
        Decimal("10.02"),
        Decimal("10.03"),
    ]
    assert book.trade_date == date(2026, 11, 25)
    assert book.source == "fake"
