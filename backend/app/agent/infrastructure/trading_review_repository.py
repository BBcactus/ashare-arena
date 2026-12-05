"""交易复盘只读聚合（adapter）：成交 → 成绩 + 持仓 + 名次 + 基准。

**为什么跨域读**：复盘本来就是跨域只读聚合，端口在 agent/domain 只认「已经组装好的
当日事实」，具体表落在适配器里，应用层不见 trading / competition / marketdata 的模型。
competition 与 index 走 `table()` 投影（`CLAUDE.md` 的跨域只读口径），trading 的成交与
权益表由本适配器直接读——和 `calendar_repository.py` 同一个先例。

**缺数据写 gap，不当 0**：当日权益快照没生成、上一交易日没有基线、收盘价没采到、
榜单没写，都进 `gaps`；宁可在 payload 里说「算不出来」，也不拿 0 冒充「今天不赚不亏」。
"""
from __future__ import annotations

from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Date, Integer, Numeric, Text, Uuid, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.trading_review import (
    MAX_REVIEW_POSITIONS,
    MAX_REVIEW_TRADES,
    fill_rows,
    money_text,
    ratio,
)
from app.marketdata.domain.trading_days import previous_trading_day
from app.marketdata.infrastructure.models import KlineDaily, Security
from app.shared.kernel.time import combine_cn
from app.trading.domain.equity_daily import pnl_measures
from app.trading.infrastructure.models import (
    AccountEquityDaily,
    AgentAccountBinding,
    CapitalAccount,
    OmsPosition,
    OmsTrade,
)

#: 跨域只读投影：比赛榜单 / 赛事名 / 指数日线（只取需要的列，不 import 对方 ORM）。
_LEADERBOARD = table(
    "leaderboard_snapshot",
    column("contest_id", Integer),
    column("agent_id", Uuid),
    column("trade_date", Date),
    column("rank", Integer),
    column("return_pct", Numeric(10, 6)),
    column("equity", Numeric(20, 2)),
)
_CONTEST = table("contest", column("id", Integer), column("name", Text))
_INDEX_KLINE = table(
    "index_kline",
    column("code", Text),
    column("trade_date", Date),
    column("close", Numeric(20, 4)),
)

#: 沪深 300 在 `index_kline` 里的短键（`index_catalog.py`）。
BENCHMARK_KEY = "hs300"
BENCHMARK_NAME = "沪深300"

#: 回撤窗口：近 60 个交易日（按自然日多取一点再截断）。
DRAWDOWN_TRADING_DAYS = 60
_DRAWDOWN_LOOKBACK_DAYS = 110


