"""事件按账户收敛投递（`docs/agent-bridge.md` §4-5）。

事故背景（2026-11-23 10:30）：临时账户 27 的 `trading.order_filled`（event 4751）
被广播给 agent 3 / agent 4，两个 agent 都与该账户无关，醒来后 `order_query` 404，白烧上下文。

这里用内存 FakeStore + FakeAudience 验证「带 `account_id` 的 `trading.*` / `risk.*`
只投给绑定该账户的 agent」，以及所有保守退化分支（没带 / 不是数字 / 不是这两类前缀）。
连库语义（`agent_account_binding` 投影、`agent.status='active'` 过滤）由
`SqlAccountAudience` 的 SQL 保证，集成测试需要真库。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from app.shared.events.application.publish import (
    PublishEvent,
    _account_scoped_account_id,
)
from app.shared.events.domain.catalog import severity_of
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    WakeItem,
    WakePolicyRecord,
)
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 23, 10, 30, 0, tzinfo=CN_TZ)


class FakeStore:
    """只实现 `PublishEvent` 这条路径需要的事件流 + 唤醒队列语义。"""

    def __init__(self) -> None:
        self.events: list[EventRecord] = []
        self.by_dedupe: dict[str, EventRecord] = {}
        self.policies: list[WakePolicyRecord] = []
        self.wakes: list[WakeItem] = []
        self._next_event = 1
        self._next_wake = 1

    def subscribe(self, agent_id: int, *patterns: str) -> WakePolicyRecord:
        policy = WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=list(patterns) or ["*"],
            subscribe_where={},
            priority=2,
            budget={},
        )
        self.policies.append(policy)
        return policy

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        existing = self.by_dedupe.get(event.dedupe_key)
        if existing is not None:
            return existing, False
        record = EventRecord(
            id=self._next_event,
            type=event.type,
            severity=event.severity if event.severity is not None else severity_of(event.type),
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=dict(event.payload),
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self._next_event += 1
        self.events.append(record)
        self.by_dedupe[record.dedupe_key] = record
        return record, True

    async def list_policies(
        self, *, agent_ids: Sequence[int] | None = None
    ) -> list[WakePolicyRecord]:
        if agent_ids:
            return [p for p in self.policies if p.agent_id in agent_ids]
        return list(self.policies)

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return sum(1 for w in self.wakes if w.agent_id == agent_id)

    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        pending = {w.event_id for w in self.wakes if w.agent_id == agent_id}
        return any(e.id in pending and e.type == event_type for e in self.events)

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: int,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        if any(w.event_id == event_id and w.agent_id == agent_id for w in self.wakes):
            return False
        self.wakes.append(
            WakeItem(
                id=self._next_wake,
                agent_id=agent_id,
                event_id=event_id,
                priority=priority,
                status="queued",
                attempts=0,
                run_after=run_after,
                claimed_at=None,
                created_at=NOW,
            )
        )
        self._next_wake += 1
        return True

    async def commit(self) -> None:  # pragma: no cover - 仅接口占位
        return None


class FakeAudience:
    """账户 → 在册 agent 的内存投影；查不到账户与没绑定一样返回空集。"""

    def __init__(self, bindings: dict[int, set[int]]) -> None:
        self.bindings = bindings

    async def agents_for_account(self, account_id: int) -> set[int]:
        return set(self.bindings.get(account_id, set()))


def _event(type_: str, **payload: object) -> NewEvent:
    return NewEvent(
        type=type_,
        subject_type="order",
        subject_id="17",
        payload=payload,
        dedupe_key=f"{type_}:{payload.get('account_id')}:x",
        origin="trading",
        as_of=NOW,
    )


async def test_trading_event_not_delivered_to_unbound_agent() -> None:
    """事故场景：account 27 的成交只属于 agent 5，agent 3 不该被唤醒。"""
    store = FakeStore()
    store.subscribe(3, "trading.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: {5}}))

    receipt = await publisher.execute(
        _event("trading.order_filled", account_id=27, order_id=17), now=NOW
    )

    assert receipt.woken_agents == []
    assert store.wakes == []


async def test_trading_event_delivered_to_bound_agent() -> None:
    store = FakeStore()
    store.subscribe(5, "trading.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: {5}}))

    receipt = await publisher.execute(
        _event("trading.order_filled", account_id=27, order_id=17), now=NOW
    )

    assert receipt.woken_agents == [5]
    assert [(w.agent_id, w.event_id) for w in store.wakes] == [(5, 1)]


async def test_account_with_two_bound_agents_wakes_both() -> None:
    store = FakeStore()
    store.subscribe(3, "trading.*")
    store.subscribe(4, "trading.*")
    store.subscribe(5, "trading.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: {3, 4}}))

    receipt = await publisher.execute(
        _event("trading.order_filled", account_id=27), now=NOW
    )

    assert sorted(receipt.woken_agents) == [3, 4]
    assert sorted(receipt.skipped_agents) == [5]


async def test_account_without_binding_wakes_nobody() -> None:
    """账户存在但没绑 agent：回报只落 event 表，不唤醒任何人。"""
    store = FakeStore()
    store.subscribe(3, "trading.*")
    store.subscribe(4, "trading.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: set()}))

    receipt = await publisher.execute(
        _event("trading.order_filled", account_id=27), now=NOW
    )

    assert receipt.woken_agents == []
    assert store.wakes == []


async def test_unknown_account_wakes_nobody() -> None:
    """account_id 在库里查不到 → 空集，一个都不投。"""
    store = FakeStore()
    store.subscribe(3, "trading.*")
    publisher = PublishEvent(store, audience=FakeAudience({}))

    receipt = await publisher.execute(
        _event("trading.order_filled", account_id=999), now=NOW
    )

    assert receipt.woken_agents == []
    assert store.wakes == []


async def test_market_event_with_account_id_still_broadcasts() -> None:
    """只有 `trading.` / `risk.` 前缀收敛；`market.*` 带 account_id 也照常广播。"""
    store = FakeStore()
    store.subscribe(3, "market.*")
    store.subscribe(4, "market.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: {5}}))

    receipt = await publisher.execute(
        _event("market.limit_up", account_id=27), now=NOW
    )

    assert sorted(receipt.woken_agents) == [3, 4]


async def test_trading_event_without_account_id_falls_back_to_broadcast() -> None:
    """没带 account_id → 保守退化，照旧广播（宁可多投一次，不静默丢唤醒）。"""
    store = FakeStore()
    store.subscribe(3, "trading.*")
    store.subscribe(4, "trading.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: {5}}))

    receipt = await publisher.execute(_event("trading.order_filled"), now=NOW)

    assert sorted(receipt.woken_agents) == [3, 4]


async def test_disabled_agent_is_not_woken() -> None:
    """绑定的 agent 已 disabled：audience 不含它，不入队。"""
    store = FakeStore()
    store.subscribe(3, "risk.*")
    publisher = PublishEvent(store, audience=FakeAudience({27: set()}))

    receipt = await publisher.execute(
        _event("risk.stop_loss", account_id=27), now=NOW
    )

    assert receipt.woken_agents == []
    assert store.wakes == []


async def test_no_audience_port_keeps_broadcast() -> None:
    """未装配 audience 的调用方（旧测试 / 不关心账户的路径）保持广播行为。"""
    store = FakeStore()
    store.subscribe(3, "trading.*")
    receipt = await PublishEvent(store).execute(
        _event("trading.order_filled", account_id=27), now=NOW
    )
    assert receipt.woken_agents == [3]


def test_account_scoped_account_id_parsing() -> None:
    """只对 trading./risk. 且能解析成正整数的情况收敛；其余返回 None。"""

    def record(type_: str, payload: dict) -> EventRecord:
        return EventRecord(
            id=1,
            type=type_,
            severity=1,
            subject_type="order",
            subject_id="1",
            payload=payload,
            dedupe_key="k",
            origin="rule",
            trace_id="",
            as_of=NOW,
            created_at=NOW,
        )

    assert _account_scoped_account_id(record("trading.order_filled", {"account_id": 27})) == 27
    assert _account_scoped_account_id(record("risk.stop_loss", {"account_id": "27"})) == 27
    assert _account_scoped_account_id(record("trading.order_filled", {})) is None
    assert _account_scoped_account_id(record("trading.order_filled", {"account_id": "x"})) is None
    assert _account_scoped_account_id(record("trading.order_filled", {"account_id": True})) is None
    assert _account_scoped_account_id(record("trading.order_filled", {"account_id": 27.5})) is None
    assert _account_scoped_account_id(record("trading.order_filled", {"account_id": None})) is None
    assert _account_scoped_account_id(record("market.limit_up", {"account_id": 27})) is None
