"""盘中回放的只读数据适配器（analysis 域 infrastructure）。

跨域只读：按项目约定用 `table()` 投影读 `kline_daily` / `securities` / `quote_tick` /
`quote_book` / `kline_minute` / `playbook`，不 import marketdata / strategy 的 ORM。
- 帧来自 `quote_tick`（3 秒价量）与 `quote_book`（五档盘口），按 `(code, ts)` 合并；
- 某个票-日**完全没有** tick 帧时（`minute_fallback=True`），回退 `kline_minute`
  的 5 分钟线（`price=close`、无盘口、无累计量）并标 `source="kline_minute"`，
  不伪造五档——没有盘口就撮合不了，引擎会显式记 `book.missing` gap；
- 前收来自 `kline_daily` 中该日之前最近一个交易日的收盘价（停牌日自然回溯到
  最后成交收盘价，符合「前收=前一交易日收盘」口径）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Integer,
    Numeric,
    Text,
    column,
    select,
    table,
    true,
    values,
)

from app.analysis.application.run_intraday_replay import IntradayReplayMarketPort
from app.analysis.domain.intraday_replay import (
    ReplayDay,
    ReplayFrame,
    ReplayInstrument,
)
from app.shared.kernel.time import CN_TZ, trade_date_of
from app.trading.domain.models import BookLevel, BookView

_ID = Integer
_PRICE = Numeric(12, 4)
_RATIO = Numeric(10, 4)
_TZ = DateTime(timezone=True)

_KLINE_DAILY = table(
    "kline_daily",
    column("code", Text),
    column("trade_date", Date),
    column("close", _PRICE),
)
_SECURITIES = table(
    "securities",
    column("code", Text),
    column("name", Text),
    column("is_st", Boolean),
    column("listed_date", Date),
)
_QUOTE_TICK = table(
    "quote_tick",
    column("code", Text),
    column("ts", _TZ),
    column("price", _PRICE),
    column("change_pct", _RATIO),
    column("volume", _ID),
    column("etl_error", Text),
    column("source", Text),
    column("ingested_at", _TZ),
)
_QUOTE_BOOK_COLS: dict[str, Any] = {}
for _i in range(1, 6):
    _QUOTE_BOOK_COLS[f"ask{_i}_price"] = column(f"ask{_i}_price", _PRICE)
    _QUOTE_BOOK_COLS[f"ask{_i}_vol"] = column(f"ask{_i}_vol", _ID)
    _QUOTE_BOOK_COLS[f"bid{_i}_price"] = column(f"bid{_i}_price", _PRICE)
    _QUOTE_BOOK_COLS[f"bid{_i}_vol"] = column(f"bid{_i}_vol", _ID)
_QUOTE_BOOK = table(
    "quote_book",
    column("code", Text),
    column("ts", _TZ),
    column("source", Text),
    column("ingested_at", _TZ),
    *_QUOTE_BOOK_COLS.values(),
)
_KLINE_MINUTE = table(
    "kline_minute",
    column("code", Text),
    column("bar_time", _TZ),
    column("klt", Integer),
    column("trade_date", Date),
    column("close", _PRICE),
    column("volume", _ID),
    column("source", Text),
    column("ingested_at", _TZ),
)
_PLAYBOOK = table(
    "playbook",
    column("key", Text),
    column("template", JSON),
    column("status", Text),
    column("version", Integer),
)

_SESSION_START = time(9, 0)
_SESSION_END = time(15, 10)


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _to_cn(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ)
    return value.astimezone(CN_TZ)


def _build_book(row: Any, trade_date: date) -> BookView | None:
    """把 `quote_book` 行转成 `BookView`；两侧都没有有效档位时返回 None（视为无盘口）。"""
    asks: list[BookLevel] = []
    bids: list[BookLevel] = []
    for i in range(1, 6):
        ask_price = _dec(getattr(row, f"ask{i}_price", None))
        ask_qty = getattr(row, f"ask{i}_vol", None)
        if ask_price is not None and ask_price > 0 and ask_qty:
            asks.append(BookLevel(price=ask_price, qty=int(ask_qty)))
        bid_price = _dec(getattr(row, f"bid{i}_price", None))
        bid_qty = getattr(row, f"bid{i}_vol", None)
        if bid_price is not None and bid_price > 0 and bid_qty:
            bids.append(BookLevel(price=bid_price, qty=int(bid_qty)))
    if not asks and not bids:
        return None
    asks.sort(key=lambda level: level.price)
    bids.sort(key=lambda level: level.price, reverse=True)
    ts = _to_cn(row.ts)
    ingested = _to_cn(row.ingested_at) if row.ingested_at is not None else None
    raw_source = getattr(row, "source", None) or "quote_book"
    return BookView(
        code=str(row.code),
        bids=tuple(bids),
        asks=tuple(asks),
        ts=ts,
        ingested_at=ingested,
        trade_date=trade_date_of(ts) if trade_date is None else trade_date,
        source=str(raw_source),
    )


class SqlIntradayReplayMarket(IntradayReplayMarketPort):
    """SQL 只读实现：按交易日装载回放帧、前收、证券信息与打法模板。"""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def list_trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        rows = (
            (
                await self._session.execute(
                    select(_KLINE_DAILY.c.trade_date)
                    .distinct()
                    .where(
                        _KLINE_DAILY.c.trade_date >= start_date,
                        _KLINE_DAILY.c.trade_date <= end_date,
                    )
                    .order_by(_KLINE_DAILY.c.trade_date)
                )
            )
            .scalars()
            .all()
        )
        return tuple(rows)

    async def load_day(
        self,
        trade_date: date,
        codes: Sequence[str],
        *,
        minute_fallback: bool = True,
    ) -> ReplayDay:
        codes = tuple(dict.fromkeys(str(c) for c in codes))
        if not codes:
            return ReplayDay(trade_date=trade_date, prev_closes={}, frames=(), instruments={})

        prev_closes, instruments = await self._load_context(trade_date, codes)
        frames = await self._load_tick_frames(trade_date, codes)
        ticked = {f.code for f in frames}
        missing = tuple(c for c in codes if c not in ticked)
        if minute_fallback and missing:
            frames = (*frames, *await self._load_minute_frames(trade_date, missing))
        frames = tuple(sorted(frames, key=lambda f: (f.ts, f.code)))
        return ReplayDay(
            trade_date=trade_date,
            prev_closes=prev_closes,
            frames=frames,
            instruments=instruments,
        )

    async def load_playbook_template(self, key: str) -> Mapping[str, Any] | None:
        row = (
            await self._session.execute(
                select(_PLAYBOOK.c.template)
                .where(_PLAYBOOK.c.key == key, _PLAYBOOK.c.status == "active")
                .order_by(_PLAYBOOK.c.version.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        template = row[0]
        return template if isinstance(template, Mapping) else None

    # ------------------------------------------------------------------
    async def _load_context(
        self, trade_date: date, codes: tuple[str, ...]
    ) -> tuple[dict[str, Decimal], dict[str, ReplayInstrument]]:
        prev_closes: dict[str, Decimal] = {}
        # 前收 = 该日之前最近一个交易日（含更早）的收盘价：不设回溯窗口，长停牌也自然回溯到
        # 最后一个成交日。按代码 LATERAL 取 `ORDER BY trade_date DESC LIMIT 1`：
        # 每个代码一次 `kline_daily` 主键 (code, trade_date) 的反向索引扫描（Index Scan
        # Backward + Limit 1），代价与停牌时长无关，也不扫 `trade_date` 区间。
        requested = values(column("code", Text), name="requested_codes").data(
            [(code,) for code in codes]
        ).alias("requested")
        last_close = (
            select(_KLINE_DAILY.c.close)
            .where(
                _KLINE_DAILY.c.code == requested.c.code,
                _KLINE_DAILY.c.trade_date < trade_date,
            )
            .order_by(_KLINE_DAILY.c.trade_date.desc())
            .limit(1)
            .lateral("last_close")
        )
        rows = (
            await self._session.execute(
                select(requested.c.code, last_close.c.close).select_from(
                    requested.join(last_close, true())
                )
            )
        ).all()
        for row in rows:
            close = _dec(row.close)
            if close is not None and close > 0:
                prev_closes[str(row.code)] = close

        instruments: dict[str, ReplayInstrument] = {}
        sec_rows = (
            await self._session.execute(
                select(
                    _SECURITIES.c.code,
                    _SECURITIES.c.name,
                    _SECURITIES.c.is_st,
                    _SECURITIES.c.listed_date,
                ).where(_SECURITIES.c.code.in_(codes))
            )
        ).all()
        for row in sec_rows:
            instruments[str(row.code)] = ReplayInstrument(
                code=str(row.code),
                name=str(row.name or ""),
                is_st=bool(row.is_st) if row.is_st is not None else False,
                listed_date=row.listed_date,
            )
        return prev_closes, instruments

    async def _load_tick_frames(self, trade_date: date, codes: tuple[str, ...]) -> list[ReplayFrame]:
        win_start = datetime.combine(trade_date, _SESSION_START, tzinfo=CN_TZ)
        win_end = datetime.combine(trade_date, _SESSION_END, tzinfo=CN_TZ)

        tick_rows = (
            await self._session.execute(
                select(
                    _QUOTE_TICK.c.code,
                    _QUOTE_TICK.c.ts,
                    _QUOTE_TICK.c.price,
                    _QUOTE_TICK.c.change_pct,
                    _QUOTE_TICK.c.volume,
                    _QUOTE_TICK.c.source,
                    _QUOTE_TICK.c.ingested_at,
                )
                .where(
                    _QUOTE_TICK.c.code.in_(codes),
                    _QUOTE_TICK.c.ts >= win_start,
                    _QUOTE_TICK.c.ts < win_end,
                )
                .order_by(_QUOTE_TICK.c.code, _QUOTE_TICK.c.ts)
            )
        ).all()
        book_rows = (
            await self._session.execute(
                select(
                    _QUOTE_BOOK.c.code,
                    _QUOTE_BOOK.c.ts,
                    _QUOTE_BOOK.c.source,
                    _QUOTE_BOOK.c.ingested_at,
                    *_QUOTE_BOOK_COLS.values(),
                )
                .where(
                    _QUOTE_BOOK.c.code.in_(codes),
                    _QUOTE_BOOK.c.ts >= win_start,
                    _QUOTE_BOOK.c.ts < win_end,
                )
                .order_by(_QUOTE_BOOK.c.code, _QUOTE_BOOK.c.ts)
            )
        ).all()

        ticks: dict[tuple[str, datetime], Any] = {}
        for row in tick_rows:
            ticks[(str(row.code), _to_cn(row.ts))] = row
        books: dict[tuple[str, datetime], BookView] = {}
        for row in book_rows:
            ts = _to_cn(row.ts)
            view = _build_book(row, trade_date)
            if view is not None:
                books[(str(row.code), ts)] = view

        frames: list[ReplayFrame] = []
        for key in sorted(set(ticks) | set(books), key=lambda k: (k[1], k[0])):
            code, ts = key
            tick = ticks.get(key)
            book = books.get(key)
            if tick is not None:
                price = _dec(tick.price)
                if price is not None and price <= 0:
                    price = None
                change_pct = (
                    float(tick.change_pct) if tick.change_pct is not None else None
                )
                volume = int(tick.volume) if tick.volume is not None else None
                ingested = _to_cn(tick.ingested_at) if tick.ingested_at is not None else None
                raw_source = str(tick.source or "quote_tick")
            else:
                price = None
                change_pct = None
                volume = None
                ingested = book.ingested_at if book is not None else None
                raw_source = "quote_tick"
            if book is not None:
                raw_source = f"{raw_source}+quote_book" if tick is not None else "quote_book"
                if ingested is None:
                    ingested = book.ingested_at
            elif tick is None:
                continue
            frames.append(
                ReplayFrame(
                    code=code,
                    ts=ts,
                    price=price,
                    volume=volume,
                    change_pct=change_pct,
                    book=book,
                    source=raw_source,
                    ingested_at=ingested,
                    trade_date=trade_date,
                )
            )
        return frames

    async def _load_minute_frames(
        self, trade_date: date, codes: tuple[str, ...]
    ) -> list[ReplayFrame]:
        rows = (
            await self._session.execute(
                select(
                    _KLINE_MINUTE.c.code,
                    _KLINE_MINUTE.c.bar_time,
                    _KLINE_MINUTE.c.close,
                    _KLINE_MINUTE.c.source,
                    _KLINE_MINUTE.c.ingested_at,
                )
                .where(
                    _KLINE_MINUTE.c.code.in_(codes),
                    _KLINE_MINUTE.c.trade_date == trade_date,
                    _KLINE_MINUTE.c.klt == 5,
                )
                .order_by(_KLINE_MINUTE.c.code, _KLINE_MINUTE.c.bar_time)
            )
        ).all()
        frames: list[ReplayFrame] = []
        for row in rows:
            close = _dec(row.close)
            if close is None or close <= 0:
                continue
            ts = _to_cn(row.bar_time)
            if trade_date_of(ts) != trade_date:
                continue
            ingested = _to_cn(row.ingested_at) if row.ingested_at is not None else None
            frames.append(
                ReplayFrame(
                    code=str(row.code),
                    ts=ts,
                    price=close,
                    volume=None,  # 分钟线的量是 bar 量不是累计量，不喂给贴板排队
                    change_pct=None,
                    book=None,
                    source="kline_minute",
                    ingested_at=ingested,
                    trade_date=trade_date,
                )
            )
        return frames
