"""唤醒预算耗尽的可观察信号（item 583）。

当 `PublishEvent` 因 `wake_budget` 跳过某个 agent 时，除现有的
`subscription_skip(reason='wake_budget')` 记录外，再落一条
`agent.wake_budget_exhausted` 信号（origin=system，subject=agent，按 agent+自然日去重）。

信号自身走 `wake_agents=False` 路径：不查订阅、不入 wake_queue、不读/不耗唤醒预算，
所以既不会递归，也不会因为目标 agent 预算已耗尽而被吞掉。通知侧每 agent 每日至多一条。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.notification.domain.models import NotificationKind
from app.notification.infrastructure.templates import NOTIFY_EVENT_TYPES, render
from app.shared.events.application.publish import (
    SKIP_QUIET_HOURS,
    SKIP_WAKE_BUDGET,
    PublishEvent,
)
from app.shared.events.domain.catalog import (
    EVENT_LABELS,
    EVENT_ORIGINS,
    EVENT_SEVERITY,
    WAKE_BUDGET_EXHAUSTED_TYPE,
)
from app.shared.events.domain.models import EventRecord, NewEvent, WakePolicyRecord
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid
from tests.support_events import RecordingSubscriptionSkips

AGENT_ID = agent_uuid(7)
OTHER_AGENT_ID = agent_uuid(8)
P1_TYPE = "market.limit_up"
P0_TYPE = "risk.stop_loss"


def _at(hour: int, minute: int = 0, *, day: int = 24) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=CN_TZ)


class SignalStore(RecordingSubscriptionSkips):
    """带事件表（dedupe 去重 + 时间戳）与调用计数的 publish 替身。"""

    def __init__(
        self,
        budget: dict[str, object],
        *,
        wakes_today: int = 0,
        now: datetime | None = None,
    ) -> None:
        self.policy = WakePolicyRecord(
            agent_id=AGENT_ID,
            subscribe_on=["market.*", "risk.*"],
            subscribe_where={},
            priority=1,
            budget=budget,
        )
        self.wakes_today = wakes_today
        self.now = now or _at(10)
        self.events: list[EventRecord] = []
        self._by_dedupe: dict[str, EventRecord] = {}
        self._next_id = 0
        self.enqueued: list[tuple[int, int]] = []
        self.append_calls = 0
        self.list_calls = 0
        self.budget_checks = 0
        self.skip_counts = 0
        self.commits = 0

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        self.append_calls += 1
        key = event.dedupe_key or f"auto:{self.append_calls}"
        existing = self._by_dedupe.get(key)
        if existing is not None:
            return existing, False
        self._next_id += 1
        record = EventRecord(
            id=self._next_id,
            type=event.type,
            severity=event.severity if event.severity is not None else 1,
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=dict(event.payload),
            dedupe_key=key,
            origin=event.origin,
            trace_id=event.trace_id or "trace",
            as_of=event.as_of or self.now,
            created_at=event.as_of or self.now,
        )
        self.events.append(record)
        self._by_dedupe[key] = record
        return record, True

    async def commit(self) -> None:
        self.commits += 1

    async def list_policies(self) -> list[WakePolicyRecord]:
        self.list_calls += 1
        return [self.policy]

    async def count_wakes_since(self, agent_id: UUID, since: datetime) -> int:
        assert agent_id == AGENT_ID
        self.budget_checks += 1
        return self.wakes_today

    async def sum_tokens_since(self, agent_id: UUID, since: datetime) -> int:
        return 0

    async def has_pending_wake(self, agent_id: UUID, event_type: str) -> bool:
        return False

    async def has_recent_wake(self, agent_id: UUID, event_type: str, since: datetime) -> bool:
        return False

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: UUID,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        self.enqueued.append((event_id, agent_id))
        return True

    async def count_subscription_skips_since(
        self, agent_id: UUID, since: datetime, *, reason: str
    ) -> int:
        self.skip_counts += 1
        by_id = {event.id: event for event in self.events}
        return sum(
            1
            for (aid, event_id), recorded in self.subscription_skips.items()
            if aid == agent_id
            and recorded == reason
            and event_id in by_id
            and by_id[event_id].created_at >= since
        )


class _OtherPolicyStore(SignalStore):
    async def list_policies(self) -> list[WakePolicyRecord]:
        self.list_calls += 1
        return [
            self.policy,
            WakePolicyRecord(
                agent_id=OTHER_AGENT_ID,
                subscribe_on=["market.*"],
                subscribe_where={},
                priority=1,
                budget={"max_wakes_per_day": 5},
            ),
        ]

    async def count_wakes_since(self, agent_id: UUID, since: datetime) -> int:
        if agent_id == OTHER_AGENT_ID:
            return 0
        return await super().count_wakes_since(agent_id, since)


async def _publish(
    store: SignalStore,
    *,
    now: datetime,
    event_type: str = P1_TYPE,
    dedupe_key: str,
) -> dict[str, object]:
    receipt = await PublishEvent(store).execute(
        NewEvent(
            type=event_type,
            subject_type="market",
            subject_id="600000",
            payload={"code": "600000"},
            dedupe_key=dedupe_key,
            origin="rule",
            as_of=now,
        ),
        now=now,
        commit=True,
    )
    return {
        "created": receipt.created,
        "woken": list(receipt.woken_agents),
        "skipped": dict(receipt.skipped_reasons),
    }


async def test_wake_budget_hit_emits_one_signal_without_recursion_or_budget_use() -> None:
    store = SignalStore({"max_wakes_per_day": 3}, wakes_today=3)
    result = await _publish(store, now=_at(10), dedupe_key="orig:1")

    assert result["woken"] == []
    assert result["skipped"] == {AGENT_ID: SKIP_WAKE_BUDGET}
    assert [event.type for event in store.events] == [
        P1_TYPE,
        WAKE_BUDGET_EXHAUSTED_TYPE,
    ]
    original, signal = store.events
    assert signal.subject_type == "agent"
    assert signal.subject_id == str(AGENT_ID)
    assert signal.origin == "system"
    assert signal.severity == EVENT_SEVERITY[WAKE_BUDGET_EXHAUSTED_TYPE] == 2
    assert signal.as_of == _at(10)
    assert signal.dedupe_key == (f"{WAKE_BUDGET_EXHAUSTED_TYPE}:{AGENT_ID}:2026-11-24")
    assert signal.payload == {
        "agent_id": str(AGENT_ID),
        "day": "2026-11-24",
        "daily_wake_limit": 3,
        "wakes_used": 3,
        "wake_skip_count": 1,
        "summary": ("今日唤醒 3/3 次已达上限，截至 2026-11-24 共 1 条事件因 wake_budget 未入队"),
    }
    # 现有跳过记录与队列语义不变；信号本身没有入队、没有写自己的 skip。
    assert store.subscription_skips == {(AGENT_ID, original.id): SKIP_WAKE_BUDGET}
    assert store.enqueued == []
    assert store.list_calls == 1  # 信号没有再跑一轮 policy
    assert store.budget_checks == 1  # 信号没有再读唤醒预算
    assert store.skip_counts == 1
    assert store.commits == 1  # commit=False 的信号不单独提交


async def test_wake_budget_signal_dedupes_same_day_and_resets_next_day() -> None:
    store = SignalStore({"max_wakes_per_day": 3}, wakes_today=3)
    first = await _publish(store, now=_at(10), dedupe_key="orig:1")
    second = await _publish(store, now=_at(11), dedupe_key="orig:2")
    assert first["skipped"] == second["skipped"] == {AGENT_ID: SKIP_WAKE_BUDGET}
    assert [event.type for event in store.events] == [
        P1_TYPE,
        WAKE_BUDGET_EXHAUSTED_TYPE,
        P1_TYPE,
    ]
    assert len([e for e in store.events if e.type == WAKE_BUDGET_EXHAUSTED_TYPE]) == 1
    assert store.events[1].payload["wake_skip_count"] == 1
    # 两次跳过都已记录（后续 wake_skip_list 仍可逐条查）
    assert store.subscription_skips == {
        (AGENT_ID, 1): SKIP_WAKE_BUDGET,
        (AGENT_ID, 3): SKIP_WAKE_BUDGET,
    }
    assert store.enqueued == []
    assert store.list_calls == 2
    assert store.budget_checks == 2

    # 次日：dedupe_key 带新日期 → 新信号；skip_count 只计当天。
    third = await _publish(store, now=_at(10, day=25), dedupe_key="orig:3")
    assert third["skipped"] == {AGENT_ID: SKIP_WAKE_BUDGET}
    signals = [e for e in store.events if e.type == WAKE_BUDGET_EXHAUSTED_TYPE]
    assert [s.payload["day"] for s in signals] == ["2026-11-24", "2026-11-25"]
    assert [s.dedupe_key for s in signals] == [
        f"{WAKE_BUDGET_EXHAUSTED_TYPE}:{AGENT_ID}:2026-11-24",
        f"{WAKE_BUDGET_EXHAUSTED_TYPE}:{AGENT_ID}:2026-11-25",
    ]
    assert signals[1].payload["wake_skip_count"] == 1
    assert store.enqueued == []


async def test_quiet_hours_and_unrelated_skips_do_not_emit_wake_budget_signal() -> None:
    store = SignalStore({"quiet_hours": [23, 8]}, wakes_today=0)
    result = await _publish(store, now=_at(23, 30), dedupe_key="orig:quiet")
    assert result["skipped"] == {AGENT_ID: SKIP_QUIET_HOURS}
    assert [event.type for event in store.events] == [P1_TYPE]
    assert store.budget_checks == 0
    assert store.skip_counts == 0
    assert store.enqueued == []


async def test_p0_bypasses_budget_and_emits_no_signal() -> None:
    store = SignalStore({"max_wakes_per_day": 1}, wakes_today=99)
    result = await _publish(store, now=_at(10), event_type=P0_TYPE, dedupe_key="orig:p0")
    assert result["skipped"] == {}
    assert result["woken"] == [AGENT_ID]
    assert [event.type for event in store.events] == [P0_TYPE]
    assert store.enqueued == [(1, AGENT_ID)]
    assert store.skip_counts == 0


async def test_signal_is_scoped_to_the_budget_hit_agent() -> None:
    store = _OtherPolicyStore({"max_wakes_per_day": 2}, wakes_today=2)
    await _publish(store, now=_at(10), dedupe_key="orig:scoped")
    signals = [e for e in store.events if e.type == WAKE_BUDGET_EXHAUSTED_TYPE]
    assert len(signals) == 1
    assert signals[0].subject_id == str(AGENT_ID)
    assert signals[0].payload["agent_id"] == str(AGENT_ID)
    assert OTHER_AGENT_ID not in {aid for aid, _reason in store.subscription_skips}


def test_wake_budget_signal_catalog_and_notification_template_registered() -> None:
    assert WAKE_BUDGET_EXHAUSTED_TYPE == "agent.wake_budget_exhausted"
    assert EVENT_SEVERITY[WAKE_BUDGET_EXHAUSTED_TYPE] == 2
    assert EVENT_ORIGINS[WAKE_BUDGET_EXHAUSTED_TYPE] == "system"
    assert EVENT_LABELS[WAKE_BUDGET_EXHAUSTED_TYPE].name == "唤醒预算耗尽"
    assert NOTIFY_EVENT_TYPES[WAKE_BUDGET_EXHAUSTED_TYPE] == NotificationKind.WAKE_BUDGET
    assert NotificationKind.WAKE_BUDGET.value == "wake_budget"

    title, body = render(
        NotificationKind.WAKE_BUDGET.value,
        {
            "agent_id": str(AGENT_ID),
            "agent_name": "镜像阿尔法",
            "day": "2026-11-24",
            "daily_wake_limit": 3,
            "wakes_used": 3,
            "wake_skip_count": 2,
            "summary": "今日唤醒 3/3 次已达上限，截至 2026-11-24 共 2 条事件因 wake_budget 未入队",
        },
    )
    assert title == "[唤醒预算] 镜像阿尔法 今日唤醒次数已用尽"
    assert "日期：2026-11-24" in body
    assert "今日已唤醒：3 / 上限 3" in body
    assert "今日因 wake_budget 跳过：2 条" in body
    assert "不消耗唤醒预算" in body
