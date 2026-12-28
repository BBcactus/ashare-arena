"""选股回测的读适配器（analysis 域 infrastructure）。

`SqlScreenMarket` 的单日 `load()` 实测 1.8–3.1s（重查全市场 + 可选表），逐日调用
做 60 日回测要 2–3 分钟。这里按「块」（`BacktestChunkRequest.signal_dates`，应用层
按 `SIGNAL_CHUNK_DAYS` 切）一次 SQL 批量取齐整块的：

- 回看窗口日线（含 `adj_open` / `adj_close` 供前向收益定价）+ 前向窗口日线；
- 各信号日的 `fact_valuation` / `stock_flow` / `fact_indicator_daily`（按需，且只取用到
  的指标列）/ 涨跌停池 / ST 状态区间 / 行业概念映射；
- 涨跌停池计数（全市场 distinct code，用于情绪分桶，不受 `codes` 股票池影响）。

随后按信号日逐票切出 `_MIN_LOOKBACK` 根窗口调父类 `_build_row`，并做当日截面排名
（`compute_cross_ranks`）——复用单日选股的字段口径，不复制一份业务规则。

口径与单日选股保持一致：universe = `securities.status='active'`；停牌票在 universe
内且价格字段为 null；行业/概念取当前 `sector_member`（与单日选股同源，非 PIT 快照）；
指定 `codes` 时截面排名只在池内计算（文档显式说明）。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any, Final

from sqlalchemy import Date, column, func, select, table

from app.analysis.application.run_screen_backtest import (
    BacktestChunkRequest,
    ScreenBacktestDay,
)
from app.analysis.application.screen_query import ScreenUniverse, SectorScope
from app.analysis.domain.indicators import compute_cross_ranks
from app.analysis.domain.screen_backtest import (
    ForwardBar,
    PoolCounts,
)
from app.analysis.infrastructure.indicator_table import FACT_INDICATOR as _FACT_INDICATOR
from app.analysis.infrastructure.screen_repository import (
    _DT_POOL,
    _FLOW,
    _LHB_MAX_WINDOW,
    _MIN_LOOKBACK,
    _SECTOR_MEMBER,
    _SECTOR_META,
    _SECURITIES,
    _STATUS_HISTORY,
    _VALUATION,
    _ZB_POOL,
    _ZT_POOL,
    SqlScreenMarket,
    _as_float,
    _as_int,
    _box_days_lookback,
    _load_lhb,
    _primary_industry,
    _sector_blanks,
    _version,
)
from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT

#: 回测窗口日线：比单日投影多 `adj_open` / `adj_close`（前向收益复权口径需要）。
_BT_KLINE = table(
    "kline_daily",
    column("code", TEXT),
    column("trade_date", Date),
    column("open", PRICE),
    column("high", PRICE),
    column("low", PRICE),
    column("close", PRICE),
    column("volume", ID),
    column("amount", AMOUNT),
    column("change_pct", RATIO),
    column("adj_open", PRICE),
    column("adj_close", PRICE),
)

#: `calendar()` 在请求区间两侧各扫的自然日缓冲（覆盖 5 日回看 + 最多 20 个交易日前向）。
_CALENDAR_BUFFER_DAYS: Final = 90


class _SparseIndicator:
    """只取了部分指标列的物化行；未取的列按 None（观测不到，不补 0）。"""

    __slots__ = ("_row",)

    def __init__(self, row: Any) -> None:
        self._row = row

    def __getattr__(self, name: str) -> Any:
        return getattr(self._row, name, None)


class _EmptyPriceSource:
    def bar(self, code: str, trade_date: date) -> ForwardBar | None:
        return None

    def previous_close(self, code: str, before: date) -> float | None:
        return None

    def listed_date(self, code: str) -> date | None:
        return None


_EMPTY_PRICES = _EmptyPriceSource()


class _ChunkPriceSource:
    """块内日线 + 日历二分的前向价格源（只对被命中的样本按需取值，不预建对象）。"""

    __slots__ = ("_bars", "_dates", "_listed")

    def __init__(
        self,
        *,
        bars: Mapping[str, Sequence[Any]],
        dates: Mapping[str, Sequence[date]],
        listed: Mapping[str, date | None],
    ) -> None:
        self._bars = bars
        self._dates = dates
        self._listed = listed

    def bar(self, code: str, trade_date: date) -> ForwardBar | None:
        dates = self._dates.get(code)
        bars = self._bars.get(code)
        if not dates or bars is None:
            return None
        idx = bisect_left(dates, trade_date)
        if idx >= len(dates) or dates[idx] != trade_date:
            return None
        row = bars[idx]
        return ForwardBar(
            trade_date=trade_date,
            open=_as_float(row.open),
            close=_as_float(row.close),
            adj_open=_as_float(row.adj_open),
            adj_close=_as_float(row.adj_close),
        )

    def previous_close(self, code: str, before: date) -> float | None:
        dates = self._dates.get(code)
        bars = self._bars.get(code)
        if not dates or bars is None:
            return None
        idx = bisect_left(dates, before) - 1
        if idx < 0:
            return None
        return _as_float(bars[idx].close)

    def listed_date(self, code: str) -> date | None:
        return self._listed.get(code)


class SqlScreenBacktestMarket(SqlScreenMarket):
    """只读选股回测的批量装载适配器（继承 `SqlScreenMarket` 复用 `_build_row`）。"""

    def __init__(self, session: Any) -> None:
        super().__init__(session)
        self._calendar_cache: tuple[date, ...] | None = None

    async def calendar(self, start_date: date, end_date: date) -> tuple[date, ...]:
        """只扫区间两侧各留 `_CALENDAR_BUFFER_DAYS` 自然日的交易日历。

        回看 5 个交易日 + 前向最多 `MAX_FORWARD_DAYS` 个交易日都落在缓冲内；
        全历史 `distinct trade_date`（1990 起 1800 万行）是整表扫描，不必要地慢。
        日历左侧截断只影响上市日早于窗口的票的 `listing_trade_index`（会算成
        远大于新股无涨跌幅的 5 日，效果等同于老股，正确）。
        """
        if self._calendar_cache is not None:
            return self._calendar_cache
        rows = (
            (
                await self._session.execute(
                    select(_BT_KLINE.c.trade_date)
                    .distinct()
                    .where(
                        _BT_KLINE.c.trade_date
                        >= start_date - timedelta(days=_CALENDAR_BUFFER_DAYS),
                        _BT_KLINE.c.trade_date <= end_date + timedelta(days=_CALENDAR_BUFFER_DAYS),
                    )
                    .order_by(_BT_KLINE.c.trade_date)
                )
            )
            .scalars()
            .all()
        )
        self._calendar_cache = tuple(rows)
        return self._calendar_cache

    async def load_chunk(self, request: BacktestChunkRequest) -> list[ScreenBacktestDay | None]:
        days = list(request.signal_dates)
        if not days:
            return []
        calendar = request.calendar
        first_idx = bisect_left(calendar, days[0])
        last_idx = bisect_left(calendar, days[-1])
        max_forward = max(request.forward_days)
        forward_end = calendar[min(len(calendar) - 1, last_idx + max_forward)]
        lookback = max(
            _MIN_LOOKBACK + _box_days_lookback(request.box_days_caps), _MIN_LOOKBACK
        )
        window_start = calendar[max(0, first_idx - (lookback - 1))]

        existing = await self._existing_tables()
        want_sector = (
            "sector_agg" in request.source_kinds or request.sector_name is not None
        )
        sector_scope = (
            SectorScope(kind=request.sector_kind, name=request.sector_name)
            if want_sector
            else None
        )
        securities = (
            await self._session.execute(
                select(
                    _SECURITIES.c.code,
                    _SECURITIES.c.name,
                    _SECURITIES.c.is_st,
                    _SECURITIES.c.listed_date,
                    _SECURITIES.c.float_shares,
                ).where(_SECURITIES.c.status == "active")
            )
        ).all()
        if not securities:
            return [
                ScreenBacktestDay(
                    universe=ScreenUniverse(
                        trade_date=day,
                        is_exact_date=True,
                        rows=[],
                        availability={"securities": False, "kline_daily": False},
                        data_version=_version(day, []),
                    ),
                    prices=_EMPTY_PRICES,
                    pool_counts=None,
                )
                for day in days
            ]

        if request.codes is not None:
            wanted = set(request.codes)
            pool = [security for security in securities if security.code in wanted]
        else:
            pool = list(securities)
        pool_codes = [security.code for security in pool]

        # -- 日线：块内回看窗口 + 前向窗口一次取齐（按 code, trade_date 升序） ----
        bars_by_code: dict[str, list[Any]] = {}
        dates_by_code: dict[str, list[date]] = {}
        if pool_codes:
            bar_rows = (
                await self._session.execute(
                    select(
                        _BT_KLINE.c.code,
                        _BT_KLINE.c.trade_date,
                        _BT_KLINE.c.open,
                        _BT_KLINE.c.high,
                        _BT_KLINE.c.low,
                        _BT_KLINE.c.close,
                        _BT_KLINE.c.volume,
                        _BT_KLINE.c.amount,
                        _BT_KLINE.c.change_pct,
                        _BT_KLINE.c.adj_open,
                        _BT_KLINE.c.adj_close,
                    )
                    .where(
                        _BT_KLINE.c.code.in_(pool_codes),
                        _BT_KLINE.c.trade_date >= window_start,
                        _BT_KLINE.c.trade_date <= forward_end,
                    )
                    .order_by(_BT_KLINE.c.code, _BT_KLINE.c.trade_date)
                )
            ).all()
            for bar_row in bar_rows:
                bars_by_code.setdefault(bar_row.code, []).append(bar_row)
                dates_by_code.setdefault(bar_row.code, []).append(bar_row.trade_date)

        # -- 各信号日可选源表（按日分组；ground truth 可用性按市场口径另查） ----
        valuation_by_day: dict[date, dict[str, Any]] = {day: {} for day in days}
        valuation_market_days: set[date] = set()
        if "fact_valuation" in existing and "fact_valuation" in request.needed_tables:
            day_rows: list[Any] = []
            if pool_codes:
                stmt: Any = select(
                    _VALUATION.c.code,
                    _VALUATION.c.trade_date,
                    _VALUATION.c.pe_ttm,
                    _VALUATION.c.pb,
                    _VALUATION.c.volume_ratio,
                    _VALUATION.c.total_cap,
                    _VALUATION.c.float_cap,
                ).where(_VALUATION.c.trade_date.in_(days))
                if request.codes is not None:
                    stmt = stmt.where(_VALUATION.c.code.in_(pool_codes))
                day_rows = list((await self._session.execute(stmt)).all())
            for valuation_row in day_rows:
                valuation_by_day[valuation_row.trade_date][valuation_row.code] = valuation_row
            if request.codes is not None:
                valuation_market_days = set(
                    (
                        await self._session.execute(
                            select(_VALUATION.c.trade_date)
                            .where(_VALUATION.c.trade_date.in_(days))
                            .distinct()
                        )
                    )
                    .scalars()
                    .all()
                )

        flow_by_day: dict[date, dict[str, Any]] = {day: {} for day in days}
        flow_market_days: set[date] = set()
        if "stock_flow" in existing and "stock_flow" in request.needed_tables:
            flow_rows: list[Any] = []
            if pool_codes:
                stmt = select(
                    _FLOW.c.code,
                    _FLOW.c.trade_date,
                    _FLOW.c.main_net,
                    _FLOW.c.super_net,
                    _FLOW.c.big_net,
                    _FLOW.c.small_net,
                    _FLOW.c.main_pct,
                    _FLOW.c.super_pct,
                    _FLOW.c.big_pct,
                    _FLOW.c.small_pct,
                ).where(_FLOW.c.trade_date.in_(days))
                if request.codes is not None:
                    stmt = stmt.where(_FLOW.c.code.in_(pool_codes))
                flow_rows = list((await self._session.execute(stmt)).all())
            for flow_row in flow_rows:
                flow_by_day[flow_row.trade_date][flow_row.code] = flow_row
            if request.codes is not None:
                flow_market_days = set(
                    (
                        await self._session.execute(
                            select(_FLOW.c.trade_date)
                            .where(_FLOW.c.trade_date.in_(days))
                            .distinct()
                        )
                    )
                    .scalars()
                    .all()
                )

        indicator_by_day: dict[date, dict[str, Any]] = {day: {} for day in days}
        indicator_market_days: set[date] = set()
        if request.needs_indicators and "fact_indicator_daily" in existing:
            indicator_rows: list[Any] = []
            columns = sorted(request.indicator_columns)
            if pool_codes:
                indicator_stmt: Any = select(
                    _FACT_INDICATOR.c.trade_date,
                    _FACT_INDICATOR.c.code,
                    *[_FACT_INDICATOR.c[name] for name in columns],
                ).where(_FACT_INDICATOR.c.trade_date.in_(days))
                if request.codes is not None:
                    indicator_stmt = indicator_stmt.where(_FACT_INDICATOR.c.code.in_(pool_codes))
                indicator_rows = list((await self._session.execute(indicator_stmt)).all())
            for indicator_row in indicator_rows:
                indicator_by_day[indicator_row.trade_date][indicator_row.code] = _SparseIndicator(
                    indicator_row
                )
            if request.codes is not None:
                indicator_market_days = set(
                    (
                        await self._session.execute(
                            select(_FACT_INDICATOR.c.trade_date)
                            .where(_FACT_INDICATOR.c.trade_date.in_(days))
                            .distinct()
                        )
                    )
                    .scalars()
                    .all()
                )

        # -- ST 状态区间（覆盖任一信号日的区间一次查出，按日归属） -------------
        status_by_day: dict[date, dict[str, bool]] = {day: {} for day in days}
        if "dim_stock_status_history" in existing:
            first_day, last_day = days[0], days[-1]
            status_rows = (
                await self._session.execute(
                    select(
                        _STATUS_HISTORY.c.code,
                        _STATUS_HISTORY.c.start_date,
                        _STATUS_HISTORY.c.end_date,
                        _STATUS_HISTORY.c.is_st,
                    )
                    .where(
                        _STATUS_HISTORY.c.start_date <= last_day,
                        (_STATUS_HISTORY.c.end_date.is_(None))
                        | (_STATUS_HISTORY.c.end_date >= first_day),
                    )
                    .order_by(_STATUS_HISTORY.c.code, _STATUS_HISTORY.c.start_date)
                )
            ).all()
            for day in days:
                bucket = status_by_day[day]
                for status_row in status_rows:
                    if status_row.start_date <= day and (
                        status_row.end_date is None or status_row.end_date >= day
                    ):
                        bucket[status_row.code] = bool(status_row.is_st)

        # -- 行业 / 概念（与单日选股同源：当前名单） ----------------------------
        industry_names: dict[str, str] = {}
        concepts: dict[str, tuple[str, ...]] = {}
        if {
            "sector_member",
            "sector_meta",
        } <= existing and ("sector_member" in request.needed_tables or want_sector):
            industry_rows = (
                await self._session.execute(
                    select(
                        _SECTOR_MEMBER.c.code,
                        _SECTOR_META.c.board_code,
                        _SECTOR_META.c.board_name,
                    )
                    .select_from(
                        _SECTOR_MEMBER.join(
                            _SECTOR_META,
                            _SECTOR_META.c.board_code == _SECTOR_MEMBER.c.board_code,
                        )
                    )
                    .where(_SECTOR_META.c.kind == "industry")
                )
            ).all()
            industry_names = _primary_industry(industry_rows)
            concept_lists: dict[str, list[str]] = {}
            for concept_row in (
                await self._session.execute(
                    select(_SECTOR_MEMBER.c.code, _SECTOR_META.c.board_name)
                    .select_from(
                        _SECTOR_MEMBER.join(
                            _SECTOR_META,
                            _SECTOR_META.c.board_code == _SECTOR_MEMBER.c.board_code,
                        )
                    )
                    .where(_SECTOR_META.c.kind == "concept")
                )
            ).all():
                concept_lists.setdefault(concept_row.code, []).append(concept_row.board_name)
            concepts = {code: tuple(names) for code, names in concept_lists.items()}

        # -- 涨跌停池：整块全市场一次查出（计数必须全市场，不受 codes 池影响） ----
        zt_ready = "zt_pool" in existing
        zb_ready = "zb_pool" in existing
        zt_by_day: dict[date, dict[str, Any]] = {day: {} for day in days}
        zt_codes_by_day: dict[date, set[str]] = {day: set() for day in days}
        if zt_ready:
            for zt_row in (
                await self._session.execute(
                    select(
                        _ZT_POOL.c.code,
                        _ZT_POOL.c.trade_date,
                        _ZT_POOL.c.limit_days,
                        _ZT_POOL.c.zt_stat,
                        _ZT_POOL.c.first_limit_time,
                        _ZT_POOL.c.last_limit_time,
                        _ZT_POOL.c.seal_amount,
                        _ZT_POOL.c.seal_ratio,
                    ).where(_ZT_POOL.c.trade_date.in_(days))
                )
            ).all():
                zt_by_day[zt_row.trade_date][zt_row.code] = zt_row
                zt_codes_by_day[zt_row.trade_date].add(zt_row.code)

        zb_by_day: dict[date, dict[str, int | None]] = {day: {} for day in days}
        zb_codes_by_day: dict[date, set[str]] = {day: set() for day in days}
        if zb_ready:
            for zb_row in (
                await self._session.execute(
                    select(
                        _ZB_POOL.c.code,
                        _ZB_POOL.c.trade_date,
                        _ZB_POOL.c.open_times,
                    ).where(_ZB_POOL.c.trade_date.in_(days))
                )
            ).all():
                zb_by_day[zb_row.trade_date][zb_row.code] = _as_int(zb_row.open_times)
                zb_codes_by_day[zb_row.trade_date].add(zb_row.code)

        dt_by_day: dict[date, set[str]] = {day: set() for day in days}
        if "dt_pool" in existing:
            for dt_row in (
                await self._session.execute(
                    select(_DT_POOL.c.code, _DT_POOL.c.trade_date).where(
                        _DT_POOL.c.trade_date.in_(days)
                    )
                )
            ).all():
                dt_by_day[dt_row.trade_date].add(dt_row.code)

        pool_bounds: dict[str, tuple[date, date] | None] = {}
        for table_name, table_obj in (
            ("zt_pool", _ZT_POOL),
            ("zb_pool", _ZB_POOL),
            ("dt_pool", _DT_POOL),
        ):
            if table_name not in existing:
                pool_bounds[table_name] = None
                continue
            lo, hi = (
                await self._session.execute(
                    select(func.min(table_obj.c.trade_date), func.max(table_obj.c.trade_date))
                )
            ).one()
            pool_bounds[table_name] = (lo, hi) if lo is not None and hi is not None else None

        pool_counts_by_day: dict[date, PoolCounts | None] = {}
        zt_bounds = pool_bounds["zt_pool"]
        zb_bounds = pool_bounds["zb_pool"]
        dt_bounds = pool_bounds["dt_pool"]
        for day in days:
            if (
                zt_ready
                and zb_ready
                and zt_bounds is not None
                and zb_bounds is not None
                and zt_bounds[0] <= day <= zt_bounds[1]
                and zb_bounds[0] <= day <= zb_bounds[1]
            ):
                dt_count = (
                    len(dt_by_day[day])
                    if dt_bounds is not None and dt_bounds[0] <= day <= dt_bounds[1]
                    else None
                )
                pool_counts_by_day[day] = PoolCounts(
                    zt_count=len(zt_codes_by_day[day]),
                    zb_count=len(zb_codes_by_day[day]),
                    dt_count=dt_count,
                )
            else:
                pool_counts_by_day[day] = None

        # -- 龙虎榜 / 板块聚合按信号日装载（只用 <=T 的历史，不引入未来函数） ----
        lhb_by_day: dict[date, Any] = {}
        lhb_avail_by_day: dict[date, dict[str, bool]] = {}
        if "lhb_agg" in request.source_kinds:
            for day in days:
                day_idx = bisect_left(calendar, day)
                lhb_dates = tuple(
                    reversed(
                        calendar[
                            max(0, day_idx - (_LHB_MAX_WINDOW - 1)) : day_idx + 1
                        ]
                    )
                )
                lhb, lhb_availability = await _load_lhb(
                    self._session, lhb_dates, existing
                )
                lhb_by_day[day] = lhb
                lhb_avail_by_day[day] = lhb_availability

        sector_by_day: dict[date, tuple[dict[str, dict[str, Any]], bool]] = {}
        if sector_scope is not None:
            for day in days:
                sector_by_day[day] = await self._load_sector(
                    day, sector_scope, existing
                )

        # -- 逐信号日构横截面 + 截面排名 -----------------------------------------
        prices = _ChunkPriceSource(
            bars=bars_by_code,
            dates=dates_by_code,
            listed={security.code: security.listed_date for security in pool},
        )
        result: list[ScreenBacktestDay | None] = []
        for day in days:
            day_idx = bisect_left(calendar, day)
            day_window_start = calendar[max(0, day_idx - (lookback - 1))]
            day_lhb = lhb_by_day.get(day)
            caps = request.box_days_caps or None
            sector_fallback = False
            valuation_day = valuation_by_day[day]
            flow_day = flow_by_day[day]
            indicator_day = indicator_by_day[day]
            zt_day = zt_by_day[day]
            zb_day = zb_by_day[day]
            dt_day = dt_by_day[day]
            status_day = status_by_day[day]
            rows: list[dict[str, Any]] = []
            for security in pool:
                code = security.code
                code_bars = bars_by_code.get(code)
                if code_bars:
                    code_dates = dates_by_code[code]
                    lo = bisect_left(code_dates, day_window_start)
                    hi = bisect_right(code_dates, day)
                    window_bars = code_bars[lo:hi]
                else:
                    window_bars = []
                rows.append(
                    self._build_row(
                        security,
                        trade_date=day,
                        bars=window_bars,
                        valuation=valuation_day.get(code),
                        flow=flow_day.get(code),
                        zt=zt_day.get(code),
                        zt_ready=zt_ready,
                        zb_open_times=zb_day.get(code),
                        zb_ready=zb_ready,
                        is_limit_down_pool=code in dt_day,
                        st_from_history=status_day.get(code),
                        industry=industry_names.get(code),
                        concepts=concepts.get(code, ()),
                        indicator=indicator_day.get(code),
                        lhb=day_lhb,
                        box_days_caps=caps,
                    )
                )
            if request.needs_cross_ranks:
                compute_cross_ranks(rows)
            if sector_scope is not None:
                sector_values, sector_fallback = sector_by_day[day]
                blanks = _sector_blanks(sector_scope.kind)
                for built in rows:
                    built.update(sector_values.get(built["code"], blanks))
            if request.codes is None:
                kline_ok = bool(bars_by_code)
                valuation_ok = bool(valuation_day)
                flow_ok = bool(flow_day)
                indicator_ok = bool(indicator_day)
            else:
                kline_ok = True
                valuation_ok = day in valuation_market_days
                flow_ok = day in flow_market_days
                indicator_ok = day in indicator_market_days
            availability = {
                "securities": True,
                "kline_daily": kline_ok,
                "fact_valuation": valuation_ok,
                "stock_flow": flow_ok,
                "zt_pool": zt_ready,
                "zb_pool": zb_ready,
                "dt_pool": "dt_pool" in existing,
                "sector_member": {"sector_member", "sector_meta"} <= existing,
                "sector_daily": "sector_daily" in existing,
                "sector_flow_daily": "sector_flow_daily" in existing,
                "fact_indicator_daily": "fact_indicator_daily" in existing,
                "lhb_record": "lhb_record" in existing,
                "lhb_seat": "lhb_seat" in existing,
                **lhb_avail_by_day.get(day, {}),
            }
            result.append(
                ScreenBacktestDay(
                    universe=ScreenUniverse(
                        trade_date=day,
                        is_exact_date=True,
                        rows=rows,
                        availability=availability,
                        data_version=_version(day, rows),
                        indicators_ready=indicator_ok,
                        sector_membership_fallback=sector_fallback,
                    ),
                    prices=prices,
                    pool_counts=pool_counts_by_day[day],
                )
            )
        return result
