"""ST 历史区间写入用例（选股 S1，设计 §4.3）。

`dim_stock_status_history` 存「某只票在 `[start_date, end_date]`（两端都含）期间是否 ST」。
本用例只负责把「本次观测到的 (name, is_st)」翻译成区间操作所需的参数，真正的
「先关旧再开新 / 同一观测日原地纠正」在仓储里一次事务完成（见
`SqlSyncRepository.apply_stock_status_history`）。

为什么要单独的用例而不是把逻辑塞进两个采集器：
- 08:30 的 `security-status`（风险警示板快照）与 15:06 的 `security-master`（全市场）
  拿到的是同一份 `(code, name, is_st)`，写区间的规则必须只有一份；
- 上一交易日必须按交易日历回溯（`previous_trading_day`），不是 `-1 day`——春节/周末
  连休时用 `-1 day` 会把旧区间关在非交易日，点查出现空洞。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime

from app.marketdata.domain.models import StockStatusHistoryResult, StockStatusObservation
from app.marketdata.domain.ports import SyncRepository
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.kernel.time import now_utc


class SyncStockStatusHistory:
    """把观测到的名称/ST 状态合并进历史区间（不 commit，由调用方统一提交）。"""

    def __init__(self, repo: SyncRepository) -> None:
        self._repo = repo

    async def execute(
        self,
        observations: Sequence[StockStatusObservation],
        *,
        trade_date: date,
        source: str = "observed",
        observed_at: datetime | None = None,
        ingested_at: datetime | None = None,
    ) -> StockStatusHistoryResult:
        if not observations:
            return StockStatusHistoryResult()
        moment = observed_at or now_utc()
        return await self._repo.apply_stock_status_history(
            observations,
            trade_date=trade_date,
            previous_trade_date=previous_trading_day(trade_date),
            source=source,
            observed_at=moment,
            ingested_at=ingested_at or moment,
        )
