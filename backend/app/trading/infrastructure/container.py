"""trading 领域的容器：把 domain 端口接到 marketdata 与 SQLAlchemy 适配器上。"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal

from app.analysis.infrastructure.limit_up_history_repository import (
    SqlLimitUpHistorySessionMarket,
)
from app.core.config import Settings
from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.infra.db import session_scope
from app.shared.kernel.task_run import TaskRunWriterPort
from app.strategy.infrastructure.strategy_execution_guard import SqlStrategyExecutionGuard
from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard
from app.trading.application.matching import OrderMatcher
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.infrastructure.identity_adapter import SqlAgentProfileAdapter
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter
from app.trading.infrastructure.quote_identity import (
    QuoteIdentityGuard,
    QuoteIdentityPolicy,
    SqlCloseAnchor,
)
from app.trading.infrastructure.scene_memory import SqlSceneMemorySessionReader
from app.trading.infrastructure.sql_repository import (
    SqlTradingRepository,
)


@asynccontextmanager
async def _guarded_repo_scope() -> AsyncIterator[SqlTradingRepository]:
    """一个独立事务 + 试验预算守卫的仓储（下单/撮合/保护触发共用）。"""
    async with session_scope() as session:
        yield SqlTradingRepository(
            session,
            trial_guard=SqlTrialBudgetGuard(session),
            strategy_guard=SqlStrategyExecutionGuard(session),
        )


@dataclass
class TradingContainer:
    settings: Settings
    market: MarketDataMarketAdapter
    matcher: OrderMatcher
    trigger_engine: TriggerEngine
    #: principal → agent 档案（熔断巡检要 agent_id + 该 agent 的 mandate 阈值）
    agents: SqlAgentProfileAdapter
    #: 买单前 agent 规则 `require_limit_up_within` 用的只读历史涨停事实端口
    limit_up_history: SqlLimitUpHistorySessionMarket
    #: 买入前检查习惯（机械记忆）的只读场景端口
    scene_memory: SqlSceneMemorySessionReader

    @classmethod
    def build(
        cls,
        settings: Settings,
        marketdata: MarketDataContainer,
        *,
        matcher_task_enabled: bool = True,
        task_run_history: TaskRunWriterPort | None = None,
    ) -> TradingContainer:
        quote_guard = QuoteIdentityGuard(
            policy=QuoteIdentityPolicy(
                enabled=settings.quote_identity_enabled,
                max_prev_close_deviation=Decimal(
                    str(settings.quote_identity_max_prev_close_deviation)
                ),
            ),
            anchor=SqlCloseAnchor(session_scope),
        )
        market = MarketDataMarketAdapter(
            marketdata,
            depth_port=marketdata.depth_port,
            quote_guard=quote_guard,
        )
        trigger_engine = TriggerEngine(
            _guarded_repo_scope,
            market,
            settings,
            calendar=marketdata.calendar,
        )
        matcher = OrderMatcher(
            repo_scope=_guarded_repo_scope,
            market=market,
            settings=settings,
            calendar=marketdata.calendar,
            history=task_run_history,
            task_enabled=matcher_task_enabled,
            trigger_engine=trigger_engine,
        )
        return cls(
            settings=settings,
            market=market,
            matcher=matcher,
            trigger_engine=trigger_engine,
            agents=SqlAgentProfileAdapter(),
            limit_up_history=SqlLimitUpHistorySessionMarket(),
            scene_memory=SqlSceneMemorySessionReader(),
        )

    @asynccontextmanager
    async def repo_scope(self) -> AsyncIterator[SqlTradingRepository]:
        async with _guarded_repo_scope() as repo:
            yield repo

    async def start(self) -> None:
        await self.matcher.start()

    async def stop(self) -> None:
        await self.matcher.stop()
