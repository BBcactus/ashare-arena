"""trading 五档适配器：只依赖注入的 DepthPort，不回摸 marketdata 容器属性。"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.marketdata.domain.models import Depth, DepthLevel, Quote
from app.shared.kernel.errors import DataUnavailable
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter
from app.trading.infrastructure.quote_identity import (
    QuoteIdentityGuard,
    QuoteIdentityPolicy,
)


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


class _FakeQuotePort:
    def __init__(self, quote: Quote) -> None:
        self._quote = quote

    async def get_quote(self, code: str) -> Quote:
        return self._quote

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        # 批量源用返回的 code 当键，和东财 ulist / 腾讯逐行解析一致。
        return {self._quote.code: self._quote}


class _FakeAnchor:
    def __init__(self, closes: dict[str, Decimal]) -> None:
        self._closes = closes

    async def last_closes(self, codes, *, before: date) -> dict[str, Decimal]:
        return {code: close for code, close in self._closes.items() if code in set(codes)}


def _quote(code: str = "600459", *, prev_close: str = "15.55") -> Quote:
    as_of = datetime(2026, 12, 4, 9, 26, tzinfo=UTC)
    return Quote(
        code=code,
        name="贵研铂业",
        price=Decimal("15.60"),
        change_pct=Decimal("0.003"),
        prev_close=Decimal(prev_close),
        limit_up=Decimal("17.11"),
        limit_down=Decimal("14.00"),
        volume=1000,
        amount=Decimal("15600.00"),
        as_of=as_of,
        ingested_at=as_of,
        source="fake",
    )


def _guarded_adapter(
    *, quote_port: _FakeQuotePort, depth_port=None, anchor: _FakeAnchor | None = None
) -> MarketDataMarketAdapter:
    container = SimpleNamespace(quote_port=quote_port, eastmoney=None, listing=None)
    guard = QuoteIdentityGuard(
        policy=QuoteIdentityPolicy(),
        anchor=anchor or _FakeAnchor({"600459": Decimal("15.55")}),
    )
    return MarketDataMarketAdapter(  # type: ignore[arg-type]
        container, depth_port=depth_port, quote_guard=guard
    )


@pytest.mark.asyncio
async def test_quote_rejects_quote_for_another_code() -> None:
    """事故复现：请求 600459，数据源返回 600601 的行情，必须拒绝参与定价。"""
    adapter = _guarded_adapter(quote_port=_FakeQuotePort(_quote("600601", prev_close="10.00")))

    with pytest.raises(DataUnavailable) as caught:
        await adapter.quote("600459")

    assert caught.value.code == "quote.identity_mismatch"


@pytest.mark.asyncio
async def test_quote_rejects_prev_close_diverging_from_db_close() -> None:
    """身份对得上、但昨收和库内收盘差 35%（事故数字），同样拒绝。"""
    adapter = _guarded_adapter(quote_port=_FakeQuotePort(_quote(prev_close="10.00")))

    with pytest.raises(DataUnavailable) as caught:
        await adapter.quote("600459")

    assert caught.value.code == "quote.anchor_deviation"


@pytest.mark.asyncio
async def test_quotes_batch_drops_codes_outside_request() -> None:
    adapter = _guarded_adapter(quote_port=_FakeQuotePort(_quote("600601", prev_close="10.00")))

    quotes = await adapter.quotes(["600459"])

    assert quotes == {}


@pytest.mark.asyncio
async def test_book_rejects_depth_for_another_code() -> None:
    """事故里的成交价 9.99 就是另一只股票的买一：盘口身份也必须对上。"""
    adapter = _guarded_adapter(
        quote_port=_FakeQuotePort(_quote()), depth_port=_FakeDepthPort(_depth("600601"))
    )

    with pytest.raises(DataUnavailable) as caught:
        await adapter.book("600459")

    assert caught.value.code == "book.identity_mismatch"
