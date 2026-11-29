"""`sector_flow_tick` 保留期清理（item 270）。

盘中逐只资金流快照一天约 48 拍 × 5570 只 ≈ 27 万行：它是「截至当前」板块水位的原始材料，
但盘后再看意义不大（收盘 `sector_daily` 才是定格口径），全历史留着只会线性膨胀。
owner 定的策略与对拍留档一致——只留最近几天，默认 5 天
（`settings.sector_flow_tick_retention_days`），每天 16:36 清一次。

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

#: 默认保留天数：盘中水位只服务「当天 + 最近几个交易日复盘」，5 天够对拍用。
DEFAULT_RETENTION_DAYS = 5


class PurgeSectorFlowTicks:
    """删掉 `trade_date < today - retention_days` 的盘中逐只资金流快照。"""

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
        deleted = await self._repo.delete_sector_flow_ticks_before(cutoff)
        await self._repo.commit()
        fact = {
            "retention_days": self._retention_days,
            "cutoff": cutoff.isoformat(),
            "deleted": deleted,
        }
        logger.info(
            "sector_flow_tick 清理完成：cutoff=%s（保留 %d 天），删除 %d 行",
            cutoff,
            self._retention_days,
            deleted,
        )
        return ok(
            fact,
            evidence=f"DELETE FROM sector_flow_tick WHERE trade_date < '{cutoff}'",
            as_of=now_cn(),
        )