class SqlTradingReviewRepository:
    """`TradingReviewPort` 的实现。只读，不 commit。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def agents_with_trades(
        self, day: date, agent_ids: list[UUID]
    ) -> list[UUID]:
        if not agent_ids:
            return []
        start = combine_cn(day, time.min)
        end = combine_cn(day + timedelta(days=1), time.min)
        rows = (
            await self._session.execute(
                select(AgentAccountBinding.agent_id)
                .join(
                    OmsTrade,
                    OmsTrade.account_id == AgentAccountBinding.account_id,
                )
                .where(
                    AgentAccountBinding.agent_id.in_(agent_ids),
                    AgentAccountBinding.revoked_at.is_(None),
                    OmsTrade.traded_at >= start,
                    OmsTrade.traded_at < end,
                )
                .distinct()
            )
        ).all()
        return [row[0] for row in rows]

    async def review_for_agents(
        self, agent_ids: list[UUID], day: date
    ) -> list[dict[str, Any]]:
        if not agent_ids:
            return []
        binding_rows = (
            await self._session.execute(
                select(AgentAccountBinding.agent_id, AgentAccountBinding.account_id).where(
                    AgentAccountBinding.agent_id.in_(agent_ids),
                    AgentAccountBinding.revoked_at.is_(None),
                )
            )
        ).all()
        by_agent: dict[UUID, list[UUID]] = {}
        for agent_id, account_id in binding_rows:
            by_agent.setdefault(agent_id, []).append(account_id)
        account_ids = [account_id for ids in by_agent.values() for account_id in ids]
        if not account_ids:
            return []

        accounts = (
            await self._session.execute(
                select(CapitalAccount)
                .where(CapitalAccount.id.in_(account_ids))
                .order_by(CapitalAccount.creation_order)
            )
        ).scalars().all()
        account_names = {account.id: account.name for account in accounts}
        account_ids = [account.id for account in accounts]
        if not account_ids:
            return []

        # 全量成交用于含费移动加权成本；当日明细只取上海日界内的行。
        trades = (
            await self._session.execute(
                select(OmsTrade)
                .where(OmsTrade.account_id.in_(account_ids))
                .order_by(OmsTrade.traded_at, OmsTrade.id)
            )
        ).scalars().all()
        positions = (
            await self._session.execute(
                select(OmsPosition)
                .where(OmsPosition.account_id.in_(account_ids))
                .order_by(OmsPosition.code)
            )
        ).scalars().all()

        codes = {trade.code for trade in trades} | {pos.code for pos in positions}
        names = (
            dict(
                (
                    await self._session.execute(
                        select(Security.code, Security.name).where(
                            Security.code.in_(sorted(codes))
                        )
                    )
                ).all()
            )
            if codes
            else {}
        )
        prices = (
            dict(
                (
                    await self._session.execute(
                        select(KlineDaily.code, KlineDaily.close).where(
                            KlineDaily.code.in_(sorted(codes)),
                            KlineDaily.trade_date == day,
                        )
                    )
                ).all()
            )
            if codes
            else {}
        )

        prior_day = previous_trading_day(day)
        equity_rows = (
            await self._session.execute(
                select(
                    AccountEquityDaily.account_id,
                    AccountEquityDaily.trade_date,
                    AccountEquityDaily.equity_close,
                    AccountEquityDaily.cash_close,
                    AccountEquityDaily.net_flow,
                ).where(
                    AccountEquityDaily.account_id.in_(account_ids),
                    AccountEquityDaily.trade_date >= day - timedelta(
                        days=_DRAWDOWN_LOOKBACK_DAYS
                    ),
                    AccountEquityDaily.trade_date <= day,
                )
            )
        ).all()
        equity_by_account: dict[UUID, list[Any]] = {}
        for row in equity_rows:
            equity_by_account.setdefault(row.account_id, []).append(row)

        ranks = await self._ranks(agent_ids, day)
        benchmark, benchmark_gap = await self._benchmark(day)
        fills = fill_rows(trades, day, names)

        out: list[dict[str, Any]] = []
        for agent_id in agent_ids:
            agent_accounts = [aid for aid in by_agent.get(agent_id, []) if aid in account_names]
            if not agent_accounts:
                continue
            gaps: list[str] = []
            account_rows: list[dict[str, Any]] = []
            day_snapshots: dict[UUID, Any] = {}
            prev_snapshots: dict[UUID, Any] = {}
            for account_id in agent_accounts:
                snapshots = {
                    row.trade_date: row for row in equity_by_account.get(account_id, [])
                }
                today = snapshots.get(day)
                if today is not None:
                    day_snapshots[account_id] = today
                prior = snapshots.get(prior_day)
                if prior is not None:
                    prev_snapshots[account_id] = prior
                account_gaps: list[str] = []
                pnl: dict[str, Any] | None = None
                if today is None:
                    account_gaps.append("当日尚未生成日终权益快照（equity-close 15:40 之后才有）")
                elif prior is None:
                    account_gaps.append("缺少上一交易日权益，该账户当日收益算不出来")
                else:
                    measures = pnl_measures(prior.equity_close, today.equity_close, today.net_flow)
                    pnl = {
                        "amount_ex_flow": money_text(measures.amount_ex_flow),
                        "return_pct": ratio(measures.pct_ex_flow),
                        "amount_net": money_text(measures.amount_net),
                        "pct_net": ratio(measures.pct_net),
                    }
                account_rows.append(
                    {
                        "account_id": str(account_id),
                        "name": account_names.get(account_id),
                        "equity_close": money_text(today.equity_close) if today else None,
                        "cash_close": money_text(today.cash_close) if today else None,
                        "pnl": pnl,
                        "gaps": account_gaps,
                    }
                )
                gaps.extend(account_gaps)

            performance = self._performance(
                agent_accounts, day_snapshots, prev_snapshots, gaps
            )
            drawdown = self._drawdown(
                agent_accounts, equity_by_account, day, account_names, gaps
            )
            agent_fills = [
                row
                for row in fills
                if str(row["account_id"]) in {str(aid) for aid in agent_accounts}
            ]
            if len(agent_fills) > MAX_REVIEW_TRADES:
                gaps.append(
                    f"成交明细共 {len(agent_fills)} 笔，本条只带最近 {MAX_REVIEW_TRADES} 笔，"
                    "其余用 `trade_list` 查"
                )
                agent_fills = agent_fills[-MAX_REVIEW_TRADES:]

            agent_positions: list[dict[str, Any]] = []
            for position in positions:
                if position.account_id not in agent_accounts or position.qty_total <= 0:
                    continue
                close = prices.get(position.code)
                if close is None:
                    close = position.last_price
                    gaps.append(f"{position.code} 缺少 {day} 收盘价，持仓市值用最近成交价估算")
                market_value = (close * position.qty_total).quantize(Decimal("0.01"))
                floating = ((close - position.cost_price) * position.qty_total).quantize(
                    Decimal("0.01")
                )
                agent_positions.append(
                    {
                        "account_id": str(position.account_id),
                        "code": position.code,
                        "name": names.get(position.code),
                        "qty": position.qty_total,
                        "available_qty": position.qty_available,
                        "cost_price": money_text(position.cost_price),
                        "close_price": money_text(close),
                        "market_value": money_text(market_value),
                        "unrealized_pnl": money_text(floating),
                        "unrealized_pct": ratio(floating / (position.cost_price * position.qty_total))
                        if position.cost_price > 0
                        else None,
                    }
                )
            if len(agent_positions) > MAX_REVIEW_POSITIONS:
                gaps.append(
                    f"持仓共 {len(agent_positions)} 只，本条只带前 {MAX_REVIEW_POSITIONS} 只，"
                    "其余用 `position_query` 查"
                )
                agent_positions = agent_positions[:MAX_REVIEW_POSITIONS]

            out.append(
                {
                    "agent_id": str(agent_id),
                    "trade_date": day.isoformat(),
                    "performance": performance,
                    "drawdown": drawdown,
                    "benchmark": benchmark,
                    "excess_pct": _excess(performance.get("return_pct"), benchmark.get("change_pct")),
                    "accounts": account_rows,
                    "trades": agent_fills,
                    "positions": agent_positions,
                    "ranks": [row for row in ranks if row["agent_id"] == str(agent_id)],
                    "gaps": list(dict.fromkeys(gaps + ([benchmark_gap] if benchmark_gap else []))),
                    "source": (
                        "成交=oms_trade；收益=account_equity_daily（剔除出入金）；"
                        "持仓=oms_position + 当日不复权收盘价；"
                        "名次=leaderboard_snapshot；基准=index_kline hs300"
                    ),
                }
            )
        return out

    def _performance(
        self,
        account_ids: list[UUID],
        day_snapshots: dict[UUID, Any],
        prev_snapshots: dict[UUID, Any],
        gaps: list[str],
    ) -> dict[str, Any]:
        counted = [aid for aid in account_ids if aid in day_snapshots and aid in prev_snapshots]
        total_equity = sum(
            (day_snapshots[aid].equity_close for aid in account_ids if aid in day_snapshots),
            Decimal(0),
        )
        if not counted:
            return {
                "equity_close": money_text(total_equity) if day_snapshots else None,
                "return_pct": None,
                "amount_ex_flow": None,
                "amount_net": None,
                "source": "日终权益快照（剔除出入金）",
            }
        prev = sum((prev_snapshots[aid].equity_close for aid in counted), Decimal(0))
        close = sum((day_snapshots[aid].equity_close for aid in counted), Decimal(0))
        flow = sum((day_snapshots[aid].net_flow for aid in counted), Decimal(0))
        measures = pnl_measures(prev, close, flow)
        missing = [aid for aid in account_ids if aid in day_snapshots and aid not in prev_snapshots]
        if missing:
            gaps.append(
                f"{len(missing)} 个账户缺少上一交易日权益，未计入当日收益率（新开户当日按空基线处理）"
            )
        return {
            "equity_close": money_text(total_equity),
            "return_pct": ratio(measures.pct_ex_flow),
            "amount_ex_flow": money_text(measures.amount_ex_flow),
            "amount_net": money_text(measures.amount_net),
            "source": "日终权益快照（剔除出入金）",
        }

    def _drawdown(
        self,
        account_ids: list[UUID],
        equity_by_account: dict[UUID, list[Any]],
        day: date,
        account_names: dict[UUID, str],
        gaps: list[str],
    ) -> dict[str, Any]:
        worst: tuple[Decimal, UUID] | None = None
        for account_id in account_ids:
            rows = [row for row in equity_by_account.get(account_id, []) if row.trade_date <= day]
            if not rows:
                continue
            rows = rows[-DRAWDOWN_TRADING_DAYS:]
            peak = max(row.equity_close for row in rows)
            if peak <= 0:
                continue
            current = rows[-1].equity_close
            value = (current - peak) / peak
            if worst is None or value < worst[0]:
                worst = (value, account_id)
        if worst is None:
            gaps.append("缺日终权益历史，回撤算不出来")
            return {"pct": None, "account_id": None, "account_name": None, "basis": ""}
        return {
            "pct": ratio(worst[0]),
            "account_id": str(worst[1]),
            "account_name": account_names.get(worst[1]),
            "basis": f"该账户日终权益相对近 {DRAWDOWN_TRADING_DAYS} 个交易日高点的回撤；取最差账户",
        }

    async def _ranks(self, agent_ids: list[UUID], day: date) -> list[dict[str, Any]]:
        rows = (
            await self._session.execute(
                select(
                    _LEADERBOARD.c.agent_id,
                    _LEADERBOARD.c.contest_id,
                    _LEADERBOARD.c.rank,
                    _LEADERBOARD.c.return_pct,
                    _LEADERBOARD.c.equity,
                    _CONTEST.c.name,
                )
                .select_from(
                    _LEADERBOARD.join(_CONTEST, _CONTEST.c.id == _LEADERBOARD.c.contest_id)
                )
                .where(
                    _LEADERBOARD.c.trade_date == day,
                    _LEADERBOARD.c.agent_id.in_(agent_ids),
                )
                .order_by(_LEADERBOARD.c.rank)
            )
        ).all()
        if not rows:
            return []
        totals: dict[int, int] = dict(
            (
                await self._session.execute(
                    select(_LEADERBOARD.c.contest_id, func.count())
                    .where(_LEADERBOARD.c.trade_date == day)
                    .group_by(_LEADERBOARD.c.contest_id)
                )
            ).all()
        )
        return [
            {
                "agent_id": str(row.agent_id),
                "contest_id": row.contest_id,
                "contest_name": row.name,
                "rank": row.rank,
                "total_entries": totals.get(row.contest_id),
                "return_pct": float(row.return_pct) if row.return_pct is not None else None,
                "equity": money_text(row.equity) if row.equity is not None else None,
            }
            for row in rows
        ]

    async def _benchmark(self, day: date) -> tuple[dict[str, Any], str | None]:
        rows = (
            await self._session.execute(
                select(_INDEX_KLINE.c.trade_date, _INDEX_KLINE.c.close)
                .where(
                    _INDEX_KLINE.c.code == BENCHMARK_KEY,
                    _INDEX_KLINE.c.trade_date <= day,
                )
                .order_by(_INDEX_KLINE.c.trade_date.desc())
                .limit(2)
            )
        ).all()
        if not rows or rows[0].trade_date != day or rows[0].close is None:
            return (
                {
                    "key": BENCHMARK_KEY,
                    "name": BENCHMARK_NAME,
                    "close": None,
                    "change_pct": None,
                },
                f"{BENCHMARK_NAME}当日日线未采集，基准与超额收益算不出来",
            )
        close = Decimal(rows[0].close)
        change = None
        if len(rows) > 1 and rows[1].close:
            previous = Decimal(rows[1].close)
            if previous > 0:
                change = (close - previous) / previous
        return (
            {
                "key": BENCHMARK_KEY,
                "name": BENCHMARK_NAME,
                "close": money_text(close),
                "change_pct": ratio(change),
            },
            None if change is not None else f"{BENCHMARK_NAME}缺少上一交易日收盘，基准涨跌算不出来",
        )


def _excess(return_pct: float | None, benchmark_pct: float | None) -> float | None:
    if return_pct is None or benchmark_pct is None:
        return None
    return round(return_pct - benchmark_pct, 6)
