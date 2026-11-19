"""源级兜底：主源（东财）不可用时自动切备源（腾讯/新浪）。

只做「整调用级」降级，不做字段级拼接：一旦备用源接手，结果的 `source`
字段会标明真实来源，上层据此判断口径可信度。
"""
from __future__ import annotations

import logging

from app.marketdata.domain.models import Kline, Quote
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


class FallbackKlinePort:
    """`KlinePort` 组合：按顺序试多个源，首个成功的接手。

    常见链路：东财（全字段）→ 腾讯（日线无成交额）→ 新浪（补北证 50 这类腾讯缺的指数）。
    """

    def __init__(self, *ports) -> None:
        if not ports:
            raise ValueError("FallbackKlinePort 至少需要一个源")
        self._ports = ports

    async def _try(self, method: str, *args, **kwargs):
        errors: list[str] = []
        for port in self._ports:
            fn = getattr(port, method, None)
            if fn is None:
                continue
            try:
                return await fn(*args, **kwargs)
            except DataUnavailable as exc:
                errors.append(f"{type(port).__name__}: {exc}")
                logger.info("K 线源 %s.%s 失败：%s", type(port).__name__, method, exc)
        raise DataUnavailable("所有 K 线源均失败：" + "；".join(errors))

    async def get_kline_daily(
        self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"
    ) -> list[Kline]:
        return await self._try("get_kline_daily", code, count=count, adjust=adjust, period=period)

    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Kline]:
        return await self._try("get_index_kline", index, count=count, adjust=adjust, period=period)

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list[Kline]:
        """全历史请求：某个源只给出一两根（如腾讯的北证 50）时视为不可用，继续找下一个源。"""
        errors: list[str] = []
        for port in self._ports:
            fn = getattr(port, "get_index_kline_all", None)
            if fn is None:
                continue
            try:
                bars = await fn(index, adjust=adjust)
            except DataUnavailable as exc:
                errors.append(f"{type(port).__name__}: {exc}")
                continue
            if len(bars) >= 100:
                return bars
            errors.append(f"{type(port).__name__}: 仅 {len(bars)} 根，不足以覆盖历史")
        raise DataUnavailable("所有 K 线源均失败：" + "；".join(errors))
