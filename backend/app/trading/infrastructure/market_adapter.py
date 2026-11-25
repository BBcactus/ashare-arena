"""`MarketReadPort` 的适配器：把 marketdata 的 Quote/Depth 转成 trading 的视图模型。

trading 不直接依赖 marketdata 的 domain 对象，跨领域只通过自己的端口说话。
行情缺失抛 `DataUnavailable`，由应用层转成 gap 并拒绝下单/跳过撮合。
"""
from __future__ import annotations

from app.marketdata.domain.ports import DepthPort
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.listing import ListingIndexResolver
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import trade_date_of
from app.shared.kernel.trading_rules import ListingPosition, limit_prices
from app.trading.domain.models import BookLevel, BookView, QuoteView


class MarketDataMarketAdapter:
    def __init__(
        self,
        container: MarketDataContainer,
        *,
        depth_port: DepthPort | None = None,
    ) -> None:
        self._container = container
        # 五档源由 marketdata 容器按 `marketdata_depth_source` 选好后注入；
        # trading 不自己决定从哪家取盘口，也不直接访问容器的数据源属性。
        self._depth_port = depth_port

    async def quote(self, code: str) -> QuoteView:
        port = self._container.quote_port or self._container.eastmoney
        if port is None:
            raise DataUnavailable("行情适配器尚未启动")
        quote = await port.get_quote(code)
        if quote.price <= 0:
            raise DataUnavailable(f"{code} 最新价为 0（停牌 / 未开盘 / 数据源异常）")
        if quote.prev_close <= 0:
            raise DataUnavailable(f"{code} 昨收缺失，无法计算涨跌停")
        # 涨跌停按项目规则重算（不信任数据源给的口径）；上市初期无涨跌幅时为 None
        position = await self._position(code, quote.as_of)
        limits = limit_prices(
            quote.prev_close,
            code,
            quote.name,
            listing_trade_index=position.trade_index,
            listed_date=position.listed_date,
        )
        return QuoteView(
            code=quote.code,
            name=quote.name,
            price=quote.price,
            prev_close=quote.prev_close,
            limit_up=limits.up,
            limit_down=limits.down,
            as_of=quote.as_of,
            ingested_at=quote.ingested_at,
            trade_date=trade_date_of(quote.as_of),
            volume=quote.volume,
        )

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        port = self._container.quote_port or self._container.eastmoney
        if port is None or not codes:
            return {}
        raw = await port.get_quotes(codes)
        result: dict[str, QuoteView] = {}
        resolved = [q for q in raw.values() if q.price > 0 and q.prev_close > 0]
        positions = await self._positions(resolved)
        for code, quote in raw.items():
            if quote.price <= 0 or quote.prev_close <= 0:
                continue
            position = positions.get(code, ListingPosition())
            limits = limit_prices(
                quote.prev_close,
                code,
                quote.name,
                listing_trade_index=position.trade_index,
                listed_date=position.listed_date,
            )
            result[code] = QuoteView(
                code=quote.code,
                name=quote.name,
                price=quote.price,
                prev_close=quote.prev_close,
                limit_up=limits.up,
                limit_down=limits.down,
                as_of=quote.as_of,
                ingested_at=quote.ingested_at,
                trade_date=trade_date_of(quote.as_of),
                volume=quote.volume,
            )
        return result

    # -- 上市位置（上市初期无涨跌幅） -------------------------------------

    @property
    def _listing(self) -> ListingIndexResolver | None:
        return getattr(self._container, "listing", None)

    async def _position(self, code: str, as_of) -> ListingPosition:
        listing = self._listing
        if listing is None:
            return ListingPosition()
        return await listing.position(code, trade_date_of(as_of))

    async def _positions(self, quotes) -> dict[str, ListingPosition]:
        listing = self._listing
        if listing is None or not quotes:
            return {}
        by_date: dict = {}
        for quote in quotes:
            by_date.setdefault(trade_date_of(quote.as_of), []).append(quote.code)
        out: dict[str, ListingPosition] = {}
        for trade_date, codes in by_date.items():
            out.update(await listing.positions(codes, trade_date))
        return out

    async def book(self, code: str) -> BookView:
        if self._depth_port is None:
            raise DataUnavailable("五档适配器尚未启动")
        depth = await self._depth_port.get_depth(code)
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
