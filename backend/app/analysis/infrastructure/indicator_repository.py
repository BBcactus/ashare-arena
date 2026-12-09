"""`fact_indicator_daily` 读写适配器（analysis infrastructure）。

只做两件事：按窗口读 `kline_daily`（最小列投影）、按 `(trade_date, code)` 幂等
upsert 物化行。求值全在 `analysis.domain.indicators`，这里不写任何指标口径。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy import Date, column, func, select, table
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.domain.indicators import Bar
from app.analysis.infrastructure.indicator_table import FACT_INDICATOR, INDICATOR_COLUMNS
from app.shared.infra.columns import ID, PRICE, TEXT
from app.shared.kernel.time import now_cn

_KLINE = table(
    "kline_daily",
    column("code", TEXT),
    column("trade_date", Date),
    column("high", PRICE),
    column("low", PRICE),
    column("close", PRICE),
    column("volume", ID),
)

#: 单条 INSERT 的行数上限：500 票 × 38 列远低于 PG 的 65535 参数上限，
#: 同时避免一条语句过大导致解析/内存抖动。
_UPSERT_CHUNK = 500


class SqlIndicatorStore:
    """`IndicatorStorePort` 的实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def trade_dates(self, end: date, *, limit: int) -> list[date]:
        values = (
            await self._session.execute(
                select(_KLINE.c.trade_date)
                .distinct()
                .where(_KLINE.c.trade_date <= end)
                .order_by(_KLINE.c.trade_date.desc())
                .limit(limit)
            )
        ).scalars()
        return list(values.all())

    async def load_bars(self, start: date, end: date) -> dict[str, list[Bar]]:
        rows = (
            await self._session.execute(
                select(
                    _KLINE.c.code,
                    _KLINE.c.trade_date,
                    _KLINE.c.high,
                    _KLINE.c.low,
                    _KLINE.c.close,
                    _KLINE.c.volume,
                )
                .where(_KLINE.c.trade_date >= start, _KLINE.c.trade_date <= end)
                .order_by(_KLINE.c.code, _KLINE.c.trade_date)
            )
        ).all()
        bars: dict[str, list[Bar]] = {}
        for row in rows:
            high = _as_float(row.high)
            low = _as_float(row.low)
            close = _as_float(row.close)
            volume = _as_float(row.volume)
            if high is None or low is None or close is None or volume is None:
                continue  # 缺价不参与求值（宁缺不填 0）
            bars.setdefault(row.code, []).append(
                Bar(
                    trade_date=row.trade_date,
                    high=high,
                    low=low,
                    close=close,
                    volume=volume,
                )
            )
        return bars

    async def count_rows(self, day: date) -> int:
        return int(
            await self._session.scalar(
                select(func.count()).select_from(FACT_INDICATOR).where(
                    FACT_INDICATOR.c.trade_date == day
                )
            )
            or 0
        )

    async def upsert(self, day: date, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        computed_at = now_cn()
        payload = [
            {
                "trade_date": day,
                "code": row["code"],
                "data_version": row["data_version"],
                "computed_at": computed_at,
                **{name: row.get(name) for name in INDICATOR_COLUMNS},
            }
            for row in rows
        ]
        update_columns = ["data_version", "computed_at", *INDICATOR_COLUMNS]
        for start in range(0, len(payload), _UPSERT_CHUNK):
            chunk = payload[start : start + _UPSERT_CHUNK]
            statement = insert(FACT_INDICATOR).values(chunk)
            statement = statement.on_conflict_do_update(
                index_elements=[FACT_INDICATOR.c.trade_date, FACT_INDICATOR.c.code],
                set_={
                    name: getattr(statement.excluded, name) for name in update_columns
                },
            )
            await self._session.execute(statement)
        return len(payload)


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)
