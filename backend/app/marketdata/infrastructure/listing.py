"""上市日 → 「上市第 N 个交易日」，以及按上市位置重算涨跌停价的行情包装。

为什么需要这一层（item 190）：北交所上市首日、科创板/创业板与主板注册制新股前 5 个
交易日**没有涨跌幅限制**。`limit_prices` 是纯函数，只看代码和名称，不知道上市日期；
把上市位置算出来再传进去，纯函数才能保持「不读外部状态」。

上市日来源（按可靠性排序，实测见 `docs/trading-rules-reference.md`）：
1. `securities.listed_date` —— 主来源。5927 只里 5925 只有值；但最新上市的三只
   （920067 / 920309 / 688827）为空，因为仓库没有新股主数据写入路径。
2. `kline_daily` 最早一根日线 —— 兜底。全历史回补口径下 5908/5925 只等于上市日，
   13 只老股晚 1~1389 天（采集晚），新股若采集晚几天会把第 N+1 天当首日。
3. 东财 F10 `CompanySurvey.LISTING_DATE` —— 最后兜底，只在 1、2 都缺失时回源
   （新股上市首日盘中库里还没有日线）。失败就不放开涨跌幅。

**铁律**：三条都拿不到时返回空 `ListingPosition`，调用方退回板块比例。
「未知」绝不能被当成「上市首日」。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from typing import Any

from app.marketdata.domain.models import Quote
from app.marketdata.domain.ports import (
    ListingDatePort,
    QuotePort,
    TradingCalendarPort,
)
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.time import trade_date_of
from app.shared.kernel.trading_rules import (
    ListingPosition,
    limit_prices,
    normalize_code,
)

logger = logging.getLogger(__name__)

# 上市日缓存有效期：新股每天都有，30 分钟足够；真正的兜底靠上游短缓存。
LISTING_CACHE_TTL_SECONDS = 1800.0


class ListingIndexResolver:
    """把「代码 + 交易日」解析成上市位置（上市第 N 个交易日 + 上市日）。

    - `securities.listed_date` / `kline_daily` 最早日 / 上游 F10 三级兜底；
    - 日历不可用时整批返回空位置（调用方按有涨跌幅处理），不抛异常；
    - 进程内缓存：上市日按批缓存 TTL，上游兜底结果永久缓存（上市日不变）。
    """

    def __init__(
        self,
        repo_scope: Callable[[], Any],
        calendar: TradingCalendarPort,
        *,
        source: ListingDatePort | None = None,
        ttl_seconds: float = LISTING_CACHE_TTL_SECONDS,
    ) -> None:
        self._repo_scope = repo_scope
        self._calendar = calendar
        self._source = source
        self._ttl = ttl_seconds
        self._listed: dict[str, date | None] = {}
        self._loaded_at: float | None = None
        self._upstream: dict[str, date] = {}
        # 已查过但没查到的代码：避免每次取行情都重新查库 / 打上游（退市代码会一直空）
        self._kline_checked: set[str] = set()
        self._upstream_tried: set[str] = set()
        self._lock = asyncio.Lock()

    async def position(self, code: str, trade_date: date) -> ListingPosition:
        return (await self.positions([code], trade_date)).get(
            normalize_code(code), ListingPosition()
        )

    async def positions(
        self, codes: Sequence[str], trade_date: date
    ) -> dict[str, ListingPosition]:
        wanted = sorted({normalize_code(code) for code in codes if code})
        if not wanted:
            return {}
        listed = await self._listed_dates(wanted)
        try:
            calendar: TradingCalendar | None = await self._calendar.get_calendar()
        except Exception as exc:  # noqa: BLE001 — 日历不可用：整批按「未知」处理
            logger.warning("上市位置解析失败（交易日历不可用），按有涨跌幅处理: %s", exc)
            calendar = None
        out: dict[str, ListingPosition] = {}
        for code in wanted:
            listed_date = listed.get(code)
            index = (
                calendar.trade_index_since(listed_date, trade_date)
                if calendar is not None and listed_date is not None
                else None
            )
            out[code] = ListingPosition(trade_index=index, listed_date=listed_date)
        return out

    # -- 上市日三级来源 -----------------------------------------------------

    async def _listed_dates(self, codes: Sequence[str]) -> dict[str, date | None]:
        await self._ensure_loaded()
        missing = [
            code for code in codes
            if self._listed.get(code) is None and code not in self._kline_checked
        ]
        if missing:
            await self._fill_from_kline(missing)
        still_missing = [
            code for code in codes
            if self._listed.get(code) is None and code not in self._upstream_tried
        ]
        for code in still_missing:
            self._listed[code] = await self._from_upstream(code)
        return {code: self._listed.get(code) for code in codes}

    async def _ensure_loaded(self) -> None:
        if self._loaded_at is not None and time.monotonic() - self._loaded_at <= self._ttl:
            return
        async with self._lock:
            if self._loaded_at is not None and time.monotonic() - self._loaded_at <= self._ttl:
                return
            try:
                async with self._repo_scope() as repo:
                    found = await repo.all_listed_dates()
            except Exception as exc:  # noqa: BLE001 — 读库失败：交给调用方按未知处理
                logger.warning("读取 securities.listed_date 失败: %s", exc)
                return
            for code, listed in found.items():
                # 上游兜底拿到的日期更新，不要被库里的空值覆盖
                if self._listed.get(code) is None:
                    self._listed[code] = listed
            self._loaded_at = time.monotonic()

    async def _fill_from_kline(self, codes: Sequence[str]) -> None:
        try:
            async with self._repo_scope() as repo:
                earliest = await repo.earliest_kline_dates(codes)
        except Exception as exc:  # noqa: BLE001 — 兜底失败：继续走上游或未知
            logger.warning("读取 kline_daily 最早日失败: %s", exc)
            return
        for code, first_date in earliest.items():
            if self._listed.get(code) is None:
                self._listed[code] = first_date
        for code in codes:
            self._kline_checked.add(code)

    async def _from_upstream(self, code: str) -> date | None:
        self._upstream_tried.add(code)
        if self._source is None:
            return None
        cached = self._upstream.get(code)
        if cached is not None:
            return cached
        try:
            listed = await self._source.get_listing_date(code)
        except Exception as exc:  # noqa: BLE001 — 上游失败：不猜，保持未知
            logger.warning("上游上市日不可用 code=%s err=%s", code, exc)
            return None
        if listed is not None:
            self._upstream[code] = listed
            logger.info("上市日来自上游 F10 code=%s listed_date=%s", code, listed)
        return listed


class ListingAwareQuotePort:
    """把行情端口包一层：按上市位置重算涨跌停价，无涨跌幅时置 `None`。

    包在统一入口（`container.quote_port`）上，一次覆盖 agent 工具、监控评估和交易
    适配器。上游解析器自己算的涨跌停价（不知道上市日）会被这里覆盖；拿不到上市日时
    重算结果与原来完全一致（板块比例），所以普通股票的行为一字未变。
    """

    def __init__(self, inner: QuotePort, listing: ListingIndexResolver) -> None:
        self._inner = inner
        self._listing = listing

    async def get_quote(self, code: str) -> Quote:
        return await self._apply(await self._inner.get_quote(code))

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        quotes = await self._inner.get_quotes(codes)
        return await self._apply_all(quotes)

    async def _apply_all(self, quotes: dict[str, Quote]) -> dict[str, Quote]:
        by_date: dict[date, list[str]] = {}
        for quote in quotes.values():
            by_date.setdefault(trade_date_of(quote.as_of), []).append(quote.code)
        positions: dict[tuple[date, str], ListingPosition] = {}
        for trade_date, codes in by_date.items():
            found = await self._listing.positions(codes, trade_date)
            for code, position in found.items():
                positions[(trade_date, normalize_code(code))] = position
        out: dict[str, Quote] = {}
        for key, quote in quotes.items():
            position = positions.get((trade_date_of(quote.as_of), normalize_code(quote.code)))
            out[key] = _apply(quote, position or ListingPosition())
        return out

    async def _apply(self, quote: Quote) -> Quote:
        position = await self._listing.position(quote.code, trade_date_of(quote.as_of))
        return _apply(quote, position)


def _apply(quote: Quote, position: ListingPosition) -> Quote:
    if quote.prev_close <= 0:
        return quote
    limits = limit_prices(
        quote.prev_close,
        quote.code,
        quote.name,
        listing_trade_index=position.trade_index,
        listed_date=position.listed_date,
    )
    if limits.up == quote.limit_up and limits.down == quote.limit_down:
        return quote
    return replace(quote, limit_up=limits.up, limit_down=limits.down)
