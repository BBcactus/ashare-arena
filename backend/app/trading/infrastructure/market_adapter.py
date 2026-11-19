"""`MarketReadPort` 的适配器：把 marketdata 的 Quote/Depth 转成 trading 的视图模型。

trading 不直接依赖 marketdata 的 domain 对象，跨领域只通过自己的端口说话。
行情缺失抛 `DataUnavailable`，由应用层转成 gap 并拒绝下单/跳过撮合。
"""
from __future__ import annotations

from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import trade_date_of
from app.shared.kernel.trading_rules import limit_prices
from app.trading.domain.models import BookLevel, BookView, QuoteView


class MarketDataMarketAdapter:
    def __init__(self, container: MarketDataContainer) -> None:
        self._container = container

    async def quote(self, code: str) -> QuoteView:
        port = self._container.quote_port or self._container.eastmoney
        if port is None:
            raise DataUnavailable("行情适配器尚未启动")
        quote = await port.get_quote(code)
        if quote.price <= 0:
            raise DataUnavailable(f"{code} 最新价为 0（停牌 / 未开盘 / 数据源异常）")
        if quote.prev_close <= 0:
            raise DataUnavailable(f"{code} 昨收缺失，无法计算涨跌停")
        # 涨跌停按项目规则重算（不信任数据源给的口径）
        limit_up, limit_down = limit_prices(quote.prev_close, code, quote.name)
        return QuoteView(
            code=quote.code,
            name=quote.name,
            price=quote.price,
            prev_close=quote.prev_close,
            limit_up=limit_up,
            limit_down=limit_down,
            as_of=quote.as_of,
            ingested_at=quote.ingested_at,
            trade_date=trade_date_of(quote.as_of),
        )

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        port = self._container.quote_port or self._container.eastmoney
        if port is None or not codes:
            return {}
        raw = await port.get_quotes(codes)
        result: dict[str, QuoteView] = {}
        for code, quote in raw.items():
            if quote.price <= 0 or quote.prev_close <= 0:
                continue
            limit_up, limit_down = limit_prices(quote.prev_close, code, quote.name)
            result[code] = QuoteView(
                code=quote.code,
                name=quote.name,
                price=quote.price,
                prev_close=quote.prev_close,
                limit_up=limit_up,
                limit_down=limit_down,
                as_of=quote.as_of,
                ingested_at=quote.ingested_at,
                trade_date=trade_date_of(quote.as_of),
            )
        return result

    async def book(self, code: str) -> BookView:
        tencent = self._container.tencent
        if tencent is None:
            raise DataUnavailable("五档适配器尚未启动")
        depth = await tencent.get_depth(code)
        bids = tuple(
            BookLevel(price=level.price, qty=level.qty)
            for level in sorted(depth.bids, key=lambda x: x.price, reverse=True)
            if level.qty > 0 and level.price > 0
        )
        asks = tuple(
            BookLevel(price=level.price, qty=level.qty)
            for level in sorted(depth.asks, key=lambda x: x.price)
            if level.qty > 0 and level.price > 0
        )
        return BookView(
            code=depth.code,
            bids=bids,
            asks=asks,
            ts=depth.ts,
            ingested_at=depth.ingested_at,
            trade_date=trade_date_of(depth.ts) if depth.ts else None,
            source=depth.source,
        )
