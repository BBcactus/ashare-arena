"""集合竞价每日采集用例：09:25 定开盘价后抓一次全市场竞价撮合结果 → `auction_daily`。

口径（见 `docs/collection-schedule.md`）：
- **只在「交易日 + 09:25–09:31」窗口采**：09:30 一开盘，最新价就混入连续竞价，
  抓晚了数据就不纯；宁可当天缺数据，也不要把开盘后的价格当竞价写进去。
- **幂等**：按 `(code, trade_date)` 落库；同一窗口重复跑只在价格/量额变化时更新。
- **缺数据写 gap 不崩**：单页失败在适配器里跳过，整轮失败记 gap 等下一轮；
  节假日 / 窗口外直接 skipped，不伪造数据。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING

from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.volume_unit import is_volume_unit_suspect, volume_unit_gap
from app.shared.kernel.time import now_cn, to_beijing_iso, to_cn, trade_date_of
from app.shared.kernel.trading_rules import ListingPosition, limit_prices, normalize_code

if TYPE_CHECKING:
    from app.marketdata.domain.models import AuctionTick
    from app.marketdata.domain.ports import (
        AuctionRepositoryPort,
        AuctionSourcePort,
        ListingIndexPort,
        TradingCalendarPort,
    )

logger = logging.getLogger(__name__)

# 09:25 定开盘价；09:30 后混入连续竞价，留 1 分钟容错
AUCTION_WINDOW_START = time(9, 25)
AUCTION_WINDOW_END = time(9, 31)


@dataclass(frozen=True, slots=True)
class AuctionCollectResult:
    """一轮竞价采集的结果（可直接 to_payload 落日志/接口）。"""

    ran: bool
    skipped: str | None
    trade_date: date | None
    fetched: int
    written: int
    gaps: tuple[str, ...]
    as_of: datetime

    def to_payload(self) -> dict:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "trade_date": None if self.trade_date is None else self.trade_date.isoformat(),
            "fetched": self.fetched,
            "written": self.written,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
        }


class CollectAuction:
    """集合竞价每日快照用例（交易日 09:25 触发）。"""

    def __init__(
        self,
        source: AuctionSourcePort | None,
        repository: AuctionRepositoryPort,
        *,
        calendar: TradingCalendarPort | None = None,
        listing: ListingIndexPort | None = None,
    ) -> None:
        self._source = source
        self._repository = repository
        self._calendar = calendar
        self._listing = listing

    async def execute(
        self, *, now: datetime | None = None, force: bool = False
    ) -> AuctionCollectResult:
        as_of = now or now_cn()
        trade_date = trade_date_of(as_of)
        gaps: list[str] = []

        if not force:
            if not AUCTION_WINDOW_START <= to_cn(as_of).time() < AUCTION_WINDOW_END:
                return self._skipped("outside_auction_window", as_of, trade_date, gaps)
            if not await self._is_trading_day(as_of, gaps):
                return self._skipped("non_trading_day", as_of, trade_date, gaps)

        if self._source is None:
            return self._skipped("source_unavailable", as_of, trade_date, gaps)

        try:
            rows = await self._source.fetch_auction()
        except Exception as exc:  # noqa: BLE001 — 单源失败降级为 gap，不把定时任务打挂
            logger.warning("集合竞价采集失败: %s: %s", type(exc).__name__, exc)
            gaps.append(f"auction:fetch_failed:{type(exc).__name__}")
            return self._skipped("fetch_failed", as_of, trade_date, gaps)

        valid: list[AuctionTick] = []
        seen: set[str] = set()
        suspect = 0
        for row in rows:
            if row.code in seen or row.auction_price <= 0:
                continue
            seen.add(row.code)
            if is_volume_unit_suspect(
                row.auction_volume, row.auction_price, row.auction_amount
            ):
                # 单位明显不对（按手入库那类）：价格/金额照常留，**量置空**不猜，
                # 空值在库里是 NULL（不是 0），最后按 gap 报出来
                suspect += 1
                row = replace(row, auction_volume=None)
            valid.append(row)
        if suspect:
            gaps.append(
                volume_unit_gap(suspect, "auction_daily", len(rows), action="量已置空")
            )
        if not valid:
            return self._skipped("empty", as_of, trade_date, gaps)

        valid = await self._apply_listing_limits(valid, trade_date)

        written = await self._repository.upsert_auction(
            valid,
            trade_date=trade_date,
            captured_at=as_of,
            ingested_at=as_of,
            source=current_source(),
        )
        return AuctionCollectResult(
            ran=True,
            skipped=None,
            trade_date=trade_date,
            fetched=len(rows),
            written=written,
            gaps=tuple(gaps),
            as_of=as_of,
        )

    async def _apply_listing_limits(
        self, rows: list[AuctionTick], trade_date: date
    ) -> list[AuctionTick]:
        """按上市位置重算涨跌停价：上市初期无涨跌幅的标的一律 `limit_up=None`。

        解析器（`parse_auction_row`）拿不到上市日，只能按板块比例算；这里用上市日
        覆盖。解析器算的普通股票结果与这里完全一致，所以老股一行都不会变。
        """
        if self._listing is None:
            return rows
        positions = await self._listing.positions([row.code for row in rows], trade_date)
        out: list[AuctionTick] = []
        for row in rows:
            position = positions.get(normalize_code(row.code), ListingPosition())
            if row.prev_close is None or row.prev_close <= 0:
                out.append(row)
                continue
            limits = limit_prices(
                row.prev_close,
                row.code,
                row.name,
                listing_trade_index=position.trade_index,
                listed_date=position.listed_date,
            )
            out.append(
                replace(
                    row,
                    limit_up=limits.up,
                    is_limit=bool(
                        limits.up is not None and row.auction_price >= limits.up - Decimal("0.005")
                    ),
                )
            )
        return out

    async def _is_trading_day(self, as_of: datetime, gaps: list[str]) -> bool:
        if self._calendar is None:
            return True
        try:
            calendar = await self._calendar.get_calendar()
            return calendar.is_trading_day(trade_date_of(as_of))
        except Exception as exc:  # noqa: BLE001 — 日历不可用时与调度器同口径：按交易日处理
            logger.warning("集合竞价交易日历不可用，按交易日处理: %s", exc)
            gaps.append("auction:calendar_unavailable")
            return True

    @staticmethod
    def _skipped(
        reason: str, as_of: datetime, trade_date: date, gaps: list[str]
    ) -> AuctionCollectResult:
        return AuctionCollectResult(
            ran=False,
            skipped=reason,
            trade_date=trade_date,
            fetched=0,
            written=0,
            gaps=tuple(gaps),
            as_of=as_of,
        )
