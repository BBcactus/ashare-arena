"""静默期普通事件补看的认领（owner 2026-12-16）。

静默期（`quiet_hours`）内被跳过、只落 `subscription_skip(reason='quiet_hours')` 的普通事件，
在静默窗口外的下一次**普通唤醒**里附一份补看摘要；不凭空新建唤醒，也不在静默期内抢跑。

与资讯摘要（`quiet_news_digest.py`）的关键差别：这里**认领只写运行账**
（`run_record.quiet_backlog`），真正把 `subscription_skip.digest_delivered_at` 置位是在
本轮成功收尾（`CompleteWake`）时。认领后进程崩溃 / 超时回收 / 重投时旧 run 作废，
下一轮重新扫到同一批未读，不会「一 claim 就永久吃掉」。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.shared.events.domain.budget import quiet_until
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.domain.quiet_backlog import (
    DEFAULT_QUIET_BACKLOG_ITEMS,
    MAX_QUIET_BACKLOG_SCAN,
    QuietBacklog,
)


@dataclass(frozen=True, slots=True)
class ClaimQuietBacklog:
    """取一次「静默期未读事件」补看，并把本批条目挂到当前 run 的运行账上。

    返回 `None` 时调用方不加回执键、prompt 一个字都不变：
    - `max_items <= 0`：关闭补看（保留未读，不标记）；
    - 当前仍在静默窗口内（`quiet_until(now)` 非空）：等窗口结束后的下一次唤醒；
    - 没有订阅策略 / 没有待补行；
    - 同一 agent 已有一轮运行中的 run 带着未结算的补看账（避免并发双投同一批未读）。
    """

    store: EventStorePort
    max_items: int = DEFAULT_QUIET_BACKLOG_ITEMS

    async def execute(
        self, agent_id: UUID, *, run_id: int, now: datetime
    ) -> QuietBacklog | None:
        if self.max_items <= 0:
            return None
        policies = await self.store.list_policies(agent_ids=[agent_id])
        if not policies:
            return None
        if quiet_until(now, policies[0].budget) is not None:
            return None
        backlog = await self.store.scan_quiet_backlog(
            agent_id, limit=self.max_items, scan_limit=MAX_QUIET_BACKLOG_SCAN
        )
        if backlog is None or not backlog.pending_event_ids:
            return None
        await self.store.claim_quiet_backlog_for_run(
            run_id,
            agent_id=agent_id,
            event_ids=backlog.pending_event_ids,
            now=now,
        )
        return backlog
