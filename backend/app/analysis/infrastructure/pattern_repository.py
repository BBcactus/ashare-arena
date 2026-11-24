"""形态筛选用例的 marketdata 读适配器（analysis 域 infrastructure）。

只读：`kline_daily`（不复权日线）+ `securities`（名称/板块）+ `zt_pool`（涨停事实）。
一次查询装齐窗口，谓词在 application/domain 层跑；本文件不实现筛选规则。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.pattern_screen import (
    PatternUniverse,
    StockMeta,
)
from app.analysis.domain.patterns import Bar, normalize_volume
from app.marketdata.infrastructure.models import KlineDaily, Security, ZtPool


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


class SqlPatternMarket:
    """从真库装配一次筛选所需的全部原料。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def latest_trade_date(self) -> date | None:
        return await self._session.scalar(select(func.max(KlineDaily.trade_date)))

    async def load(
        self, trade_date: date, *, lookback: int, limit_up_lookback: int
    ) -> PatternUniverse | None:
        dates = list(
            (
                await self._session.execute(
                    select(KlineDaily.trade_date)
                    .distinct()
                    .where(KlineDaily.trade_date <= trade_date)
                    .order_by(KlineDaily.trade_date.desc())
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
            select(KlineDaily.code)
            .where(KlineDaily.trade_date == trade_date)
            .subquery("pattern_universe")
        )
        rows = (
            await self._session.execute(
                select(
                    KlineDaily.code,
                    KlineDaily.trade_date,
                    KlineDaily.open,
                    KlineDaily.high,
                    KlineDaily.low,
                    KlineDaily.close,
                    KlineDaily.volume,
                    KlineDaily.amount,
                    KlineDaily.change_pct,
                )
                .join(universe, universe.c.code == KlineDaily.code)
                .where(
                    KlineDaily.trade_date >= window_start,
                    KlineDaily.trade_date <= trade_date,
                )
                .order_by(KlineDaily.code, KlineDaily.trade_date.desc())
            )
        ).all()

        stocks = {
            row.code: StockMeta(code=row.code, name=row.name, market=row.market, board=row.board)
            for row in (
                await self._session.execute(
                    select(Security.code, Security.name, Security.market, Security.board).where(
                        Security.status == "active"
                    )
                )
            )
        }

        bars: dict[str, tuple[Bar, ...]] = {}
        fixed_bars = 0
        for row in rows:
            if row.code not in stocks:
                continue
            close = float(row.close)
            volume, fixed = normalize_volume(int(row.volume), close, _as_float(row.amount))
            fixed_bars += int(fixed)
            bars.setdefault(row.code, []).append(
                Bar(
                    trade_date=row.trade_date,
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=close,
                    volume=volume,
                    amount=_as_float(row.amount),
                    change_pct=_as_float(row.change_pct),
                )
            )

        limit_up: dict[str, dict[date, int]] = {}
        if limit_up_lookback > 0 and prev_trade_date is not None:
            zt_start = dates[min(limit_up_lookback, len(dates) - 1)]
            for row in (
                await self._session.execute(
                    select(ZtPool.code, ZtPool.trade_date, ZtPool.limit_days).where(
                        ZtPool.trade_date >= zt_start,
                        ZtPool.trade_date <= prev_trade_date,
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
            volume_unit_fixed_bars=fixed_bars,
        )
