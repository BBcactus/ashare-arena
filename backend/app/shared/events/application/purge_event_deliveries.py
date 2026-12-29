"""`event_delivery` 终态行保留期清理（数据一致性 P2-4）。

投递账本是「事件 × 订阅者 × mode」的事实表，按天只增不删。保留期只作用于
**终态且已过期**的行（`updated_at < now - retention_days`）：

- `acked`（已投递并回执）、`consumed`（唤醒合并终态）、`skipped`（出站闸门跳过）；
- `failed` **且 `next_attempt_at IS NULL`**（重试耗尽，`outcome=expired`）。

不动：`delivered` / `claimed`（在途），以及 `next_attempt_at` 非空的
`failed`（dispatcher 仍会按退避重试）。默认保留 30 天
（`settings.event_delivery_retention_days`），每天 04:14 由 `event-delivery-purge`
清理；保留期内仍支持管理端手动重投（`skipped` / `failed`）。

**分批**：每批最多 `batch_size` 行（默认 1000），每批单独 `commit()`，批间让出
事件循环——单条无界 DELETE 在大表上会把行锁与事务撑到不可控。每批由仓储用
`ctid` 定向删（同 `identity.infrastructure.throttle.cleanup_expired` 的写法）。

`asyncio.CancelledError` 继续抛：调度器靠它把被打断的清理记成 error，本用例不
捕获任何异常。删除条数进返回值的 fact（调度器原样写进 `task_run`），同时打一条
info 日志。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

#: 默认保留天数：终态投递账本留 30 天，覆盖近期排障/重投窗口。
DEFAULT_RETENTION_DAYS = 30
#: 默认单批行数。
DEFAULT_BATCH_SIZE = 1000
#: 单批硬上限：再大就退化成一个大事务，失去分批的意义。
MAX_BATCH_SIZE = 10_000


class PurgeEventDeliveries:
    """按保留期分批删除终态的过期投递账本行。"""

    def __init__(
        self,
        store: EventStorePort,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days 必须 >= 1，否则会把刚投递的行也删掉")
        if not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise ValueError(f"batch_size 必须在 1..{MAX_BATCH_SIZE} 之间")
        self._store = store
        self._retention_days = retention_days
        self._batch_size = batch_size

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        moment = now or now_cn()
        cutoff = moment - timedelta(days=self._retention_days)
        deleted = 0
        batches = 0
        while True:
            rows = await self._store.delete_terminal_deliveries_before(
                cutoff, limit=self._batch_size
            )
            if rows == 0:
                break
            await self._store.commit()
            deleted += rows
            batches += 1
            await asyncio.sleep(0)
        fact = {
            "retention_days": self._retention_days,
            "cutoff": cutoff.isoformat(),
            "deleted": deleted,
            "batches": batches,
        }
        logger.info(
            "event_delivery 清理完成：cutoff=%s（保留 %d 天），%d 批共删除 %d 行",
            cutoff.isoformat(),
            self._retention_days,
            batches,
            deleted,
        )
        return ok(
            fact,
            evidence=(
                "DELETE FROM event_delivery WHERE updated_at < "
                f"'{cutoff.isoformat()}' AND (status IN ('acked','consumed','skipped') "
                "OR (status = 'failed' AND next_attempt_at IS NULL))"
            ),
            as_of=moment,
        )
