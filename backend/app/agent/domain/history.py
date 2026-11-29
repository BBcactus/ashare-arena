"""「我的 agent」历史数据：运行账 + 相关事件的统一时间线（domain 层，零框架依赖）。

口径（`docs/my-agent.md`）：
1. **运行记录**（`run_record`）：每轮唤醒/执行的时间、触发它的事件、结束状态、耗时、token；
2. **事件时间线**（`event`）：该 agent 作为 subject 的事件，以及经 `wake_queue` 投递给它的事件
   （下单 / 风控拦截 / 比赛状态变化都在这一类里，`event.type` 区分）。

只合并**已经持久化**的两张表。笔记 / 计划 / 议程不在这里（它们有各自的生命周期，见
`GetActivity`）；持仓与交易明细也不是「历史」，是当前状态，走 `/my/agents/{id}/accounts`。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.shared.events.domain.models import EventRecord, RunRecord


class HistoryKind(StrEnum):
    """时间线条目来源：一次运行 / 一条事件。"""

    RUN = "run"
    EVENT = "event"


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """统一时间线上的一条。

    `run` 条目一定带 `run`；`trigger` 是把它唤醒的那条事件（可能已过期被清掉，所以可空）。
    `event` 条目一定带 `event`。
    """

    kind: HistoryKind
    at: datetime
    run: RunRecord | None = None
    event: EventRecord | None = None
    trigger: EventRecord | None = None


@dataclass(frozen=True, slots=True)
class HistorySummary:
    """详情页头部用：总条数 + 最近一条的时间。没有历史时 `latest_at=None`。"""

    total: int
    latest_at: datetime | None


class AgentHistoryPort(Protocol):
    """历史时间线仓储：分页在 SQL 里（`UNION ALL` + `ORDER BY at DESC`），不在 Python 里切。"""

    async def page(
        self, agent_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[HistoryEntry], int]:
        """返回 (本页条目, 总条数)；条目按 `at` 倒序。"""
        ...

    async def summary(self, agent_id: UUID) -> HistorySummary: ...
