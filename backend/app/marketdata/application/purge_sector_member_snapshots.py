"""`sector_member_snapshot` 保留期清理（数据一致性 P2-4）。

板块成分快照按观测日归档（`sector_member_snapshot_batch` 元数据 +
`sector_member_snapshot` 明细，FK 级联），只服务 as-of 历史筛选/回放；旧批次
永久累积（单日约 10 万行、日增线性）。默认保留 180 天
（`settings.sector_member_snapshot_retention_days`，约 26 个周更快照），每天
04:16 由 `sector-snapshot-purge` 清理：

- 删 `snapshot_date < today - retention_days` 的**整日批次**：先删明细，再删
  batch 元数据（同事务，不留半张快照），边界日保留；
- 超出保留期的历史日不再有 PIT 成分：读侧按既有口径回落当前 `sector_member`
  并在 `missing` 标 `sector.membership_as_of_today`（显式降级，不静默假装）。

**分批**：每批最多 `batch_size` 个 `snapshot_date`（默认 1：一个交易日的快照一个
事务，避免单条 DELETE 跨多日大事务），每批单独 `commit()`、批间让出事件循环。

`asyncio.CancelledError` 继续抛；删除条数进返回值的 fact（`deleted` = 明细行数，
`deleted_batch_rows` = batch 元数据行数，`batches` = 提交批数）。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

from app.marketdata.domain.ports import SyncRepository
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, trade_date_of

logger = logging.getLogger(__name__)

#: 默认保留天数：180 天 ≈ 26 个周更快照，兼顾半年内的 PIT 筛选与表体积上限。
DEFAULT_RETENTION_DAYS = 180
#: 默认每批处理的 snapshot_date 个数（1 个日期一个事务）。
DEFAULT_BATCH_SIZE = 1
#: 单批日期数上限。
MAX_BATCH_SIZE = 50


class PurgeSectorMemberSnapshots:
    """按保留期整日删除过期的板块成分快照（明细 + batch 元数据）。"""

    def __init__(
        self,
        repo: SyncRepository,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days 必须 >= 1，否则会把今天的快照也删掉")
        if not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise ValueError(f"batch_size 必须在 1..{MAX_BATCH_SIZE} 之间")
        self._repo = repo
        self._retention_days = retention_days
        self._batch_size = batch_size

    async def execute(self, *, today: date | None = None) -> ToolResult:
        cutoff = (today or trade_date_of(now_cn())) - timedelta(days=self._retention_days)
        deleted = 0
        deleted_batch_rows = 0
        batches = 0
        while True:
            rows, batch_rows = await self._repo.delete_sector_member_snapshots_before(
                cutoff, batch_dates=self._batch_size
            )
            if rows == 0 and batch_rows == 0:
                break
            await self._repo.commit()
            deleted += rows
            deleted_batch_rows += batch_rows
            batches += 1
            await asyncio.sleep(0)
        fact = {
            "retention_days": self._retention_days,
            "cutoff": cutoff.isoformat(),
            "deleted": deleted,
            "deleted_batch_rows": deleted_batch_rows,
            "batches": batches,
        }
        logger.info(
            "sector_member_snapshot 清理完成：cutoff=%s（保留 %d 天），%d 批共删除 "
            "%d 条明细 / %d 条批次元数据",
            cutoff.isoformat(),
            self._retention_days,
            batches,
            deleted,
            deleted_batch_rows,
        )
        return ok(
            fact,
            evidence=(
                "DELETE FROM sector_member_snapshot / sector_member_snapshot_batch "
                f"WHERE snapshot_date < '{cutoff.isoformat()}'（按日分批）"
            ),
            as_of=now_cn(),
        )
