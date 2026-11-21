"""watch 行情适配器：把 marketdata 的 `QuotePort` 接到 agent 域的 `WatchQuotePort`。

跨领域转换只在这一层发生：agent 领域不依赖 marketdata 的模型，评估规则保持纯净。
"""
from __future__ import annotations

from app.agent.domain.watch import WatchQuote
from app.marketdata.domain.models import Quote
from app.marketdata.domain.ports import QuotePort


class MarketWatchQuoteAdapter:
    """实时行情端口 → watch 领域 DTO。"""

    def __init__(self, quotes: QuotePort) -> None:
        self._quotes = quotes

    async def get_quotes(self, codes: list[str]) -> dict[str, WatchQuote]:
        raw = await self._quotes.get_quotes(codes)
        return {code: _to_watch_quote(quote) for code, quote in raw.items()}


def _to_watch_quote(quote: Quote) -> WatchQuote:
    return WatchQuote(
        code=quote.code,
        name=quote.name,
        price=quote.price,
        change_pct=quote.change_pct,
        limit_up=quote.limit_up,
        limit_down=quote.limit_down,
        as_of=quote.as_of,
    )
