"""形态筛选用例的 marketdata 读适配器（analysis 域 infrastructure）。

只读：`kline_daily`（不复权日线）+ `securities`（名称/板块）+ `zt_pool`（涨停事实）。
一次查询装齐窗口，谓词在 application/domain 层跑；本文件不实现筛选规则。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import Date, Integer, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.pattern_screen import (
    PatternUniverse,
    StockMeta,
)
from app.analysis.domain.patterns import Bar
from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT

# -- 跨域只读投影（analysis → marketdata）：列名与对端表一致，不 import 对端 ORM -------
# 跨域只读的约定是 `table()` + 最小列投影（layering.md「跨域怎么办·只读」）：
# import 对端 models 会把对方的 SQLAlchemy 元数据拖进来。类型逐列对齐 marketdata 模型
# （共享精度别名：价格 Numeric(10,3) / 金额 Numeric(18,2) / 比例 Numeric(7,4) / 成交量 BigInteger）。
# 类型声明用于契约与方言无关性（Postgres/asyncpg 运行时不依赖它）；`column()`（TableClause）
# 不承载 nullable，可空性以对端模型为准（本文件只读投影，不建表）。
_KLINE_DAILY = table(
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
)
_SECURITIES = table(
    "securities",
    column("code", TEXT),
    column("name", TEXT),
    column("market", TEXT),
    column("board", TEXT),
    column("status", TEXT),
)
_ZT_POOL = table(
    "zt_pool",
    column("code", TEXT),
    column("trade_date", Date),
    column("limit_days", Integer),
)


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


class SqlPatternMarket:
    """从真库装配一次筛选所需的全部原料。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def latest_trade_date(self) -> date | None:
        return await self._session.scalar(select(func.max(_KLINE_DAILY.c.trade_date)))

    async def load(
        self, trade_date: date, *, lookback: int, limit_up_lookback: int
    ) -> PatternUniverse | None:
        dates = list(
            (
                await self._session.execute(
                    select(_KLINE_DAILY.c.trade_date)
                    .distinct()
                    .where(_KLINE_DAILY.c.trade_date <= trade_date)
                    .order_by(_KLINE_DAILY.c.trade_date.desc())
                    .limit(lookback)
                )
            )
            .scalars()
            .all()
        )
        if not dates or dates[0] != trade_date:
            return None
        window_start = dates[-1]
        prev_trade_date = dates[1] if len(dates) > 1 else None

        # 只装「as_of 当日有日线」的股票：当日停牌/退市的票不在筛选范围内。
        universe = (
            select(_KLINE_DAILY.c.code)
            .where(_KLINE_DAILY.c.trade_date == trade_date)
            .subquery("pattern_universe")
        )
        rows = (
            await self._session.execute(
                select(
                    _KLINE_DAILY.c.code,
                    _KLINE_DAILY.c.trade_date,
                    _KLINE_DAILY.c.open,
                    _KLINE_DAILY.c.high,
                    _KLINE_DAILY.c.low,
                    _KLINE_DAILY.c.close,
                    _KLINE_DAILY.c.volume,
                    _KLINE_DAILY.c.amount,
                    _KLINE_DAILY.c.change_pct,
                )
                .join(universe, universe.c.code == _KLINE_DAILY.c.code)
                .where(
                    _KLINE_DAILY.c.trade_date >= window_start,
                    _KLINE_DAILY.c.trade_date <= trade_date,
                )
                .order_by(_KLINE_DAILY.c.code, _KLINE_DAILY.c.trade_date.desc())
            )
        ).all()

        stocks = {
            row.code: StockMeta(code=row.code, name=row.name, market=row.market, board=row.board)
            for row in (
                await self._session.execute(
                    select(
                        _SECURITIES.c.code,
                        _SECURITIES.c.name,
                        _SECURITIES.c.market,
                        _SECURITIES.c.board,
                    ).where(_SECURITIES.c.status == "active")
                )
            )
        }

        bars: dict[str, tuple[Bar, ...]] = {}
        for row in rows:
            if row.code not in stocks:
                continue
            bars.setdefault(row.code, []).append(
                Bar(
                    trade_date=row.trade_date,
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=float(row.close),
                    volume=int(row.volume),
                    amount=_as_float(row.amount),
                    change_pct=_as_float(row.change_pct),
                )
            )

        limit_up: dict[str, dict[date, int]] = {}
        if limit_up_lookback > 0 and prev_trade_date is not None:
            zt_start = dates[min(limit_up_lookback, len(dates) - 1)]
            for row in (
                await self._session.execute(
                    select(_ZT_POOL.c.code, _ZT_POOL.c.trade_date, _ZT_POOL.c.limit_days).where(
                        _ZT_POOL.c.trade_date >= zt_start,
                        _ZT_POOL.c.trade_date <= prev_trade_date,
                    )
                )
            ):
                limit_up.setdefault(row.code, {})[row.trade_date] = int(row.limit_days)

        return PatternUniverse(
            trade_date=trade_date,
            prev_trade_date=prev_trade_date,
            recent_trade_dates=tuple(dates),
            stocks={code: stocks[code] for code in bars},
            bars={code: tuple(items) for code, items in bars.items()},
            limit_up=limit_up,
        )
