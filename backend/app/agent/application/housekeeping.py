"""平台每日记忆整理唤醒（owner 2026-12-05）：一拍 = 取在册 agent → 逐个投事件。

**为什么要有**：agent 光记忆不整理，长期记忆会积累过期结论、重复条目和互相矛盾的
说法；其他用户不一定装了本地会话压缩，`MEMORY.md` / `memory/*.md` 只增不减。平台每天
收盘后给每个在用 agent 投一条 `schedule.housekeeping`，保证「整理」不依赖 agent 自觉。

与 agent 自排节律的关系：`wake_schedule(event_type="schedule.housekeeping")` 仍然可用
（同类型的 agenda 到点由 `AgendaDispatcher` 投递），这里只是平台兜底的那一条。平台
这条按「类型 + agent + 当天」去重：定时任务当天重跑不会重复；agent 自己另排的时点会
按它自己的分钟级 dedupe 再投一次（那是 agent 的显式选择，不在这里吞掉）。

只投给 `status=active` 且未软删的 agent；被停用的 agent 不整理也是停用语义的一部分。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.agent.domain.ports import AgentRosterPort
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import HOUSEKEEPING_EVENT_TYPE, severity_of
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.time import CN_TZ, now_utc

logger = logging.getLogger(__name__)


def housekeeping_dedupe_key(agent_id: UUID, at: datetime) -> str:
    """当天只投一次：按上海时区取日期，跨日边界与采集/节律口径一致。"""
    local = at.astimezone(CN_TZ)
    return f"{HOUSEKEEPING_EVENT_TYPE}:{agent_id}:{local:%Y%m%d}"


@dataclass(slots=True)
class DispatchMemoryHousekeeping:
    """平台每日兜底：给每个在册 agent 投一条「整理长期记忆」事件。"""

    agents: AgentRosterPort
    events: EventStorePort
    publisher: PublishEvent

    async def execute(self, *, now: datetime | None = None) -> int:
        at = now or now_utc()
        sent = 0
        for agent_id, _name in await self.agents.list_active_agents():
            try:
                receipt = await self.publisher.execute(
                    self._event(agent_id, at), now=at
                )
            except Exception:
                # 单个 agent 失败不拖垮整批；下一次定时任务还会再来。
                logger.warning(
                    "记忆整理唤醒投递失败 agent=%s", agent_id, exc_info=True
                )
                continue
            if receipt.created:
                sent += 1
        await self.events.commit()
        return sent

    def _event(self, agent_id: UUID, at: datetime) -> NewEvent:
        return NewEvent(
            type=HOUSEKEEPING_EVENT_TYPE,
            subject_type="agent",
            subject_id=str(agent_id),
            payload={
                "agent_id": str(agent_id),
                # 与 schedule.* / agent.task_assigned 同一投递定向键。
                "target_agent_id": str(agent_id),
                "reason": "平台每日兜底：整理长期记忆",
            },
            dedupe_key=housekeeping_dedupe_key(agent_id, at),
            origin="scheduler",
            severity=severity_of(HOUSEKEEPING_EVENT_TYPE),
            as_of=at,
        )


__all__ = ["DispatchMemoryHousekeeping", "housekeeping_dedupe_key"]
