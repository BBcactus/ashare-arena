"""源级兜底：主源（东财）不可用时自动切备源（腾讯/新浪）。

只做「整调用级」降级，不做字段级拼接：一旦备用源接手，结果的 `source`
字段会标明真实来源，上层据此判断口径可信度。
"""
from __future__ import annotations

import logging

from app.marketdata.domain.models import Quote
from app.shared.kernel.errors import DataUnavailable

logger = logging.getLogger(__name__)


class FallbackQuotePort:
    """`QuotePort` 组合：先东财，失败切腾讯（腾讯单请求可带 50 只）。"""

    def __init__(self, primary, secondary) -> None:
        self._primary = primary
        self._secondary = secondary

    async def get_quote(self, code: str) -> Quote:
        try:
            return await self._primary.get_quote(code)
        except DataUnavailable as exc:
            logger.info("主源行情失败，切备用源 %s：%s", code, exc)
        return await self._secondary.get_quote(code)

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        try:
            quotes = await self._primary.get_quotes(codes)
        except DataUnavailable as exc:
            logger.info("主源批量行情失败，切备用源（%d 只）：%s", len(codes), exc)
            return await self._secondary.get_quotes(codes)
        if not quotes:
            return await self._secondary.get_quotes(codes)
        return quotes
