"""`auction_frame` 保留期清理（S4，设计稿 `docs/design/auction-process-capture.md` §4.5）。

竞价过程帧一天约 30 帧 × 5500 只 ≈ 16.5 万行、25–40MB；它只服务「近一个月竞价
怎么走的」复盘，长期留表里会按 ≈10GB/年 线性膨胀。设计稿定的是「保留 30 个交易日
≈1.2GB 峰值」，长期只留每股每日摘要（`auction_frame_daily`，本片未建）。

- 按 `trade_date < today - retention_days` 删，与 `intraday-purge` /
  `sector-flow-tick-purge` 同一口径（自然日回推）。`retention_days=30` 自然日
  ≈20 个交易日，比设计稿的 30 交易日略短；要严格按 30 交易日保留，把
  `AUCTION_FRAME_RETENTION_DAYS` 调到 42 即可，代码不用改。
- 只删行，没有列级改写；重跑幂等（第二次删 0 行、不报错）。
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

#: 默认保留天数：设计稿 §4.5「30 个交易日 ≈1.2GB 峰值」的落地值（自然日近似）。
DEFAULT_RETENTION_DAYS = 30


class PurgeAuctionFrames:
    """删掉 `trade_date < today - retention_days` 的竞价过程帧。"""

    def __init__(
        self,
        repo: SyncRepository,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days 必须 >= 1，否则会把当天的帧也删掉")
        self._repo = repo
        self._retention_days = retention_days

    async def execute(self, *, today: date | None = None) -> ToolResult:
        cutoff = (today or trade_date_of(now_cn())) - timedelta(days=self._retention_days)
        deleted = await self._repo.delete_auction_frames_before(cutoff)
        await self._repo.commit()
        fact = {
            "retention_days": self._retention_days,
            "cutoff": cutoff.isoformat(),
            "deleted": deleted,
        }
        logger.info(
            "auction_frame 清理完成：cutoff=%s（保留 %d 天），删除 %d 行",
            cutoff,
            self._retention_days,
            deleted,
        )
        return ok(
            fact,
            evidence=f"DELETE FROM auction_frame WHERE trade_date < '{cutoff}'",
            as_of=now_cn(),
        )
