"""marketdata 落库仓储：把数据源的快照/榜单按 upsert 语义写进 PG。

约定：
- 所有写操作都是 **幂等 upsert**（主键冲突即更新），重复跑同一交易日不会产生重复行；
- `ingested_at` 每次写入刷新，`trade_date` 保留事实日期，双时间戳口径见 `docs/time-semantics.md`；
- 龙虎榜是「一天一版」的榜单，用 **先删后插** 保证席位被撤回时不留脏数据；
- 不做业务计算（share/涨跌幅等由用例算好传入），仓储只管落库。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.models import (
    DtStock,
    Kline,
    LhbDetail,
    SectorFlow,
    SectorFlowPoint,
    ZbStock,
    ZtStock,
)
from app.marketdata.infrastructure.models import (
    DtPool,
    IndexKline,
    LhbRecord,
    SectorDaily,
    SectorFlowDaily,
    SectorMember,
    ZbPool,
    ZtPool,
    ZtReason,
)
from app.marketdata.infrastructure.models import (
    LhbSeat as LhbSeatRow,
)
from app.shared.kernel.trading_rules import normalize_code

_POOL_TABLES = {"zt": ZtPool, "zb": ZbPool, "dt": DtPool}

# asyncpg 单条语句最多 32767 个参数（index_kline 10 列 → 3000 行就爆），按 1000 行分批
_CHUNK = 1000


def _chunks(rows: list[dict], size: int = _CHUNK):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def _pool_row(stock: ZtStock | ZbStock | DtStock, trade_date, ingested_at: datetime) -> dict:
    row = {
        "code": stock.code,
        "trade_date": trade_date,
        "name": stock.name,
        "price": getattr(stock, "price", None),
        "change_pct": getattr(stock, "change_pct", None),
        "first_limit_time": getattr(stock, "first_limit_time", None),
        "last_limit_time": getattr(stock, "last_limit_time", None),
        "break_count": getattr(stock, "break_count", 0),
        "turnover_pct": getattr(stock, "turnover_pct", None),
        "sector": getattr(stock, "sector", None),
        "ingested_at": ingested_at,
    }
    if isinstance(stock, ZtStock):
        row.update(
            limit_days=stock.limit_days,
            seal_amount=stock.seal_amount,
            seal_ratio=stock.seal_ratio,
            float_cap=stock.float_cap,
            amount=stock.amount,
            zt_stat=stock.zt_stat,
        )
    elif isinstance(stock, DtStock):
        row.update(limit_days=stock.days, seal_amount=Decimal(0))
    else:
        row.update(limit_days=1, seal_amount=Decimal(0), amount=stock.amount)
    return row


class SqlSyncRepository:
    """`SyncRepository` 的 SQLAlchemy 实现（由用例在事务内使用）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_pools(
        self,
        kind: str,
        trade_date,
        stocks: Sequence[ZtStock | ZbStock | DtStock],
        *,
        ingested_at: datetime,
    ) -> int:
        table = _POOL_TABLES[kind]
        if not stocks:
            return 0
        rows = [_pool_row(stock, trade_date, ingested_at) for stock in stocks]
        update_cols = [col for col in rows[0] if col not in ("code", "trade_date")]
        for chunk in _chunks(rows):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.code, table.trade_date],
                # 必须用 excluded（本次要插入的值）；直接引用 table.c 是「保持旧值」的空操作
                set_={col: getattr(stmt.excluded, col) for col in update_cols},
            )
            await self._session.execute(stmt)
        return len(rows)

    async def upsert_sector_daily(
        self,
        trade_date,
        kind: str,
        sectors: Sequence[SectorFlow],
        *,
        ingested_at: datetime,
    ) -> int:
        if not sectors:
            return 0
        total = sum((s.amount for s in sectors), Decimal(0))
        rows = [
            {
                "board_code": sector.sector_code,
                "kind": kind,
                "trade_date": trade_date,
                "board_name": sector.sector_name,
                "share": (sector.amount / total).quantize(Decimal("0.0001")) if total > 0 else None,
                "rank_pct": None,
                "crowd": None,
                "share_delta": None,
                "ingested_at": ingested_at,
            }
            for sector in sectors
        ]
        for chunk in _chunks(rows):
            stmt = insert(SectorDaily).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SectorDaily.board_code, SectorDaily.kind, SectorDaily.trade_date],
                set_={
                    "board_name": stmt.excluded.board_name,
                    "share": stmt.excluded.share,
                    "ingested_at": stmt.excluded.ingested_at,
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def upsert_index_kline(
        self, index: str, bars: Sequence[Kline], *, ingested_at: datetime
    ) -> int:
        if not bars:
            return 0
        ordered = sorted(bars, key=lambda bar: bar.trade_date)
        rows = []
        prev_close: Decimal | None = None
        for bar in ordered:
            change_pct = (
                ((bar.close - prev_close) / prev_close).quantize(Decimal("0.0001"))
                if prev_close and prev_close > 0
                else None
            )
            rows.append(
                {
                    "code": index,
                    "trade_date": bar.trade_date,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "change_pct": change_pct,
                    "volume": bar.volume,
                    "amount": bar.amount,
                    "ingested_at": ingested_at,
                }
            )
            prev_close = bar.close
        for chunk in _chunks(rows):
            stmt = insert(IndexKline).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[IndexKline.code, IndexKline.trade_date],
                set_={
                    "open": stmt.excluded.open,
                    "high": stmt.excluded.high,
                    "low": stmt.excluded.low,
                    "close": stmt.excluded.close,
                    "change_pct": stmt.excluded.change_pct,
                    "volume": stmt.excluded.volume,
                    "amount": stmt.excluded.amount,
                    "ingested_at": stmt.excluded.ingested_at,
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def upsert_sector_flow(
        self,
        board_code,
        points: Sequence[SectorFlowPoint],
        *,
        ingested_at: datetime,
    ) -> int:
        rows = [
            {
                "board_code": board_code,
                "trade_date": point.trade_date,
                "main_net": point.main_net,
                "main_pct": point.main_pct,
                "small_net": point.small_net,
                "mid_net": point.mid_net,
                "big_net": point.big_net,
                "super_net": point.super_net,
                "close": point.close,
                "change_pct": point.change_pct,
                "source": "eastmoney",
                "ingested_at": ingested_at,
            }
            for point in points
        ]
        if not rows:
            return 0
        for chunk in _chunks(rows):
            stmt = insert(SectorFlowDaily).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SectorFlowDaily.board_code, SectorFlowDaily.trade_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in rows[0]
                    if col not in ("board_code", "trade_date")
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def replace_sector_members(
        self,
        board_code,
        board_name: str | None,
        codes: Sequence[str],
        *,
        ingested_at: datetime,
    ) -> int:
        await self._session.execute(
            delete(SectorMember).where(SectorMember.board_code == board_code)
        )
        rows = [
            {
                "board_code": board_code,
                "code": normalize_code(code),
                "board_name": board_name,
                "weight": None,
                "ingested_at": ingested_at,
            }
            for code in codes
        ]
        if not rows:
            return 0
        for chunk in _chunks(rows):
            await self._session.execute(insert(SectorMember).values(chunk))
        return len(rows)

    async def list_sector_codes(self, kind: str | None = None) -> list[str]:
        stmt = select(SectorDaily.board_code).distinct()
        if kind:
            stmt = stmt.where(SectorDaily.kind == kind)
        result = await self._session.execute(stmt.order_by(SectorDaily.board_code))
        return [row[0] for row in result.all()]

    async def replace_lhb(
        self,
        trade_date,
        details: Sequence[LhbDetail],
        *,
        ingested_at: datetime,
    ) -> tuple[int, int]:
        await self._session.execute(delete(LhbRecord).where(LhbRecord.trade_date == trade_date))
        await self._session.execute(delete(LhbSeatRow).where(LhbSeatRow.trade_date == trade_date))
        if not details:
            return 0, 0
        records = [
            {
                "trade_date": trade_date,
                "code": detail.code,
                "name": detail.name,
                "close_price": detail.close_price,
                "change_pct": detail.change_pct,
                "turnover_rate": detail.turnover_rate,
                "accum_amount": detail.accum_amount,
                "net_buy": detail.net_buy,
                "buy_inst": detail.buy_inst,
                "sell_inst": detail.sell_inst,
                "reason": detail.reason,
                "ingested_at": ingested_at,
            }
            for detail in details
        ]
        seats = []
        for detail in details:
            for side, side_seats in (("buy", detail.seats_buy), ("sell", detail.seats_sell)):
                for rank, seat in enumerate(side_seats, start=1):
                    seats.append(
                        {
                            "trade_date": trade_date,
                            "code": detail.code,
                            "side": side,
                            "rank": rank,
                            "seat_name": seat.name,
                            "seat_type": seat.seat_type,
                            "buy": seat.buy,
                            "sell": seat.sell,
                            "net": seat.net,
                            "ingested_at": ingested_at,
                        }
                    )
        await self._session.execute(insert(LhbRecord).values(records))
        if seats:
            await self._session.execute(insert(LhbSeatRow).values(seats))
        return len(records), len(seats)

    async def upsert_zt_reasons(self, rows, *, ingested_at: datetime) -> int:
        """涨停原因：reason 原样整串，tags 存 jsonb；按 (trade_date, code) 幂等。"""
        if not rows:
            return 0
        table = ZtReason
        values = [
            {
                "trade_date": row.trade_date,
                "code": row.code,
                "name": row.name,
                "reason": row.reason,
                "tags": list(row.tags),
                "limit_up_type": row.limit_up_type,
                "high_days": row.high_days,
                "first_seal": row.first_seal,
                "source": row.source,
                "ingested_at": ingested_at,
                "updated_at": ingested_at,
            }
            for row in rows
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.trade_date, table.code],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in chunk[0]
                    if col not in ("trade_date", "code")
                },
            )
            await self._session.execute(stmt)
        return len(values)

    async def commit(self) -> None:
        await self._session.commit()
