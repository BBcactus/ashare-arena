"""legacy 模式的固定顺序降级（P3.4）。

`SOURCE_ROUTING_MODE=legacy` 时保留 P2 之前的装配：先主源、失败按配置顺序切备源。
它与 `routed` 的 `SourceRouter` 不是同一套实现——能力级路由要读健康、冷却、回切
滞回；legacy 只做「整调用级」顺序重试，行为与 P3.4 之前的 `Fallback*` 逐字节一致，
只是类名与文件换了位置（旧 `fallback.py` 已删，避免两套降级继续并存）。

成功时 `note_source` 记下真实来源，仓储据此写 `source` 列。
"""
from __future__ import annotations

import logging

from app.marketdata.domain.models import Kline, Quote
from app.marketdata.domain.source_health import note_source
from app.shared.kernel.errors import DataUnavailable

logger = logging.getLogger(__name__)

_SOURCE_NAMES = {
    "EastmoneyAdapter": "eastmoney",
    "EastmoneyAuctionAdapter": "eastmoney",
    "TencentAdapter": "tencent",
    "TencentAuctionProcessAdapter": "tencent",
    "SinaKlineAdapter": "sina",
    "SinaSectorAdapter": "sina",
    "SinaAuctionAdapter": "sina",
    "SinaAuctionProcessAdapter": "sina",
}


def _source_name(port: object) -> str:
    return _SOURCE_NAMES.get(type(port).__name__, type(port).__name__)


class LegacyQuoteFailover:
    """`QuotePort` 组合：先东财，失败切腾讯（腾讯单请求可带 50 只）。"""

    def __init__(self, primary, secondary) -> None:
        self._primary = primary
        self._secondary = secondary

    async def get_quote(self, code: str) -> Quote:
        try:
            quote = await self._primary.get_quote(code)
        except DataUnavailable as exc:
            logger.info("主源行情失败，切备用源 %s：%s", code, exc)
        else:
            note_source(_source_name(self._primary))
            return quote
        quote = await self._secondary.get_quote(code)
        note_source(_source_name(self._secondary))
        return quote

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        try:
            quotes = await self._primary.get_quotes(codes)
        except DataUnavailable as exc:
            logger.info("主源批量行情失败，切备用源（%d 只）：%s", len(codes), exc)
        else:
            if quotes:
                note_source(_source_name(self._primary))
                return quotes
        quotes = await self._secondary.get_quotes(codes)
        note_source(_source_name(self._secondary))
        return quotes


class LegacyAuctionProcessFailover:
    """`AuctionProcessSourcePort` 组合：新浪（逐帧真值）失败切腾讯（手取整的备源）。

    与 `LegacyKlineFailover` 同构，只是方法只有一个；竞价窗口内一帧接一帧地调，
    每次都在窗口里，所以失败换源必须是整调用级、不做部分合并（两个源的帧混在一帧里
    会让 `source` 列与 `source_ts` 口径对不上）。
    """

    def __init__(self, *ports) -> None:
        if not ports:
            raise ValueError("LegacyAuctionProcessFailover 至少需要一个源")
        self._ports = ports

    async def fetch_auction_process(self, codes=None):
        errors: list[str] = []
        for port in self._ports:
            try:
                frames = await port.fetch_auction_process(codes)
            except DataUnavailable as exc:
                errors.append(f"{type(port).__name__}: {exc}")
                logger.info("竞价过程源 %s 失败：%s", type(port).__name__, exc)
                continue
            note_source(_source_name(port))
            return frames
        raise DataUnavailable("所有竞价过程源均失败：" + "；".join(errors))


class LegacyKlineFailover:
    """`KlinePort` 组合：按顺序试多个源，首个成功的接手。

    常见链路：东财（全字段）→ 腾讯（日线无成交额）→ 新浪（补北证 50 这类腾讯缺的指数）。
    """

    def __init__(self, *ports) -> None:
        if not ports:
            raise ValueError("LegacyKlineFailover 至少需要一个源")
        self._ports = ports

    async def _try(self, method: str, *args, **kwargs):
        errors: list[str] = []
        for port in self._ports:
            fn = getattr(port, method, None)
            if fn is None:
                continue
            try:
                result = await fn(*args, **kwargs)
            except DataUnavailable as exc:
                errors.append(f"{type(port).__name__}: {exc}")
                logger.info("K 线源 %s.%s 失败：%s", type(port).__name__, method, exc)
                continue
            note_source(_source_name(port))
            return result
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
                note_source(_source_name(port))
                return bars
            errors.append(f"{type(port).__name__}: 仅 {len(bars)} 根，不足以覆盖历史")
        raise DataUnavailable("所有 K 线源均失败：" + "；".join(errors))
