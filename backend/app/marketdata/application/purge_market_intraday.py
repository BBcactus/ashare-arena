"""`market_intraday` 保留期清理（item 148）。

盘中情绪快照每 3 分钟一行，一天约 80 行；它只服务「当日 / 近几周盘面回看」，全历史留着
只会线性膨胀。owner 决定保留 90 天（`settings.market_intraday_retention_days`），
每天 16:35 清一次（排在 16:30 `data-freshness` 之后，避开收盘采集）。

- 按 `trade_date < today - retention_days` 删，重跑幂等（第二次删 0 行）；
- `asyncio.CancelledError` 继续抛：调度器靠它把被打断的清理记成 error，
  本用例不捕获任何异常，也不把它包成 `missing`；
- 删除条数进返回值的 fact（调度器原样写进 `task_run`），同时打一条 info 日志。
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

from app.marketdata.domain.ports import SyncRepository
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, trade_date_of

logger = logging.getLogger(__name__)

#: 默认保留天数。90 天 ≈ 一个季度，够复盘「上一轮周期怎么走的」。
DEFAULT_RETENTION_DAYS = 90


class PurgeMarketIntraday:
    """删掉 `trade_date < today - retention_days` 的盘中快照。"""

    def __init__(
        self,
        repo: SyncRepository,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days 必须 >= 1，否则会把当天的快照也删掉")
        self._repo = repo
        self._retention_days = retention_days

    async def execute(self, *, today: date | None = None) -> ToolResult:
        cutoff = (today or trade_date_of(now_cn())) - timedelta(days=self._retention_days)
        deleted = await self._repo.delete_market_intraday_before(cutoff)
        await self._repo.commit()
        fact = {
            "retention_days": self._retention_days,
            "cutoff": cutoff.isoformat(),
            "deleted": deleted,
        }
        logger.info(
            "market_intraday 清理完成：cutoff=%s（保留 %d 天），删除 %d 行",
            cutoff,
            self._retention_days,
            deleted,
        )
        return ok(
            fact,
            evidence=f"DELETE FROM market_intraday WHERE trade_date < '{cutoff}'",
            as_of=now_cn(),
        )
