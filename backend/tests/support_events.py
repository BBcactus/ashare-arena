"""测试用的最小事件存储替身。

`EventStorePort` 有十几个方法，但大多数用例只关心「有没有把事件发出去」这一件事：
`UpdateAgentProfile` / 资金用例都只调 `append`。各文件自带的 `FakeStore` 结构不同
（有的还带 `has_pending_wake`/`list_policies`），重复造第四个只会更难维护，
所以把「只记录 append」的最小替身放这里共用。
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import cached_property
from typing import Any


class RecordingSubscriptionSkips:
    @cached_property
    def subscription_skips(self) -> dict[tuple[int, int], str]:
        return {}

    async def record_subscription_skips(self, event_id: int, reasons: Mapping[int, str]) -> None:
        for agent_id, reason in reasons.items():
            self.subscription_skips[(agent_id, event_id)] = reason

    async def count_subscription_skips_since(
        self, agent_id: Any, since: Any, *, reason: str
    ) -> int:
        # 假实现没有事件时间戳：只记已经发生的跳过（同一天内调用方自行翻页）。
        return sum(
            1
            for (aid, _event_id), recorded in self.subscription_skips.items()
            if aid == agent_id and recorded == reason
        )


class RecordingEventStore:
    """只实现 `append` 的事件存储替身，事件按顺序落在 `appended` 里。"""

    def __init__(self) -> None:
        self.appended: list[Any] = []

    async def append(self, event: Any) -> bool:
        self.appended.append(event)
        return True

    @property
    def types(self) -> list[str]:
        return [event.type for event in self.appended]
