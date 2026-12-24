"""盘后调度由 agent 自己决定（item 114，owner 2026-11-23）。

链路：`wake.schedule(event_type=schedule.xxx)` 声明时点 → 到点 `AgendaDispatcher`
发这条 `schedule.*` 事件 → 只有订阅了它的 agent 被唤醒。

覆盖：声明了才收到、没声明收不到、同一时点只发一次、重启后不重发；
另带一条普通议程的回归（没声明 event_type 的照旧发 `agent.agenda_due`）。
时钟是注入的 `now`，不等真实时间。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.agent.api.routes import ScheduleWakeBody
from app.agent.application.wake import (
    AgendaDispatcher,
    ScheduleWake,
    schedule_dedupe_key,
)
from app.agent.domain.agenda_origin import (
    agent_origin,
    schedule_origin,
    scheduled_event_type,
)
from app.agent.domain.models import AgendaItem, AgendaKind, AgendaStatus
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    WakeItem,
    WakePolicyRecord,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 11, 23, 15, 5, tzinfo=CN_TZ)
DUE = datetime(2026, 11, 23, 15, 30, tzinfo=CN_TZ)
AFTER_DUE = datetime(2026, 11, 23, 15, 31, tzinfo=CN_TZ)


class FakeAgentRepo:
    """议程读写的最小实现（结构上满足 `AgentRepositoryPort` 的议程部分）。"""

    def __init__(self) -> None:
        self.agenda: dict[int, AgendaItem] = {}
        self.commits = 0
        self._seq = 0

    def _id(self) -> int:
        self._seq += 1
        return self._seq

    async def create_agenda(
        self,
        *,
        agent_id: int,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        body: str | None = None,
    ) -> AgendaItem:
        item = AgendaItem(
            id=self._id(),
            agent_id=agent_id,
            kind=AgendaKind(kind),
            question=question,
            due_at=due_at,
            priority=priority,
            status=AgendaStatus.PENDING,
            created_by=created_by,
            created_at=NOW,
            body=body,
        )
        self.agenda[item.id] = item
        return item

    async def get_agenda(self, agenda_id: int) -> AgendaItem | None:
        return self.agenda.get(agenda_id)

    async def mark_agenda_dispatched(
        self,
        agenda_id: int,
        *,
        trigger_event_id: int,
        dispatched_at: datetime,
    ) -> None:
        item = self.agenda.get(agenda_id)
        if item is None:
            return
        self.agenda[agenda_id] = replace(
            item,
            status=AgendaStatus.DUE,
            trigger_event_id=trigger_event_id,
            dispatched_at=dispatched_at,
        )

    async def list_agenda(
        self,
        *,
        agent_id: int,
        status: AgendaStatus | str | None = None,
        limit: int = 50,
    ) -> list[AgendaItem]:
        rows = [item for item in self.agenda.values() if item.agent_id == agent_id]
        if status is not None:
            rows = [item for item in rows if item.status.value == str(status)]
        return rows[:limit]

    async def count_pending_agenda(self, agent_id: int) -> int:
        return sum(
            1
            for item in self.agenda.values()
            if item.agent_id == agent_id and item.status is AgendaStatus.PENDING
        )

    async def due_agenda(self, now: datetime) -> list[AgendaItem]:
        return [
            item
            for item in self.agenda.values()
            if item.status is AgendaStatus.PENDING and item.due_at <= now
        ]

    async def update_agenda(
        self,
        agenda_id: int,
        *,
        status: AgendaStatus | str | None = None,
        result_note_id: int | None = None,
        auto_closed_at: datetime | None = None,
    ) -> None:
        item = self.agenda[agenda_id]
        self.agenda[agenda_id] = AgendaItem(
            id=item.id,
            agent_id=item.agent_id,
            kind=item.kind,
            question=item.question,
            due_at=item.due_at,
            priority=item.priority,
            status=AgendaStatus(status) if status is not None else item.status,
            created_by=item.created_by,
            result_note_id=item.result_note_id if result_note_id is None else result_note_id,
            created_at=item.created_at,
            body=item.body,
            auto_closed_at=(
                item.auto_closed_at if auto_closed_at is None else auto_closed_at
            ),
        )

    async def delete_agenda(self, agenda_id: int) -> None:
        self.agenda.pop(agenda_id, None)

    async def commit(self) -> None:
        self.commits += 1


class FakeEventStore:
    """事件中枢的最小实现：`dedupe_key` 唯一 + 订阅匹配 + 入队（与 SqlEventStore 同语义）。"""

    def __init__(self) -> None:
        self.policies: dict[int, WakePolicyRecord] = {}
        self.events: list[EventRecord] = []
        self.wakes: list[WakeItem] = []
        self.commits = 0
        self._ids = 0

    def subscribe(self, agent_id: int, *patterns: str) -> None:
        self.policies[agent_id] = WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=list(patterns),
            subscribe_where={},
            priority=1,
            budget={},
        )

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        for existing in self.events:
            if existing.dedupe_key == event.dedupe_key:
                return existing, False
        self._ids += 1
        record = EventRecord(
            id=self._ids,
            type=event.type,
            severity=event.severity if event.severity is not None else 2,
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=dict(event.payload),
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=event.as_of or NOW,
        )
        self.events.append(record)
        return record, True

    async def list_policies(
        self, *, agent_ids: list[int] | None = None
    ) -> list[WakePolicyRecord]:
        return [
            policy
            for policy in self.policies.values()
            if agent_ids is None or policy.agent_id in agent_ids
        ]

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return sum(
            1
            for wake in self.wakes
            if wake.agent_id == agent_id and wake.created_at >= since
        )
    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        # 测试里没有运行记录（= 0 token），token 预算不生效；要测超预算的用例自带假实现
        return 0


    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        return any(
            wake.agent_id == agent_id
            and wake.status == "queued"
            and self.events[wake.event_id - 1].type == event_type
            for wake in self.wakes
        )

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: int,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        self.wakes.append(
            WakeItem(
                id=len(self.wakes) + 1,
                agent_id=agent_id,
                event_id=event_id,
                priority=priority,
                status="queued",
                attempts=0,
                run_after=run_after,
                claimed_at=None,
                created_at=run_after or NOW,
            )
        )
        return True

    async def commit(self) -> None:
        self.commits += 1

    def types(self) -> list[str]:
        return [event.type for event in self.events]


async def _declare(
    repo: FakeAgentRepo, agent_id: int, *, due_at: datetime = DUE, event_type: str | None
) -> dict:
    return await ScheduleWake(repo).execute(
        agent_id=agent_id,
        due_at=due_at,
        reason="盘后复盘今天的交易",
        event_type=event_type,
        now=NOW,
    )


def test_created_by_encoding_round_trip() -> None:
    assert agent_origin(agent_uuid(7)) == f"agent:{agent_uuid(7)}"
    assert schedule_origin(agent_uuid(7), "schedule.reflect") == f"agent:{agent_uuid(7)};schedule=schedule.reflect"
    assert scheduled_event_type(f"agent:{agent_uuid(7)}") is None
    assert scheduled_event_type("human:2") is None
    assert scheduled_event_type(f"agent:{agent_uuid(7)};schedule=schedule.reflect") == "schedule.reflect"
    assert scheduled_event_type(f"agent:{agent_uuid(7)};schedule=") is None


def test_rest_api_body_accepts_event_type() -> None:
    body = ScheduleWakeBody(due_at=DUE.isoformat(), reason="盘后复盘")
    assert body.event_type is None
    body = ScheduleWakeBody(
        due_at=DUE.isoformat(), reason="盘后复盘", event_type="schedule.close"
    )
    assert body.event_type == "schedule.close"


def test_dedupe_key_is_per_day_and_minute() -> None:
    same_minute = schedule_dedupe_key(
        "schedule.reflect", 3, DUE + timedelta(seconds=40)
    )
    assert same_minute == schedule_dedupe_key("schedule.reflect", 3, DUE)
    assert same_minute == "schedule.reflect:3:20261123T1530"
    # 换天 / 换 agent / 换事件类型都是新的一条
    assert schedule_dedupe_key("schedule.reflect", 3, DUE + timedelta(days=1)) != same_minute
    assert schedule_dedupe_key("schedule.reflect", 4, DUE) != same_minute
    assert schedule_dedupe_key("schedule.close", 3, DUE) != same_minute


async def test_event_type_must_be_a_registered_schedule_event() -> None:
    repo = FakeAgentRepo()
    for bad in ("schedule.nope", "agent.agenda_due", "market.limit_up"):
        with pytest.raises(InvalidArgument, match="schedule"):
            await _declare(repo, agent_uuid(1), event_type=bad)
    assert repo.agenda == {}  # 校验失败不能留下半条议程


async def test_declared_agent_is_woken_undeclared_agent_is_not() -> None:
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "schedule.*")  # 默认订阅就是这个（identity 的 DEFAULT_SUBSCRIPTIONS）
    store.subscribe(agent_uuid(2), "schedule.*")

    fact = await _declare(repo, agent_uuid(1), event_type="schedule.reflect")
    assert fact["event_type"] == "schedule.reflect"
    assert fact["scheduled"] is True
    assert next(iter(repo.agenda.values())).created_by == f"agent:{agent_uuid(1)};schedule=schedule.reflect"

    # 到点前不投
    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE - timedelta(minutes=2)) == 0
    assert store.events == []

    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 1
    assert store.types() == ["schedule.reflect"]
    event = store.events[0]
    assert event.origin == "scheduler"  # 发布点必须是平台，agent 自建会被 Forbidden
    assert event.payload["target_agent_id"] == agent_uuid(1)
    assert event.subject_type == "agent" and event.subject_id == str(agent_uuid(1))
    # 只唤醒声明了的 agent 1；agent 2 虽然订阅了 schedule.* 也被定向过滤掉
    assert [wake.agent_id for wake in store.wakes] == [agent_uuid(1)]
    assert next(iter(repo.agenda.values())).status is AgendaStatus.DUE


async def test_same_day_same_minute_is_published_once() -> None:
    """agent 重复声明同一时点（或同一分钟里排了两次）：只发一条、只唤醒一次。"""
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "schedule.close")
    await _declare(repo, agent_uuid(1), due_at=DUE, event_type="schedule.close")
    await _declare(repo, agent_uuid(1), due_at=DUE + timedelta(seconds=20), event_type="schedule.close")

    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 2  # 两条议程都处理了
    assert store.types() == ["schedule.close"]  # 但事件只有一条
    assert len(store.wakes) == 1


async def test_restart_does_not_republish_the_same_slot() -> None:
    """服务重启后 agent 又声明了一遍同一时点：dedupe_key 命中，当天不再发第二条。"""
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "schedule.research")
    await _declare(repo, agent_uuid(1), event_type="schedule.research")
    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 1
    first_event_id = store.events[0].id

    # 重启：新的用例对象读同一份「库」（store 与 repo 都是持久层替身），再声明同一时点
    await _declare(repo, agent_uuid(1), event_type="schedule.research")
    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 1
    assert store.types() == ["schedule.research"]
    assert store.events[0].id == first_event_id
    assert len(store.wakes) == 1


async def test_plain_agenda_keeps_agent_agenda_due() -> None:
    """没声明 event_type 的议程行为不变（回归：别把普通议程也发成 schedule.*）。"""
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "agent.*")
    fact = await _declare(repo, agent_uuid(1), event_type=None)
    assert fact["event_type"] is None
    assert next(iter(repo.agenda.values())).created_by == f"agent:{agent_uuid(1)}"

    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 1
    assert store.types() == ["agent.agenda_due"]
    assert store.events[0].subject_type == "agenda"
    assert store.events[0].dedupe_key == f"agenda_due:{fact['agenda_id']}"
    assert [wake.agent_id for wake in store.wakes] == [agent_uuid(1)]


async def test_event_type_removed_from_catalog_degrades_to_plain_agenda() -> None:
    """catalog 后来砍了这个事件：降级成普通议程把 agent 叫醒，而不是永远不发。"""
    repo, store = FakeAgentRepo(), FakeEventStore()
    store.subscribe(agent_uuid(1), "agent.*")
    item = await repo.create_agenda(
        agent_id=agent_uuid(1),
        kind=AgendaKind.REVIEW,
        question="盘后复盘",
        due_at=DUE,
        created_by=f"agent:{agent_uuid(1)};schedule=schedule.gone",
    )
    assert item.created_by.endswith("schedule.gone")
    assert await AgendaDispatcher(repo, store).execute(now=AFTER_DUE) == 1
    assert store.types() == ["agent.agenda_due"]
