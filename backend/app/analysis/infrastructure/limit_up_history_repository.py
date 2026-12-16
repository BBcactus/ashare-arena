"""近 N 个交易日涨停事实的只读适配器（analysis 域 infrastructure）。

只读 `kline_daily` / `zt_pool` / `zb_pool` / `securities` / `market_data_gap`，
一次批量装齐所有代码 × 所有窗口交易日，判断在 domain/application 层跑。
跨域只读用 `table()` 最小列投影，不 import marketdata 的 ORM 模型。

停牌口径：项目目前没有独立停牌表，`is_suspended` 的既有口径是
「`securities.status='active'` 且当日 `kline_daily` 无 bar」
（`analysis/domain/screen_fields.py`）。这里只在**当日全市场日线与涨停池都有数据**
时，才把「该股当日无任何记录」判为已知停牌；市场级采集失败/涨停池没采到记
`missing`（unknown），不混成停牌。当日 `zt_pool` 一行都没有也按 unknown 处理：
没有逐日采集标记时，分不清「真零涨停」和「采集失败」，不能拿 0 当结论。
已知局限：个股级采集失败且没有 `market_data_gap` 行时仍会被当作停牌
（设计稿 §14 待核实项）。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Date, column, func, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import TableClause

from app.analysis.application.limit_up_history_query import LimitUpHistoryFacts
from app.analysis.domain.limit_up_history import DayFact
from app.shared.infra.columns import TEXT, TZ
from app.shared.infra.db import session_scope

# -- 跨域只读投影（analysis → marketdata）：列名与对端表一致，不 import 对端 ORM -------
_KLINE_DAILY = table(
    "kline_daily",
    column("code", TEXT),
    column("trade_date", Date),
)
_ZT_POOL = table(
    "zt_pool",
    column("code", TEXT),
    column("trade_date", Date),
)
_ZB_POOL = table(
    "zb_pool",
    column("code", TEXT),
    column("trade_date", Date),
)
_SECURITIES = table(
    "securities",
    column("code", TEXT),
    column("listed_date", Date),
    column("status", TEXT),
)
_MARKET_DATA_GAP = table(
    "market_data_gap",
    column("trade_date", Date),
    column("data_point", TEXT),
    column("code", TEXT),
    column("resolved_at", TZ),
)


class SqlLimitUpHistoryMarket:
    """从真库批量装配窗口事实。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(
        self, codes: list[str] | tuple[str, ...], dates: list[date] | tuple[date, ...]
    ) -> LimitUpHistoryFacts:
        code_list = list(dict.fromkeys(codes))
        date_list = list(dict.fromkeys(dates))
        if not code_list or not date_list:
            return LimitUpHistoryFacts(facts={}, listed_dates={})

        bars = await self._pairs(_KLINE_DAILY, code_list, date_list)
        seals = await self._pairs(_ZT_POOL, code_list, date_list)
        touches = await self._pairs(_ZB_POOL, code_list, date_list)

        bar_counts = await self._counts_by_day(_KLINE_DAILY, date_list)
        zt_counts = await self._counts_by_day(_ZT_POOL, date_list)

        security_rows = (
            await self._session.execute(
                select(
                    _SECURITIES.c.code,
                    _SECURITIES.c.listed_date,
                    _SECURITIES.c.status,
                ).where(_SECURITIES.c.code.in_(code_list))
            )
        ).all()
        listed_dates: dict[str, date | None] = {
            str(code): listed_date
            for code, listed_date, _status in security_rows
        }
        active_codes = {
            str(code)
            for code, _listed_date, status in security_rows
            if status == "active"
        }

        pool_gap_days: set[date] = set()
        kline_gap_days: set[date] = set()
        code_pool_gap_days: set[tuple[str, date]] = set()
        code_gap_days: set[tuple[str, date]] = set()
        gap_rows = (
            await self._session.execute(
                select(
                    _MARKET_DATA_GAP.c.trade_date,
                    _MARKET_DATA_GAP.c.data_point,
                    _MARKET_DATA_GAP.c.code,
                )
                .where(_MARKET_DATA_GAP.c.trade_date.in_(date_list))
                .where(_MARKET_DATA_GAP.c.data_point.in_(("kline", "pools")))
                .where(_MARKET_DATA_GAP.c.resolved_at.is_(None))
                .where(
                    or_(
                        _MARKET_DATA_GAP.c.code.in_(code_list),
                        _MARKET_DATA_GAP.c.code == "",
                    )
                )
            )
        ).all()
        for trade_date, data_point, code in gap_rows:
            if data_point == "pools":
                if code:
                    code_pool_gap_days.add((str(code), trade_date))
                else:
                    pool_gap_days.add(trade_date)
                continue
            if code:
                code_gap_days.add((str(code), trade_date))
            else:
                kline_gap_days.add(trade_date)

        # 当日「外围事实」是否齐：缺任何一层都不能对「没涨停」下结论。
        unavailable: dict[date, str] = {}
        for day in date_list:
            if bar_counts.get(day, 0) == 0:
                unavailable[day] = "当日全市场无日线数据"
            elif day in pool_gap_days:
                unavailable[day] = "当日涨停池未采集（market_data_gap: pools）"
            elif zt_counts.get(day, 0) == 0:
                unavailable[day] = "当日涨停池无任何记录，无法确认收盘封板"

        facts: dict[str, dict[date, DayFact]] = {}
        for code in code_list:
            listed = listed_dates.get(code)
            rows: dict[date, DayFact] = {}
            for day in date_list:
                if (code, day) in seals:
                    rows[day] = DayFact(trade_date=day, sealed=True)
                elif day in unavailable:
                    # 这一层必须排在「有 bar / 有触板」之前：涨停池缺日时，有 bar 只能
                    # 说明当天成交过、有触板行也不保证 zt 那次采到了，都不能说明
                    # 「收盘没封板」。
                    rows[day] = DayFact(
                        trade_date=day, missing=True, gap=unavailable[day]
                    )
                elif (code, day) in touches:
                    rows[day] = DayFact(trade_date=day, touched=True)
                elif (code, day) in code_pool_gap_days:
                    rows[day] = DayFact(
                        trade_date=day,
                        missing=True,
                        gap="该股当日涨停池采集有未解决缺口",
                    )
                elif (code, day) in bars:
                    rows[day] = DayFact(trade_date=day, has_bar=True)
                elif (code, day) in code_gap_days:
                    rows[day] = DayFact(
                        trade_date=day,
                        missing=True,
                        gap="该股当日日线采集有未解决缺口",
                    )
                elif day in kline_gap_days:
                    rows[day] = DayFact(
                        trade_date=day,
                        missing=True,
                        gap="当日日线采集有未解决缺口",
                    )
                elif listed is not None and day < listed:
                    # 上市前没有这只票，既不算停牌也不是缺数据；留空由 domain 判 unknown。
                    continue
                elif code in active_codes:
                    # 项目既有 is_suspended 口径：市场数据齐、该股当日没有任何记录。
                    rows[day] = DayFact(trade_date=day, suspended=True)
                # 非 active（退市/其它状态）且无记录：留空，不臆测停牌。
            facts[code] = rows

        return LimitUpHistoryFacts(facts=facts, listed_dates=listed_dates)

    async def _pairs(
        self, target: TableClause, codes: list[str], dates: list[date]
    ) -> set[tuple[str, date]]:
        rows = (
            await self._session.execute(
                select(target.c.code, target.c.trade_date)
                .where(target.c.code.in_(codes))
                .where(target.c.trade_date.in_(dates))
            )
        ).all()
        return {(str(code), trade_date) for code, trade_date in rows}

    async def _counts_by_day(
        self, target: TableClause, dates: list[date]
    ) -> dict[date, int]:
        rows = (
            await self._session.execute(
                select(target.c.trade_date, func.count())
                .where(target.c.trade_date.in_(dates))
                .group_by(target.c.trade_date)
            )
        ).all()
        return {trade_date: int(count) for trade_date, count in rows}


class SqlLimitUpHistorySessionMarket:
    """自开短会话的只读端口：给下单前复核等持有自己事务的调用方用。

    每次 `load` 开一条独立只读会话，不加入调用方的写事务、不持有行锁；
    批量语义与 `SqlLimitUpHistoryMarket` 完全一致（同一份实现）。
    """

    async def load(
        self, codes: list[str] | tuple[str, ...], dates: list[date] | tuple[date, ...]
    ) -> LimitUpHistoryFacts:
        async with session_scope() as session:
            return await SqlLimitUpHistoryMarket(session).load(codes, dates)
