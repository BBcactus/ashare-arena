"""养蛊生态快照仓储：只读真实账户权益 / 真实成交，写 `contest_ecosystem_snapshot`。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.competition.infrastructure.models import ContestEcosystemSnapshot, LeaderboardSnapshot
from app.trading.infrastructure.models import AccountEquityDaily, CapitalAccount, OmsTrade


class SqlContestEcosystemRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def commit(self) -> None:
        await self.session.commit()

    async def load_equity_series(
        self,
        account_ids: Sequence[UUID],
        *,
        start: date,
        end: date,
    ) -> dict[UUID, list[tuple[date, Decimal]]]:
        """真实账户日权益序列（`account_equity_daily`），按日期升序。"""
        if not account_ids:
            return {}
        stmt = (
            select(
                AccountEquityDaily.account_id,
                AccountEquityDaily.trade_date,
                AccountEquityDaily.equity_close,
            )
            .where(
                AccountEquityDaily.account_id.in_(list(account_ids)),
                AccountEquityDaily.trade_date >= start,
                AccountEquityDaily.trade_date <= end,
            )
            .order_by(AccountEquityDaily.account_id, AccountEquityDaily.trade_date)
        )
        rows = (await self.session.execute(stmt)).all()
        series: dict[UUID, list[tuple[date, Decimal]]] = {}
        for account_id, trade_date, equity_close in rows:
            series.setdefault(account_id, []).append((trade_date, Decimal(equity_close)))
        return series

    async def load_leaderboard_series(
        self,
        contest_id: int,
        agent_ids: Sequence[UUID],
        *,
        start: date,
        end: date,
    ) -> dict[UUID, list[tuple[date, Decimal, Decimal]]]:
        """回退数据源：`leaderboard_snapshot` 的 (trade_date, equity, return_pct)。"""
        if not agent_ids:
            return {}
        stmt = (
            select(
                LeaderboardSnapshot.agent_id,
                LeaderboardSnapshot.trade_date,
                LeaderboardSnapshot.equity,
                LeaderboardSnapshot.return_pct,
            )
            .where(
                LeaderboardSnapshot.contest_id == contest_id,
                LeaderboardSnapshot.agent_id.in_(list(agent_ids)),
                LeaderboardSnapshot.trade_date >= start,
                LeaderboardSnapshot.trade_date <= end,
            )
            .order_by(LeaderboardSnapshot.agent_id, LeaderboardSnapshot.trade_date)
        )
        rows = (await self.session.execute(stmt)).all()
        series: dict[UUID, list[tuple[date, Decimal, Decimal]]] = {}
        for agent_id, trade_date, equity, return_pct in rows:
            series.setdefault(agent_id, []).append(
                (trade_date, Decimal(equity), Decimal(return_pct))
            )
        return series

    async def load_capital_accounts(
        self, account_ids: Sequence[UUID]
    ) -> dict[UUID, dict[str, Decimal]]:
        """真实账户本金 / 现金（用于无权益序列时的兜底与资源计划展示）。"""
        if not account_ids:
            return {}
        stmt = select(
            CapitalAccount.id,
            CapitalAccount.initial_capital,
            CapitalAccount.cash,
        ).where(CapitalAccount.id.in_(list(account_ids)))
        rows = (await self.session.execute(stmt)).all()
        return {
            account_id: {
                "initial_capital": Decimal(initial_capital),
                "cash": Decimal(cash),
            }
            for account_id, initial_capital, cash in rows
        }

    async def count_trades(
        self,
        account_ids: Sequence[UUID],
        *,
        start_dt: datetime,
        end_dt: datetime,
    ) -> dict[UUID, int]:
        """真实成交笔数（`oms_trade`，不含 dummy / 未撮合委托）。"""
        if not account_ids:
            return {}
        stmt = (
            select(OmsTrade.account_id, func.count(OmsTrade.id))
            .where(
                OmsTrade.account_id.in_(list(account_ids)),
                OmsTrade.traded_at >= start_dt,
                OmsTrade.traded_at < end_dt,
            )
            .group_by(OmsTrade.account_id)
        )
        rows = (await self.session.execute(stmt)).all()
        return {account_id: int(count) for account_id, count in rows}

    async def upsert_snapshots(self, rows: Sequence[dict]) -> None:
        """同一 (contest_id, agent_id, trade_date) 幂等 upsert。"""
        if not rows:
            return
        stmt = pg_insert(ContestEcosystemSnapshot).values(list(rows))
        update_cols = {
            "rank": stmt.excluded.rank,
            "risk_adjusted_score": stmt.excluded.risk_adjusted_score,
            "return_pct": stmt.excluded.return_pct,
            "max_drawdown": stmt.excluded.max_drawdown,
            "volatility": stmt.excluded.volatility,
            "trades_count": stmt.excluded.trades_count,
            "pool": stmt.excluded.pool,
            "tier": stmt.excluded.tier,
            "resource_multiplier": stmt.excluded.resource_multiplier,
            "exploration_quota": stmt.excluded.exploration_quota,
            "reasons": stmt.excluded.reasons,
            "metrics": stmt.excluded.metrics,
            "config_version": stmt.excluded.config_version,
            "algorithm_version": stmt.excluded.algorithm_version,
        }
        stmt = stmt.on_conflict_do_update(
            constraint="uq_contest_ecosystem_day", set_=update_cols
        )
        await self.session.execute(stmt)

    async def latest_trade_date(self, contest_id: int) -> date | None:
        stmt = select(func.max(ContestEcosystemSnapshot.trade_date)).where(
            ContestEcosystemSnapshot.contest_id == contest_id
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_snapshots(
        self, contest_id: int, *, trade_date: date | None = None
    ) -> list[ContestEcosystemSnapshot]:
        day = trade_date if trade_date is not None else await self.latest_trade_date(contest_id)
        if day is None:
            return []
        stmt = (
            select(ContestEcosystemSnapshot)
            .where(
                ContestEcosystemSnapshot.contest_id == contest_id,
                ContestEcosystemSnapshot.trade_date == day,
            )
            .order_by(ContestEcosystemSnapshot.rank, ContestEcosystemSnapshot.agent_id)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_history(
        self,
        contest_id: int,
        *,
        agent_id: UUID | None = None,
        limit: int = 200,
    ) -> list[ContestEcosystemSnapshot]:
        stmt = select(ContestEcosystemSnapshot).where(
            ContestEcosystemSnapshot.contest_id == contest_id
        )
        if agent_id is not None:
            stmt = stmt.where(ContestEcosystemSnapshot.agent_id == agent_id)
        stmt = stmt.order_by(
            ContestEcosystemSnapshot.trade_date.desc(),
            ContestEcosystemSnapshot.rank,
            ContestEcosystemSnapshot.agent_id,
        ).limit(limit)
        return list((await self.session.execute(stmt)).scalars().all())

    async def count_snapshots(self, contest_id: int, trade_date: date) -> int:
        stmt = select(func.count(ContestEcosystemSnapshot.id)).where(
            ContestEcosystemSnapshot.contest_id == contest_id,
            ContestEcosystemSnapshot.trade_date == trade_date,
        )
        return int((await self.session.execute(stmt)).scalar_one())
