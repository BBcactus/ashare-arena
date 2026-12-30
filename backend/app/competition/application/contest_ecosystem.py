"""养蛊生态评估服务（Phase 4）。

`EvaluateContestEcosystem`：
1. 读赛事 active entries（只评估 active，已淘汰/退赛不再参与）；
2. 只读真实账户数据：`account_equity_daily`、`leaderboard_snapshot`（回退）、`oms_trade`（成交笔数）；
3. 纯函数 `assign_ecosystem` 算相对排名 / pool / tier / 建议资源倍率 / 探索配额；
4. 幂等写入 `contest_ecosystem_snapshot`（同 `(contest_id, agent_id, trade_date)` upsert）。

**不修改** `capital_account` 的金额、规则或已发生排名；`apply_resources` 只额外输出
一份人工确认用的资源调整建议（`applied=false`），真实注资需 owner 线下/另行走独立流程。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.competition.domain.ecosystem import (
    ECOSYSTEM_CONFIG_VERSION,
    EcosystemAssignment,
    EcosystemCandidate,
    assign_ecosystem,
    metrics_definition,
    normalize_ecosystem_config,
)
from app.competition.domain.models import EntryStatus
from app.competition.infrastructure.ecosystem_repository import SqlContestEcosystemRepository
from app.competition.infrastructure.models import ContestEcosystemSnapshot
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.kernel.errors import NotFound
from app.shared.kernel.time import combine_cn, now_cn, to_cn

NOT_APPLIED_NOTE = "仅建议：不修改 capital_account 真实资金/规则/已有排名"


def snapshot_to_item(row: ContestEcosystemSnapshot) -> dict[str, Any]:
    return {
        "agent_id": str(row.agent_id),
        "trade_date": row.trade_date.isoformat(),
        "rank": row.rank,
        "risk_adjusted_score": row.risk_adjusted_score,
        "return_pct": row.return_pct,
        "max_drawdown": row.max_drawdown,
        "volatility": row.volatility,
        "trades_count": row.trades_count,
        "pool": row.pool,
        "tier": row.tier,
        "resource_multiplier": row.resource_multiplier,
        "exploration_quota": row.exploration_quota,
        "reasons": list(row.reasons or []),
        "metrics": dict(row.metrics or {}),
        "config_version": row.config_version,
        "algorithm_version": row.algorithm_version,
    }


def _assignment_item(
    assignment: EcosystemAssignment,
    *,
    trade_date: date,
    metrics: dict[str, Any],
    config_version: int,
    algorithm_version: str,
) -> dict[str, Any]:
    return {
        "agent_id": assignment.agent_id,
        "account_id": assignment.account_id,
        "trade_date": trade_date.isoformat(),
        "rank": assignment.rank,
        "risk_adjusted_score": assignment.risk_adjusted_score,
        "return_pct": assignment.return_pct,
        "max_drawdown": assignment.max_drawdown,
        "volatility": assignment.volatility,
        "trades_count": assignment.trades_count,
        "pool": assignment.pool,
        "tier": assignment.tier,
        "resource_multiplier": assignment.resource_multiplier,
        "exploration_quota": assignment.exploration_quota,
        "reasons": list(assignment.reasons),
        "metrics": metrics,
        "config_version": config_version,
        "algorithm_version": algorithm_version,
    }


class EvaluateContestEcosystem:
    def __init__(
        self,
        repo: SqlContestRepository,
        ecosystem: SqlContestEcosystemRepository,
    ) -> None:
        self.repo = repo
        self.ecosystem = ecosystem

    async def execute(
        self,
        contest_id: int,
        *,
        trade_date: date | None = None,
        now: datetime | None = None,
        commit: bool = True,
        persist: bool = True,
        apply_resources: bool = False,
    ) -> dict[str, Any]:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound("赛事不存在")
        cfg = normalize_ecosystem_config((contest.params or {}).get("ecosystem"))
        day = trade_date or to_cn(now or now_cn()).date()
        if not cfg["enabled"]:
            return {
                "contest_id": contest_id,
                "trade_date": day.isoformat(),
                "enabled": False,
                "skipped": True,
                "reason": "ecosystem.enabled=false",
                "algorithm_version": cfg["algorithm_version"],
                "config_version": ECOSYSTEM_CONFIG_VERSION,
                "items": [],
                "count": 0,
                "persisted": False,
                "resource_plan": [],
                "applied": False,
                "notes": ["生态评估已在赛事 params.ecosystem.enabled 中关闭，未写入快照"],
            }

        entries = await self.repo.list_entries(contest_id)
        active = [entry for entry in entries if entry.status == EntryStatus.ACTIVE]
        account_ids = [
            UUID(str(entry.account_id)) for entry in active if entry.account_id is not None
        ]
        agent_ids = list({UUID(str(entry.agent_id)) for entry in active})

        window_days = int(cfg["evaluation_window_days"])
        window_start = day - timedelta(days=window_days)
        window_start_dt = combine_cn(window_start, time(0, 0))
        window_end_dt = combine_cn(day + timedelta(days=1), time(0, 0))

        equity_series = await self.ecosystem.load_equity_series(
            account_ids, start=window_start, end=day
        )
        leaderboard_series = await self.ecosystem.load_leaderboard_series(
            contest_id, agent_ids, start=window_start, end=day
        )
        trade_counts = await self.ecosystem.count_trades(
            account_ids, start_dt=window_start_dt, end_dt=window_end_dt
        )
        accounts = await self.ecosystem.load_capital_accounts(account_ids)

        candidates: list[EcosystemCandidate] = []
        for entry in active:
            agent_uuid = UUID(str(entry.agent_id))
            account_uuid = (
                UUID(str(entry.account_id)) if entry.account_id is not None else None
            )
            series: list[tuple[date, Decimal]] = []
            fallback_return: Decimal | None = None
            data_source = "none"
            if account_uuid is not None and equity_series.get(account_uuid):
                series = list(equity_series[account_uuid])
                data_source = "account_equity_daily"
            elif leaderboard_series.get(agent_uuid):
                lb = leaderboard_series[agent_uuid]
                series = [(d, equity) for d, equity, _ in lb]
                fallback_return = lb[-1][2]
                data_source = "leaderboard_snapshot"
            elif account_uuid is not None and account_uuid in accounts:
                base = accounts[account_uuid]["initial_capital"]
                series = [(day, base)]
                data_source = "capital_account"
            equity = series[-1][1] if series else Decimal(0)
            candidates.append(
                EcosystemCandidate(
                    agent_id=str(entry.agent_id),
                    account_id=str(account_uuid) if account_uuid is not None else None,
                    joined_at=entry.joined_at,
                    equity_series=tuple(series),
                    fallback_return_pct=fallback_return,
                    equity=equity,
                    trades_count=int(trade_counts.get(account_uuid, 0))
                    if account_uuid is not None
                    else 0,
                    data_source=data_source,
                    window_start=window_start,
                    window_end=day,
                )
            )

        assignments = assign_ecosystem(candidates, cfg, trade_date=day)
        candidates_by_agent = {c.agent_id: c for c in candidates}
        min_trades = int(cfg["min_sample_trades"])
        items: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        for assignment in assignments:
            cand = candidates_by_agent[assignment.agent_id]
            metrics_payload = {
                "algorithm_version": cfg["algorithm_version"],
                "window_days": window_days,
                "window_start": window_start.isoformat(),
                "window_end": day.isoformat(),
                "equity_points": len(cand.equity_series),
                "data_source": cand.data_source,
                "sample_sufficient": cand.trades_count >= min_trades,
                "score_formula": "return_pct / (volatility + max_drawdown + 0.01)",
                "risk_adjust_epsilon": 0.01,
                "metrics_definition": metrics_definition(),
            }
            items.append(
                _assignment_item(
                    assignment,
                    trade_date=day,
                    metrics=metrics_payload,
                    config_version=ECOSYSTEM_CONFIG_VERSION,
                    algorithm_version=cfg["algorithm_version"],
                )
            )
            rows.append(
                {
                    "contest_id": contest_id,
                    "agent_id": UUID(assignment.agent_id),
                    "trade_date": day,
                    "rank": assignment.rank,
                    "risk_adjusted_score": assignment.risk_adjusted_score,
                    "return_pct": assignment.return_pct,
                    "max_drawdown": assignment.max_drawdown,
                    "volatility": assignment.volatility,
                    "trades_count": assignment.trades_count,
                    "pool": assignment.pool,
                    "tier": assignment.tier,
                    "resource_multiplier": assignment.resource_multiplier,
                    "exploration_quota": assignment.exploration_quota,
                    "reasons": list(assignment.reasons),
                    "metrics": metrics_payload,
                    "config_version": ECOSYSTEM_CONFIG_VERSION,
                    "algorithm_version": cfg["algorithm_version"],
                }
            )

        if persist:
            await self.ecosystem.upsert_snapshots(rows)
        if commit:
            await self.ecosystem.commit()

        resource_plan: list[dict[str, Any]] = []
        if apply_resources:
            for assignment in assignments:
                resource_plan.append(
                    {
                        "agent_id": assignment.agent_id,
                        "account_id": assignment.account_id,
                        "tier": assignment.tier,
                        "resource_multiplier": assignment.resource_multiplier,
                        "suggested_capital_ratio": assignment.resource_multiplier,
                        "applied": False,
                        "note": NOT_APPLIED_NOTE,
                    }
                )

        return {
            "contest_id": contest_id,
            "trade_date": day.isoformat(),
            "enabled": True,
            "skipped": False,
            "algorithm_version": cfg["algorithm_version"],
            "config_version": ECOSYSTEM_CONFIG_VERSION,
            "config": cfg,
            "metrics_definition": metrics_definition(),
            "items": items,
            "count": len(items),
            "persisted": bool(persist and rows),
            "resource_plan": resource_plan,
            "applied": False,
            "notes": [
                "资源倍率仅为建议；不修改 capital_account 真实资金、规则或已发生排名",
                "空仓 / 无成交的 agent 合法：收益、波动、回撤按 0 参与相对排名，不强制交易也不设最低成交笔数淘汰",
            ],
        }


class GetContestEcosystemLatest:
    def __init__(
        self,
        repo: SqlContestRepository,
        ecosystem: SqlContestEcosystemRepository,
    ) -> None:
        self.repo = repo
        self.ecosystem = ecosystem

    async def execute(self, contest_id: int) -> dict[str, Any]:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound("赛事不存在")
        cfg = normalize_ecosystem_config((contest.params or {}).get("ecosystem"))
        day = await self.ecosystem.latest_trade_date(contest_id)
        rows = (
            await self.ecosystem.list_snapshots(contest_id, trade_date=day)
            if day is not None
            else []
        )
        items = [snapshot_to_item(row) for row in rows]
        return {
            "contest_id": contest_id,
            "trade_date": day.isoformat() if day is not None else None,
            "enabled": cfg["enabled"],
            "algorithm_version": cfg["algorithm_version"],
            "config_version": ECOSYSTEM_CONFIG_VERSION,
            "config": cfg,
            "metrics_definition": metrics_definition(),
            "items": items,
            "count": len(items),
        }


class GetContestEcosystemHistory:
    def __init__(
        self,
        repo: SqlContestRepository,
        ecosystem: SqlContestEcosystemRepository,
    ) -> None:
        self.repo = repo
        self.ecosystem = ecosystem

    async def execute(
        self,
        contest_id: int,
        *,
        agent_id: UUID | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound("赛事不存在")
        rows = await self.ecosystem.list_history(
            contest_id, agent_id=agent_id, limit=limit
        )
        items = [snapshot_to_item(row) for row in rows]
        return {
            "contest_id": contest_id,
            "agent_id": str(agent_id) if agent_id is not None else None,
            "limit": limit,
            "items": items,
            "count": len(items),
        }
