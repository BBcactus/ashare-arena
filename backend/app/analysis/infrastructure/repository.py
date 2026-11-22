"""analysis 域仓储：读 marketdata 事实 + 读写 `candidates`。"""
from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.scoring import CandidateSource
from app.analysis.infrastructure.models import CandidateRow
from app.marketdata.infrastructure.models import (
    EmotionDaily,
    LhbStockStat,
    StockFlow,
    StockTheme,
    ZtPool,
)
from app.shared.kernel.time import to_cn


def _time_of(value: Any):
    """timestamptz → 北京时间 `time`；None 保留 None。"""
    return to_cn(value).time() if value is not None else None


class SqlCandidateSource:
    """装配某交易日打分所需的全部事实。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(self, trade_date: date) -> CandidateSource | None:
        max_board = await self._session.scalar(
            select(EmotionDaily.max_board).where(EmotionDaily.trade_date == trade_date)
        )
        if max_board is None:
            return None

        pool = (
            await self._session.execute(select(ZtPool).where(ZtPool.trade_date == trade_date))
        ).scalars().all()
        if not pool:
            return None

        flows = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(StockFlow).where(StockFlow.trade_date == trade_date)
                )
            ).scalars()
        }
        themes = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(StockTheme).where(StockTheme.trade_date == trade_date)
                )
            ).scalars()
        }
        lhbs = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(LhbStockStat).where(LhbStockStat.trade_date == trade_date)
                )
            ).scalars()
        }

        rows: list[dict[str, Any]] = []
        sector_counts: dict[str, int] = {}
        for stock in pool:
            theme = themes.get(stock.code)
            # zt_pool.sector 缺失时用个股题材里的行业兜底（题材表按代码+交易日一一对应）。
            sector = stock.sector or (theme.industry if theme else None)
            if sector:
                sector_counts[sector] = sector_counts.get(sector, 0) + 1

            flow = flows.get(stock.code)
            lhb = lhbs.get(stock.code)
            rows.append(
                {
                    "code": stock.code,
                    "name": stock.name,
                    "board_count": stock.limit_days,
                    "first_seal": _time_of(stock.first_limit_time),
                    "seal_amount": stock.seal_amount,
                    "seal_ratio": stock.seal_ratio,
                    "float_cap": stock.float_cap,
                    "break_count": stock.break_count,
                    "turnover_pct": stock.turnover_pct,
                    "sector": sector,
                    "themes": list(theme.themes or []) if theme else [],
                    "main_pct": flow.main_pct if flow else None,
                    "main_net": flow.main_net if flow else None,
                    "lhb": None
                    if lhb is None
                    else {
                        "inst_net_amt": lhb.inst_net_amt,
                        "north_net_amt": lhb.north_net_amt,
                        "active_net_amt": lhb.active_net_amt,
                        "normal_net_amt": lhb.normal_net_amt,
                    },
                }
            )

        # 板块家数按「全市场涨停」统计（含非主板/ST），口径与参考实现一致。
        return CandidateSource(
            max_board=int(max_board),
            sector_counts=sector_counts,
            rows=rows,
        )


class SqlCandidateRepository:
    """候选池读写。写入是「当日覆盖」：先删后插，保证幂等。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def replace(self, trade_date: date, items: list[dict[str, Any]]) -> int:
        await self._session.execute(delete(CandidateRow).where(CandidateRow.trade_date == trade_date))
        self._session.add_all(
            [CandidateRow(trade_date=trade_date, **item) for item in items]
        )
        await self._session.flush()
        return len(items)

    async def list(self, trade_date: date, role: str | None = None) -> list[dict[str, Any]]:
        stmt = select(CandidateRow).where(CandidateRow.trade_date == trade_date)
        if role:
            stmt = stmt.where(CandidateRow.role == role)
        stmt = stmt.order_by(
            CandidateRow.score.desc(), CandidateRow.board_count.desc(), CandidateRow.code
        )
        return [self._payload(row) for row in (await self._session.execute(stmt)).scalars()]

    async def get(self, trade_date: date, code: str) -> dict[str, Any] | None:
        row = await self._session.scalar(
            select(CandidateRow).where(
                CandidateRow.trade_date == trade_date, CandidateRow.code == code
            )
        )
        return self._payload(row) if row is not None else None

    async def latest_trade_date(self) -> date | None:
        return await self._session.scalar(select(func.max(CandidateRow.trade_date)))

    async def commit(self) -> None:
        await self._session.commit()

    @staticmethod
    def _payload(row: CandidateRow) -> dict[str, Any]:
        return {
            "trade_date": row.trade_date,
            "code": row.code,
            "name": row.name,
            "role": row.role,
            "score": row.score,
            "board_count": row.board_count,
            "sector": row.sector,
            "sector_zt": row.sector_zt,
            "seal_pct": row.seal_pct,
            "seal_amount": row.seal_amount,
            "break_count": row.break_count,
            "turnover": row.turnover,
            "float_cap": row.float_cap,
            "first_seal": row.first_seal.strftime("%H:%M:%S") if row.first_seal else None,
            "uniboard": row.uniboard,
            "dims": row.dims,
            "reasons": row.reasons,
            "engine_version": row.engine_version,
        }
