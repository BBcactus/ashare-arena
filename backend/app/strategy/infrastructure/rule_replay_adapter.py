"""策略规则回放门槛适配器：把 analysis 的 636 盘中回放用例接到 strategy 端口。

只读：调用既有 `RunIntradayReplay`，经工厂注入 `RuleReplayStrategy`（analysis 不 import strategy）。
本适配器不复制回放规则、不写任何表（门槛记录由 `RecordReplayGate` 经仓储写入）。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from app.analysis.application.run_intraday_replay import RunIntradayReplay
from app.analysis.infrastructure.intraday_replay_repository import SqlIntradayReplayMarket
from app.analysis.infrastructure.screen_backtest_repository import SqlScreenBacktestMarket
from app.shared.kernel.result import ToolResult
from app.strategy.domain.rule_replay import RuleReplayStrategy


def build_rule_replay_strategy(
    rule_spec: Mapping[str, Any], spec_hash: str
) -> RuleReplayStrategy:
    """636 `rule_strategy_factory`：内联 spec + spec_hash → 纯函数策略。"""
    return RuleReplayStrategy(rule_spec, spec_hash)


class SqlRuleReplayRunner:
    """`RuleReplayPort` 实现：一次门槛请求共用一个只读 session。"""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        market = SqlIntradayReplayMarket(self._session)
        return await market.list_trading_days(start_date, end_date)

    async def execute(self, payload: Mapping[str, Any]) -> ToolResult:
        return await RunIntradayReplay(
            SqlIntradayReplayMarket(self._session),
            screen_market=SqlScreenBacktestMarket(self._session),
            rule_strategy_factory=build_rule_replay_strategy,
        ).execute(dict(payload))


__all__ = ["SqlRuleReplayRunner", "build_rule_replay_strategy"]
