"""静默期资讯摘要的认领（owner 2026-11-30）。

静默期（`quiet_hours`）内被跳过、没进任何资讯批的新闻事件，窗口结束后第一次唤醒时附一份
摘要；同一窗口每个 agent 只附一次——认领即写「已补投」标记，第二次唤醒查不到待补行。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.shared.events.domain.budget import quiet_until
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.domain.quiet_news import (
    DEFAULT_QUIET_NEWS_DIGEST_ITEMS,
    QuietNewsDigest,
)


@dataclass(frozen=True, slots=True)
class ClaimQuietNewsDigest:
    """取一次「静默期资讯摘要」。没有待补资讯返回 `None`（prompt 一个字都不加）。

    只在**静默窗口之外**认领：静默期内被唤醒（P0 / owner 指令）时窗口还没结束，摘要该等
    窗口结束后第一次唤醒再给；否则 agent 会在静默中途看到半份摘要，窗口结束后又看不到全量。
    """

    store: EventStorePort
    max_items: int = DEFAULT_QUIET_NEWS_DIGEST_ITEMS

    async def execute(self, agent_id: UUID, *, now: datetime) -> QuietNewsDigest | None:
        policies = await self.store.list_policies(agent_ids=[agent_id])
        if not policies:
            return None
        if quiet_until(now, policies[0].budget) is not None:
            return None
        return await self.store.claim_quiet_news_digest(
            agent_id, now=now, limit=self.max_items
        )
