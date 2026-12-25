"""策略试验评价的回放适配器：把 analysis 的盘中回放用例接到 strategy 应用端口。

只读：调用现有 `RunIntradayReplay`（PR #462 item 636），不复制回放规则、不写表。
回放参数/数据不足时由上层显式记为 `gaps`，不伪造指标。
"""

from __future__ import annotations

from typing import Any

from app.analysis.application.run_intraday_replay import RunIntradayReplay
from app.analysis.infrastructure.intraday_replay_repository import SqlIntradayReplayMarket
from app.analysis.infrastructure.screen_backtest_repository import SqlScreenBacktestMarket
from app.shared.kernel.result import ToolResult


class IntradayReplayRunner:
    """`ReplayRunnerPort` 实现：一次评价请求共用一个 session（只读）。"""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def execute(self, payload: Any) -> ToolResult:
        return await RunIntradayReplay(
            SqlIntradayReplayMarket(self._session),
            screen_market=SqlScreenBacktestMarket(self._session),
        ).execute(payload)
