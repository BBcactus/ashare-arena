"""投递授权必须发生在落库/入队之前（对抗评审 P3）。

在真库上「拒绝后事务回滚、表里没留下行」证明不了顺序：如果把授权判定挪到
`store.append` / `enqueue_wake` 之后，拒绝时照样回滚，事后查表仍是 0 行，测试
会安静地继续变绿。这里用计数 store 直接看调用顺序：

- 被拒的跨 owner 投递：`append` / `enqueue_wake` / `commit` 必须一次都没发生；
- 同 owner 的合法投递：`append` 恰好一次（反向对照，证明计数器不是恒 0）。

两者合起来才说明「拒绝发生在写之前」，而不是「写了又回滚」。
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.authorization import DeliveryActor
from app.shared.events.domain.models import EventRecord, NewEvent
from app.shared.kernel.errors import Forbidden

pytestmark = pytest.mark.asyncio


class CountingStore:
    """只记录写调用次数的 Store：授权通过后走不到写路径时也能安全返回。"""

    def __init__(self) -> None:
        self.append_calls = 0
        self.enqueue_calls = 0
        self.commit_calls = 0

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        self.append_calls += 1
        now = event.as_of or datetime.now(UTC)
        return (
            EventRecord(
                id=1,
                type=event.type,
                severity=int(event.severity or 0),
                subject_type=event.subject_type,
                subject_id=event.subject_id,
                payload=dict(event.payload),
                dedupe_key=event.dedupe_key,
                origin=event.origin,
                trace_id=event.trace_id,
                as_of=now,
                created_at=now,
            ),
            True,
        )

    async def list_policies(self) -> list:
        return []

    async def enqueue_wake(self, **_: object) -> bool:
        self.enqueue_calls += 1
        return True

    async def enqueue_news_batch(self, **_: object) -> bool:
        self.enqueue_calls += 1
        return True

    async def commit(self) -> None:
        self.commit_calls += 1


class TwoOwnersScope:
    """来源与目标分属两个 owner，也没有共同房间：唯一合法路径是拒绝。"""

    def __init__(self, source: UUID, other: UUID) -> None:
        self._owners = {source: uuid.uuid4(), other: uuid.uuid4()}

    async def owners_of(self, agent_ids: list[UUID]) -> dict[UUID, UUID | None]:
        return {agent_id: self._owners.get(agent_id) for agent_id in agent_ids}

    async def room_member_ids(self, room_id: int) -> frozenset[UUID]:
        return frozenset()


def _event(source: UUID, target: UUID) -> NewEvent:
    return NewEvent(
        type="agent.config_requested",
        subject_type="agent",
        subject_id=str(source),
        payload={
            "agent_id": str(source),
            "target_agent_id": str(target),
            "reason": "顺序判定测试",
        },
        dedupe_key=f"order-{uuid.uuid4().hex}",
        origin=f"agent:{source}",
    )


async def test_rejection_happens_before_any_write() -> None:
    source, victim = uuid.uuid4(), uuid.uuid4()
    store = CountingStore()

    with pytest.raises(Forbidden):
        await PublishEvent(
            store, delivery_scope=TwoOwnersScope(source, victim)
        ).execute(_event(source, victim), wake_agents=True)

    assert store.append_calls == 0, "授权判定晚于落库：拒绝时事件已经 append 过"
    assert store.enqueue_calls == 0, "授权判定晚于入队：拒绝时已经尝试唤醒"
    assert store.commit_calls == 0


async def test_allowed_delivery_does_reach_the_store() -> None:
    source = uuid.uuid4()
    store = CountingStore()
    scope = TwoOwnersScope(source, uuid.uuid4())

    receipt = await PublishEvent(store, actor=DeliveryActor("agent", source), delivery_scope=scope).execute(
        _event(source, source), wake_agents=True
    )

    assert receipt.created is True
    assert store.append_calls == 1, "反向对照失败：合法投递没走到落库，计数器不可信"
    assert store.commit_calls == 1