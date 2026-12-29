"""后台事件管理（`docs/admin-console.md` §3.6）的用例与过滤口径。

不起数据库：与 `test_event_hub.py` 同款内存 Fake 存储，只验证编排与规则——
分页口径、agent 过滤走唤醒项、投递三档聚合、重放幂等、死信状态迁移、手动发事件
的 severity/origin/审计约束。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.shared.audit.records import AuditRecord
from app.shared.events.api.admin_events_routes import admin_list_events
from app.shared.events.application.admin import (
    DiscardDeadLetter,
    GetAdminEvent,
    GetAdminEventDelivery,
    ListAdminEvents,
    ListDeadLetters,
    PublishAdminEvent,
    ReplayEvent,
    RequeueDeadLetter,
)
from app.shared.events.domain.admin import delivery_summary
from app.shared.events.domain.models import (
    DeliveryRecord,
    EventRecord,
    NewEvent,
    RunRecord,
    WakeItem,
    WakePolicyRecord,
    WakeStatus,
)
from app.shared.events.domain.ports import AgentSummary
from app.shared.kernel.errors import Conflict, DomainError, InvalidArgument, NotFound

NOW = datetime(2026, 11, 22, 2, 0, tzinfo=UTC)


def _event(
    event_id: int,
    *,
    event_type: str = "market.limit_up",
    severity: int = 1,
    origin: str = "rule",
    payload: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    trace_id: str = "",
    dedupe_key: str | None = None,
) -> EventRecord:
    moment = created_at or (NOW - timedelta(minutes=event_id))
    return EventRecord(
        id=event_id,
        type=event_type,
        severity=severity,
        subject_type="stock",
        subject_id="600519.SH",
        payload=payload or {},
        dedupe_key=dedupe_key or f"{event_type}:{event_id}",
        origin=origin,
        trace_id=trace_id,
        as_of=moment,
        created_at=moment,
    )


def _wake(
    wake_id: int,
    *,
    event_id: int = 1,
    agent_id: int = 5,
    status: str = WakeStatus.QUEUED.value,
    attempts: int = 0,
    priority: int = 1,
) -> WakeItem:
    return WakeItem(
        id=wake_id,
        agent_id=agent_id,
        event_id=event_id,
        priority=priority,
        status=status,
        attempts=attempts,
        run_after=NOW,
        claimed_at=None,
        created_at=NOW,
    )


def _policy(
    agent_id: int | UUID,
    *,
    on: list[str] | None = None,
    priority: int = 2,
    where: dict[str, Any] | None = None,
    budget: dict[str, Any] | None = None,
) -> WakePolicyRecord:
    return WakePolicyRecord(
        agent_id=agent_id,
        subscribe_on=on or ["market.*"],
        subscribe_where=where or {},
        priority=priority,
        budget=budget or {},
    )


class FakeAdminStore:
    """内存实现：只覆盖后台事件管理用到的那部分 `EventStorePort`。"""

    def __init__(self) -> None:
        self.events: dict[int, EventRecord] = {}
        self.wakes: list[WakeItem] = []
        self.policies: list[WakePolicyRecord] = []
        self.audits: list[AuditRecord] = []
        self.commits = 0
        self.last_find: dict[str, Any] = {}
        self._event_seq = 0
        self._wake_seq = 0
        # P0 闭环视图用到的三块边缘数据（真实实现分别来自 subscription_skip /
        # news_batch_event / run_record / note·plan·agenda）。
        self.skips: dict[tuple[int, int], str] = {}
        self.receipts: dict[tuple[int, int], dict[str, Any]] = {}
        self.deliveries: list[DeliveryRecord] = []
        self.runs: list[RunRecord] = []
        self.outputs: list[dict[str, Any]] = []

    # -- 事件
    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        for record in self.events.values():
            if record.dedupe_key == event.dedupe_key:
                return record, False
        self._event_seq += 1
        record = EventRecord(
            id=self._event_seq,
            type=event.type,
            severity=event.severity if event.severity is not None else 1,
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=event.payload,
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self.events[record.id] = record
        return record, True

    async def get_event(self, event_id: int) -> EventRecord | None:
        return self.events.get(event_id)

    async def find_events(
        self,
        *,
        types: list[str] | None = None,
        severities: list[int] | None = None,
        agent_id: int | None = None,
        trace_id: str | None = None,
        dedupe_key: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[EventRecord]]:
        self.last_find = {
            "types": list(types or []),
            "severities": list(severities or []),
            "agent_id": agent_id,
            "trace_id": trace_id,
            "dedupe_key": dedupe_key,
            "since": since,
            "until": until,
            "limit": limit,
            "offset": offset,
        }
        agent_events = {wake.event_id for wake in self.wakes if wake.agent_id == agent_id}
        rows = [
            record
            for record in sorted(self.events.values(), key=lambda r: r.id, reverse=True)
            if (not types or record.type in types)
            and (not severities or record.severity in severities)
            and (agent_id is None or record.id in agent_events)
            and (not trace_id or record.trace_id == trace_id)
            and (not dedupe_key or record.dedupe_key == dedupe_key)
            and (since is None or record.created_at >= since)
            and (until is None or record.created_at <= until)
        ]
        return len(rows), rows[offset : offset + limit]

    # -- 唤醒
    def _next_wake_id(self) -> int:
        self._wake_seq += 1
        return self._wake_seq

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
                id=self._next_wake_id(),
                agent_id=agent_id,
                event_id=event_id,
                priority=priority,
                status=WakeStatus.QUEUED.value,
                attempts=0,
                run_after=run_after or NOW,
                claimed_at=None,
                created_at=NOW,
            )
        )
        return True

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        for wake in self.wakes:
            if wake.id == wake_id:
                return wake
        return None

    async def list_wakes_for_event(self, event_id: int) -> list[WakeItem]:
        return [wake for wake in self.wakes if wake.event_id == event_id]

    async def list_wakes_for_events(self, event_ids: list[int]) -> list[WakeItem]:
        return [wake for wake in self.wakes if wake.event_id in set(event_ids)]

    # -- 闭环视图的边缘数据
    async def list_skips_for_event(self, event_id: int) -> dict[int, str]:
        return {
            agent_id: reason
            for (agent_id, eid), reason in self.skips.items()
            if eid == event_id
        }

    async def receipts_for_event(self, event_id: int) -> dict[int, dict[str, Any]]:
        return {
            agent_id: receipt
            for (agent_id, eid), receipt in self.receipts.items()
            if eid == event_id
        }

    async def list_deliveries_for_event(
        self, event_id: int, *, kinds: Sequence[str] = ("agent",)
    ) -> list[DeliveryRecord]:
        wanted = set(kinds)
        return [
            delivery
            for delivery in self.deliveries
            if delivery.event_id == event_id and delivery.consumer_kind in wanted
        ]

    async def list_runs_by_session_ids(self, session_ids: list[str]) -> list[RunRecord]:
        wanted = set(session_ids)
        return [run for run in self.runs if run.session_id in wanted]

    async def list_agent_outputs(
        self, agent_ids: list[int], *, since: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        wanted = set(agent_ids)
        return [
            item
            for item in self.outputs
            if item["agent_id"] in wanted and since <= item["at"] <= until
        ]

    async def list_dead_letters(
        self, *, limit: int = 50, offset: int = 0
    ) -> tuple[int, list[tuple[WakeItem, EventRecord]]]:
        rows = [
            (wake, self.events[wake.event_id])
            for wake in self.wakes
            if wake.status == WakeStatus.DEAD.value and wake.event_id in self.events
        ]
        rows.sort(key=lambda item: item[0].attempts, reverse=True)
        return len(rows), rows[offset : offset + limit]

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str | None = None,
        attempts: int | None = None,
        run_after: datetime | None = None,
        claimed_at: datetime | None = None,
        priority: int | None = None,
    ) -> None:
        for index, wake in enumerate(self.wakes):
            if wake.id != wake_id:
                continue
            self.wakes[index] = WakeItem(
                id=wake.id,
                agent_id=wake.agent_id,
                event_id=wake.event_id,
                priority=wake.priority if priority is None else priority,
                status=status or wake.status,
                attempts=wake.attempts if attempts is None else attempts,
                run_after=run_after or wake.run_after,
                claimed_at=claimed_at or wake.claimed_at,
                created_at=wake.created_at,
            )
            return

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return len([w for w in self.wakes if w.agent_id == agent_id and w.created_at >= since])
    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        # 测试里没有运行记录（= 0 token），token 预算不生效；要测超预算的用例自带假实现
        return 0


    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        return any(
            wake.agent_id == agent_id
            and wake.status == WakeStatus.QUEUED.value
            and self.events.get(wake.event_id) is not None
            and self.events[wake.event_id].type == event_type
            for wake in self.wakes
        )

    # -- 策略 / 审计
    async def list_policies(
        self, *, agent_ids: list[int] | None = None
    ) -> list[WakePolicyRecord]:
        if agent_ids is None:
            return list(self.policies)
        wanted = set(agent_ids)
        return [policy for policy in self.policies if policy.agent_id in wanted]

    async def add_audit(self, record: AuditRecord) -> None:
        self.audits.append(record)

    async def commit(self) -> None:
        self.commits += 1


async def _seed(store: FakeAdminStore, count: int = 3, *, severity: int = 1) -> None:
    for index in range(1, count + 1):
        store.events[index] = _event(index, severity=severity)
    store._event_seq = count


# ------------------------------------------------------------------ 检索与详情


async def test_list_events_passes_every_filter_to_the_store():
    store = FakeAdminStore()
    await _seed(store, 3)
    since = NOW - timedelta(days=1)

    result = await ListAdminEvents(store).execute(
        types=["market.limit_up"],
        severities=[1],
        agent_id=5,
        trace_id="t-1",
        dedupe_key="k-1",
        since=since,
        until=NOW,
        page=1,
        page_size=10,
    )

    assert store.last_find == {
        "types": ["market.limit_up"],
        "severities": [1],
        "agent_id": 5,
        "trace_id": "t-1",
        "dedupe_key": "k-1",
        "since": since,
        "until": NOW,
        "limit": 10,
        "offset": 0,
    }
    assert result["total"] == 0 and result["items"] == []


async def test_list_events_paginates_and_carries_delivery_summary():
    store = FakeAdminStore()
    await _seed(store, 3)
    store.wakes = [
        _wake(1, event_id=1, agent_id=5, status=WakeStatus.QUEUED.value),
        _wake(2, event_id=1, agent_id=6, status=WakeStatus.DONE.value),
    ]

    first = await ListAdminEvents(store).execute(page=1, page_size=2)
    second = await ListAdminEvents(store).execute(page=2, page_size=2)

    assert first["total"] == 3
    assert [item["id"] for item in first["items"]] == [3, 2]
    assert [item["id"] for item in second["items"]] == [1]
    assert (first["page"], first["page_size"], first["total_pages"]) == (1, 2, 2)
    assert first["items"][0]["delivery"]["total"] == 0
    assert second["items"][0]["delivery"] == {
        "pending": 1,
        "delivered": 1,
        "skipped": 0,
        "failed": 0,
        "discarded": 0,
        "unknown": 0,
        "total": 2,
    }


async def test_list_events_clamps_page_past_the_end():
    store = FakeAdminStore()
    await _seed(store, 3)

    result = await ListAdminEvents(store).execute(page=99, page_size=2)

    assert result["page"] == 2
    # 越界后按收敛页重取了：offset = (2-1)*2
    assert store.last_find["offset"] == 2
    assert [item["id"] for item in result["items"]] == [1]


async def test_list_events_agent_filter_is_wake_queue_not_subject():
    store = FakeAdminStore()
    await _seed(store, 3)
    store.wakes = [_wake(1, event_id=2, agent_id=7), _wake(2, event_id=3, agent_id=8)]

    result = await ListAdminEvents(store).execute(agent_id=7)

    assert [item["id"] for item in result["items"]] == [2]
    assert result["total"] == 1


async def test_get_event_returns_payload_wakes_and_delivery_buckets():
    store = FakeAdminStore()
    store.events[1] = _event(1, payload={"symbol": "600519.SH"})
    store.wakes = [
        _wake(1, event_id=1, agent_id=5, status=WakeStatus.RUNNING.value),
        _wake(2, event_id=1, agent_id=6, status=WakeStatus.COALESCED.value),
        _wake(3, event_id=1, agent_id=7, status=WakeStatus.DEAD.value, attempts=4),
    ]

    result = await GetAdminEvent(store).execute(1)

    assert result["event"]["payload"] == {"symbol": "600519.SH"}
    assert [wake["agent_id"] for wake in result["wakes"]] == [5, 6, 7]
    assert result["delivery"] == {
        "pending": 1,
        "delivered": 1,
        "skipped": 0,
        "failed": 1,
        "discarded": 0,
        "unknown": 0,
        "total": 3,
    }


async def test_get_event_404():
    store = FakeAdminStore()

    with pytest.raises(NotFound) as excinfo:
        await GetAdminEvent(store).execute(404)

    assert excinfo.value.code == "event.not_found"


def test_delivery_summary_keeps_unknown_statuses_visible():
    # 没见过的状态不能被算成 pending——那会让后台看起来一切正常
    summary = delivery_summary([_wake(1, status="weird")])

    assert summary["unknown"] == 1
    assert summary["pending"] == 0


# ---------------------------------------------------------------------- 重放


async def test_replay_resets_existing_wake_and_enqueues_missing_agent():
    store = FakeAdminStore()
    store.events[1] = _event(1)
    store.policies = [_policy(5, priority=3), _policy(6)]
    store.wakes = [
        _wake(1, event_id=1, agent_id=5, status=WakeStatus.DONE.value, attempts=2)
    ]

    result = await ReplayEvent(store).execute(1, actor_id="42", now=NOW)

    assert result["event_id"] == 1
    assert result["reset"] == [5]
    assert result["enqueued"] == [6]
    assert result["skipped"] == []
    # 不新建事件行：仍只有原事件（dedupe_key 幂等）
    assert list(store.events) == [1]
    by_agent = {wake.agent_id: wake for wake in store.wakes}
    assert by_agent[5].status == WakeStatus.QUEUED.value
    assert by_agent[5].attempts == 0
    assert by_agent[6].status == WakeStatus.QUEUED.value
    # 队列优先级 = 2 - min(policy.priority, event.severity)（越大越急）
    assert by_agent[5].priority == 1
    audit = store.audits[-1]
    assert audit.action == "event.replay"
    assert audit.actor_type == "admin" and audit.actor_id == "42"
    assert audit.subject_id == "1"
    assert audit.detail["agents"] == [5, 6]
    assert store.commits == 1


async def test_replay_is_idempotent_on_repeat():
    store = FakeAdminStore()
    store.events[1] = _event(1)
    store.policies = [_policy(5)]

    first = await ReplayEvent(store).execute(1, actor_id="42", now=NOW)
    second = await ReplayEvent(store).execute(1, actor_id="42", now=NOW)

    assert first["enqueued"] == [5]
    assert second["reset"] == [5]
    assert len(store.wakes) == 1


async def test_replay_skips_reflow_for_the_publishing_agent():
    store = FakeAdminStore()
    store.events[1] = _event(1, origin="agent:5", created_at=NOW)
    store.policies = [_policy(5)]

    result = await ReplayEvent(store).execute(1, actor_id="42", now=NOW)

    assert result["skipped"] == [{"agent_id": 5, "reason": "reflow"}]
    assert store.wakes == []


async def test_replay_ignores_unsubscribed_agents():
    store = FakeAdminStore()
    store.events[1] = _event(1, event_type="risk.stop_loss")
    store.policies = [_policy(5, on=["market.*"])]

    result = await ReplayEvent(store).execute(1, actor_id="42", now=NOW)

    assert result == {"event_id": 1, "enqueued": [], "reset": [], "skipped": []}


async def test_replay_404():
    store = FakeAdminStore()

    with pytest.raises(NotFound):
        await ReplayEvent(store).execute(1, actor_id="42")


# -------------------------------------------------------------------- 死信队列


async def test_dead_letters_list_orders_by_attempts_and_hides_discarded():
    store = FakeAdminStore()
    store.events[1] = _event(1)
    store.events[2] = _event(2)
    store.wakes = [
        _wake(1, event_id=1, status=WakeStatus.DEAD.value, attempts=4),
        _wake(2, event_id=2, status=WakeStatus.DEAD.value, attempts=9),
        _wake(3, event_id=1, agent_id=8, status=WakeStatus.DISCARDED.value),
    ]

    result = await ListDeadLetters(store).execute(page=1, page_size=10)

    assert result["total"] == 2
    assert [item["attempts"] for item in result["items"]] == [9, 4]
    assert result["items"][0]["event"]["type"] == "market.limit_up"
    assert result["items"][0]["event"]["subject_id"] == "600519.SH"


async def test_requeue_dead_letter_resets_attempts_and_audits():
    store = FakeAdminStore()
    store.events[1] = _event(1)
    store.wakes = [
        _wake(1, event_id=1, agent_id=5, status=WakeStatus.DEAD.value, attempts=4)
    ]

    result = await RequeueDeadLetter(store).execute(1, actor_id="42", now=NOW)

    assert result["status"] == WakeStatus.QUEUED.value
    assert store.wakes[0].status == WakeStatus.QUEUED.value
    assert store.wakes[0].attempts == 0
    audit = store.audits[-1]
    assert audit.action == "event.dlq_requeue"
    assert audit.subject_type == "wake_queue" and audit.subject_id == "1"
    assert audit.detail["event_id"] == 1 and audit.detail["attempts"] == 4


async def test_requeue_rejects_non_dead_wake():
    store = FakeAdminStore()
    store.wakes = [_wake(1, status=WakeStatus.QUEUED.value)]

    with pytest.raises(Conflict) as excinfo:
        await RequeueDeadLetter(store).execute(1, actor_id="42")

    assert excinfo.value.code == "event.not_dead"


async def test_discard_dead_letter_requires_reason():
    store = FakeAdminStore()
    store.wakes = [_wake(1, status=WakeStatus.DEAD.value, attempts=4)]

    with pytest.raises(InvalidArgument) as excinfo:
        await DiscardDeadLetter(store).execute(1, reason="   ", actor_id="42")

    assert excinfo.value.code == "event.discard_reason_required"
    assert store.audits == []
    assert store.wakes[0].status == WakeStatus.DEAD.value


async def test_discard_marks_status_and_keeps_reason_in_audit():
    store = FakeAdminStore()
    store.events[1] = _event(1)
    store.wakes = [
        _wake(1, event_id=1, agent_id=5, status=WakeStatus.DEAD.value, attempts=4)
    ]

    result = await DiscardDeadLetter(store).execute(
        1, reason="agent 已下线，事件过期", actor_id="42", now=NOW
    )

    assert result["status"] == WakeStatus.DISCARDED.value
    assert store.wakes[0].status == WakeStatus.DISCARDED.value
    assert store.audits[-1].action == "event.dlq_discard"
    assert store.audits[-1].detail["reason"] == "agent 已下线，事件过期"
    # 丢弃后不再出现在死信列表
    listed = await ListDeadLetters(store).execute()
    assert listed["total"] == 0


async def test_discard_404():
    store = FakeAdminStore()

    with pytest.raises(NotFound) as excinfo:
        await DiscardDeadLetter(store).execute(9, reason="x", actor_id="42")

    assert excinfo.value.code == "event.dead_letter_not_found"


# ------------------------------------------------------------------ 手动发事件


async def test_publish_admin_event_forces_admin_origin_and_audits():
    store = FakeAdminStore()
    store.policies = [_policy(5, on=["market.*"], priority=2)]

    result = await PublishAdminEvent(store).execute(
        event_type="market.break_board",
        subject_type="stock",
        subject_id="600519.SH",
        payload={"symbol": "600519.SH"},
        dedupe_key=None,
        severity=0,
        trace_id="t-admin",
        as_of=None,
        actor_id="42",
        now=NOW,
    )

    assert result["created"] is True
    assert result["event"]["origin"] == "admin:42"
    assert result["event"]["severity"] == 0
    assert result["woken_agents"] == [5]
    assert store.wakes[0].priority == 2  # P0 → 队列最高档（越大越急）
    audit = store.audits[-1]
    assert audit.action == "event.publish"
    assert audit.actor_id == "42" and audit.subject_id == str(result["event"]["id"])
    assert audit.detail["woken_agents"] == [5]


async def test_publish_admin_event_rejects_p2():
    store = FakeAdminStore()

    with pytest.raises(InvalidArgument) as excinfo:
        await PublishAdminEvent(store).execute(
            event_type="market.limit_up",
            subject_type="stock",
            subject_id="600519.SH",
            payload={},
            dedupe_key=None,
            severity=2,
            trace_id=None,
            as_of=None,
            actor_id="42",
        )

    assert excinfo.value.code == "event.severity_not_allowed"
    assert store.events == {}


async def test_publish_admin_event_rejects_unregistered_type():
    store = FakeAdminStore()

    with pytest.raises(InvalidArgument) as excinfo:
        await PublishAdminEvent(store).execute(
            event_type="made.up",
            subject_type="stock",
            subject_id="600519.SH",
            payload={},
            dedupe_key=None,
            severity=0,
            trace_id=None,
            as_of=None,
            actor_id="42",
        )

    assert excinfo.value.code == "event.type_not_registered"


async def test_publish_admin_event_is_idempotent_on_dedupe_key():
    store = FakeAdminStore()
    kwargs: dict[str, Any] = {
        "event_type": "risk.daily_loss_limit",
        "subject_type": "agent",
        "subject_id": "5",
        "payload": {},
        "dedupe_key": "manual:1",
        "severity": 0,
        "trace_id": None,
        "as_of": None,
        "actor_id": "42",
        "now": NOW,
    }

    first = await PublishAdminEvent(store).execute(**kwargs)
    second = await PublishAdminEvent(store).execute(**kwargs)

    assert first["created"] is True and second["created"] is False
    assert len(store.events) == 1
    assert store.audits[-1].detail["created"] is False


# --------------------------------------------------------------- 路由过滤口径


class _DummySession:
    """过滤校验在触库之前就抛，所以给个占位 session 足够。"""


async def test_route_rejects_unknown_severity():
    with pytest.raises(DomainError) as excinfo:
        await admin_list_events(None, _DummySession(), severities=[5])

    assert excinfo.value.code == "event.invalid_filter"
    assert excinfo.value.http_status == 400


async def test_route_rejects_unregistered_event_type():
    with pytest.raises(DomainError) as excinfo:
        await admin_list_events(None, _DummySession(), types=["market.nope"])

    assert excinfo.value.code == "event.invalid_filter"


async def test_route_rejects_bad_iso_time():
    with pytest.raises(DomainError) as excinfo:
        await admin_list_events(None, _DummySession(), from_="昨天")

    assert excinfo.value.code == "event.invalid_filter"


async def test_route_rejects_reversed_time_window():
    with pytest.raises(DomainError) as excinfo:
        await admin_list_events(
            None, _DummySession(), from_="2026-11-22T09:30:00", to="2026-11-21T09:30:00"
        )

    assert excinfo.value.code == "event.invalid_filter"


async def test_route_normalizes_valid_filters():
    store = FakeAdminStore()
    await _seed(store, 1)

    result = await admin_list_events(
        None,
        _SessionWith(store),
        types=[" market.limit_up ", ""],
        severities=[1, 1],
        from_="2026-11-22T09:00:00",
    )

    assert store.last_find["types"] == ["market.limit_up"]
    assert store.last_find["severities"] == [1]
    # 无时区的 ISO 按上海墙上时间换算 UTC
    assert store.last_find["since"] == datetime(2026, 11, 22, 1, 0, tzinfo=UTC)
    assert result["data"]["total"] == 1


class _SessionWith:
    """让路由把手里的 session 交由 Fake 存储处理（`SqlEventStore(session)` 的替代）。"""

    def __init__(self, store: FakeAdminStore) -> None:
        self.store = store


@pytest.fixture(autouse=True)
def _patch_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """路由里 `SqlEventStore(session)` 换成 Fake：只替换构造函数，逻辑仍然走真用例。"""
    from app.shared.events.api import admin_events_routes as module

    def fake_store(session: Any) -> FakeAdminStore:
        store = getattr(session, "store", None)
        return store if isinstance(store, FakeAdminStore) else FakeAdminStore()

    monkeypatch.setattr(module, "SqlEventStore", fake_store)


# ------------------------------------------------------------ P0 闭环视图

class FakeDirectory:
    """`AgentDirectoryPort` 的内存实现（真实实现查 `agent` + `user_account`）。"""

    def __init__(self, infos: dict[int, AgentSummary] | None = None) -> None:
        self.infos = infos or {}

    async def get_many(self, agent_ids: list[int]) -> dict[int, AgentSummary]:
        return {agent_id: self.infos[agent_id] for agent_id in agent_ids if agent_id in self.infos}


class FakeAudience:
    """`AccountAudiencePort` 的内存实现：账户 → 绑定它的 agent。"""

    def __init__(self, mapping: dict[UUID, set[UUID]] | None = None) -> None:
        self.mapping = mapping or {}
        self.asked: list[UUID] = []

    async def agents_for_account(self, account_id: UUID) -> set[UUID]:
        self.asked.append(account_id)
        return self.mapping.get(account_id, set())


def _run(
    run_id: int,
    *,
    agent_id: int,
    wake_id: int,
    state: str = "ok",
    outcome: str = "acted",
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    token_used: int = 0,
) -> RunRecord:
    return RunRecord(
        id=run_id,
        agent_id=agent_id,
        session_id=f"wake:{wake_id}",
        state=state,
        outcome=outcome,
        token_used=token_used,
        started_at=started_at or NOW,
        ended_at=ended_at,
    )


async def test_delivery_joins_run_window_and_recomputes_match():
    store = FakeAdminStore()
    store.events[1] = _event(1, event_type="market.limit_up", severity=1)
    store.policies = [_policy(5, on=["market.*"]), _policy(6, on=["analysis.*"])]
    store.wakes = [_wake(1, event_id=1, agent_id=5, status=WakeStatus.DONE.value)]
    store.runs = [
        _run(
            9,
            agent_id=5,
            wake_id=1,
            started_at=NOW,
            ended_at=NOW + timedelta(seconds=30),
            token_used=120,
        )
    ]
    store.outputs = [
        {"agent_id": 5, "kind": "note", "id": 3, "title": "笔记 · 加仓", "at": NOW + timedelta(seconds=10)},
        # 窗口外的产出不能被算进这一轮（它属于之后某轮）
        {"agent_id": 5, "kind": "note", "id": 4, "title": "笔记 · 太晚", "at": NOW + timedelta(minutes=5)},
    ]
    store.receipts[(5, 1)] = {"outcome": "acted", "summary": "已加仓"}
    directory = FakeDirectory(
        {5: AgentSummary(agent_id=5, name="Alpha", status="active", owner_username="boss")}
    )

    result = await GetAdminEventDelivery(store, directory).execute(1)

    rows = {row["agent"]["id"]: row for row in result["rows"]}
    assert rows[5]["agent"] == {
        "id": 5,
        "name": "Alpha",
        "status": "active",
        "owner_username": "boss",
    }
    # 重算不是历史：source 必须写清口径
    assert rows[5]["matched"] == {
        "covered": True,
        "pattern": "market.*",
        "source": "current_policy",
    }
    assert rows[5]["delivery"]["status"] == "done"
    assert rows[5]["delivery"]["via"] == "subscription"
    assert rows[5]["gate"]["reason"] is None
    assert rows[5]["run"]["run_id"] == 9
    assert rows[5]["run"]["duration_ms"] == 30_000
    assert rows[5]["run"]["token_used"] == 120
    assert [output["id"] for output in rows[5]["run"]["outputs"]] == [3]
    assert rows[5]["receipt"] == {"outcome": "acted", "summary": "已加仓"}
    # 当前没订阅、也没有投递/跳过记录的 agent 不该出现在矩阵里（没有候选资格）
    assert 6 not in rows
    assert result["summary"] == {
        "candidates": 1,
        "delivered": 1,
        "skipped": 0,
        "failed": 0,
        "no_wake": 0,
    }


async def test_delivery_reads_skip_reasons_and_flags_the_honest_gap():
    store = FakeAdminStore()
    store.events[1] = _event(1, event_type="market.limit_up", severity=1)
    store.policies = [_policy(5), _policy(6), _policy(7)]
    # 5：命中但发布时被冷却拦下（落表的原因）
    store.skips[(5, 1)] = "wake_cooldown"
    # 6：命中了、却既没唤醒项也没闸门记录——这是要摆到台面上的历史缺口
    # 7：有唤醒项，但认领时被预算拦下（skipped 状态）
    store.wakes = [_wake(1, event_id=1, agent_id=7, status=WakeStatus.SKIPPED.value)]

    result = await GetAdminEventDelivery(store, FakeDirectory()).execute(1)

    rows = {row["agent"]["id"]: row for row in result["rows"]}
    assert rows[5]["gate"]["reason"] == "wake_cooldown"
    assert rows[5]["delivery"] is None
    assert rows[6]["gate"]["reason"] is None and rows[6]["delivery"] is None
    assert rows[7]["delivery"]["status"] == "skipped"
    assert result["summary"] == {
        "candidates": 3,
        "delivered": 0,
        "skipped": 2,
        "failed": 0,
        "no_wake": 1,
    }


async def test_delivery_recomputes_subscription_level_gates():
    store = FakeAdminStore()
    store.events[1] = _event(
        1,
        event_type="market.limit_up",
        severity=1,
        payload={"symbol": "000001.SZ", "target_agent_id": 8},
    )
    store.policies = [
        _policy(5, where={"symbol": "600519.SH"}),  # 订了类型，where 不匹配
        _policy(6, budget={"max_severity": 0}),  # 订了类型，级别被上限挡下
        _policy(7),  # 订了类型，但事件定向给了别人
        _policy(9, on=["analysis.*"]),  # 完全没订阅这类事件：不进矩阵
    ]

    result = await GetAdminEventDelivery(store, FakeDirectory()).execute(1)

    rows = {row["agent"]["id"]: row for row in result["rows"]}
    assert set(rows) == {5, 6, 7}
    assert rows[5]["gate"]["reason"] == "unsubscribed"
    assert rows[5]["matched"] == {
        "covered": True,
        "pattern": "market.*",
        "source": "current_policy",
    }
    assert rows[6]["gate"]["reason"] == "severity_capped"
    assert rows[7]["gate"]["reason"] == "targeted_away"
    assert result["summary"] == {
        "candidates": 3,
        "delivered": 0,
        "skipped": 3,
        "failed": 0,
        "no_wake": 0,
    }


async def test_delivery_recomputes_scoped_out_for_agent_events():
    agent_five = UUID(int=5)
    agent_six = UUID(int=6)
    store = FakeAdminStore()
    store.events[1] = _event(
        1, event_type="agent.agenda_due", payload={"agent_id": str(agent_five)}
    )
    store.policies = [
        _policy(agent_five, on=["agent.*"]),
        _policy(agent_six, on=["agent.*"]),
    ]
    store.wakes = [
        _wake(1, event_id=1, agent_id=agent_five, status=WakeStatus.DONE.value)
    ]

    result = await GetAdminEventDelivery(store, FakeDirectory()).execute(1)

    rows = {row["agent"]["id"]: row for row in result["rows"]}
    assert set(rows) == {agent_five, agent_six}
    assert rows[agent_five]["gate"]["reason"] is None
    assert rows[agent_six]["gate"]["reason"] == "scoped_out"
    assert rows[agent_six]["matched"]["covered"] is True
    assert rows[agent_six]["delivery"] is None
    assert result["summary"] == {
        "candidates": 2,
        "delivered": 1,
        "skipped": 1,
        "failed": 0,
        "no_wake": 0,
    }


async def test_delivery_recomputes_scoped_out_for_account_events():
    account_id = uuid4()
    agent_five = UUID(int=5)
    agent_six = UUID(int=6)
    store = FakeAdminStore()
    store.events[1] = _event(
        1,
        event_type="trading.order_filled",
        payload={"account_id": str(account_id)},
    )
    store.policies = [
        _policy(agent_five, on=["trading.*"]),
        _policy(agent_six, on=["trading.*"]),
    ]
    store.wakes = [_wake(1, event_id=1, agent_id=agent_five)]
    audience = FakeAudience({account_id: {agent_five}})

    with_audience = await GetAdminEventDelivery(store, FakeDirectory(), audience).execute(1)
    without_audience = await GetAdminEventDelivery(store, FakeDirectory()).execute(1)

    rows = {row["agent"]["id"]: row for row in with_audience["rows"]}
    assert set(rows) == {agent_five, agent_six}
    assert rows[agent_six]["gate"]["reason"] == "scoped_out"
    assert audience.asked == [account_id]
    # 未装配受众时与发布侧同口径退化为广播：宁可少报一个原因，不能凭空说它被排除
    fallback = {row["agent"]["id"]: row for row in without_audience["rows"]}
    assert fallback[agent_six]["gate"]["reason"] is None
    assert without_audience["summary"]["no_wake"] == 1


async def test_delivery_keeps_history_rows_after_unsubscribe():
    store = FakeAdminStore()
    store.events[1] = _event(1, event_type="market.limit_up")
    store.policies = [_policy(5, on=["analysis.*"])]
    store.wakes = [_wake(1, event_id=1, agent_id=5, status=WakeStatus.DONE.value)]

    result = await GetAdminEventDelivery(store, FakeDirectory()).execute(1)

    rows = {row["agent"]["id"]: row for row in result["rows"]}
    # 历史行不能因为「现在退订了」就凭空消失：要显示它当前为什么不会再投
    assert set(rows) == {5}
    assert rows[5]["matched"] == {
        "covered": False,
        "pattern": None,
        "source": "current_policy",
    }
    assert rows[5]["gate"]["reason"] == "unsubscribed"
    assert result["summary"] == {
        "candidates": 0,
        "delivered": 1,
        "skipped": 0,
        "failed": 0,
        "no_wake": 0,
    }


async def test_delivery_limit_truncates_rows_but_not_summary():
    store = FakeAdminStore()
    store.events[1] = _event(1, event_type="market.limit_up", severity=1)
    store.policies = [_policy(5), _policy(6)]

    result = await GetAdminEventDelivery(store, FakeDirectory()).execute(1, limit=1)

    assert len(result["rows"]) == 1
    assert result["summary"]["candidates"] == 2
    assert result["summary"]["no_wake"] == 2


async def test_delivery_404():
    with pytest.raises(NotFound) as excinfo:
        await GetAdminEventDelivery(FakeAdminStore(), FakeDirectory()).execute(404)

    assert excinfo.value.code == "event.not_found"


def test_delivery_summary_separates_skipped_from_delivered():
    # 「已收尾」不是「投出去了」：认领时被预算挡下的行要单独成档
    summary = delivery_summary(
        [
            _wake(1, status=WakeStatus.DONE.value),
            _wake(2, status=WakeStatus.SKIPPED.value),
        ]
    )

    assert summary["delivered"] == 1
    assert summary["skipped"] == 1


async def test_delivery_matrix_falls_back_to_ledger_rows():
    """唤醒行被合并/清理后，投递账本行仍要出现在矩阵里（item 425）。"""
    agent_id = uuid4()
    other_id = uuid4()
    store = FakeAdminStore()
    store.events[1] = _event(1, event_type="market.limit_up", severity=1)
    store.policies = [_policy(agent_id), _policy(other_id)]
    # other 的唤醒项还在；agent 的唤醒行已被合并删除，只剩账本行（已回执）。
    store.wakes = [_wake(1, event_id=1, agent_id=other_id, status=WakeStatus.QUEUED.value)]
    store.deliveries = [
        DeliveryRecord(
            id=1,
            event_id=1,
            consumer_kind="agent",
            consumer_id=str(agent_id),
            mode="subscription",
            status="acked",
            payload={"wake_id": 9},
            attempts=1,
            wake_id=None,
            delivered_at=NOW,
            claimed_at=NOW,
            consumed_at=NOW,
            acked_at=NOW,
        ),
        # 非 agent 的行（user/room/feishu）不进 agent 矩阵
        DeliveryRecord(
            id=2,
            event_id=1,
            consumer_kind="user",
            consumer_id=str(uuid4()),
            mode="targeted",
            status="acked",
            payload={},
            attempts=0,
        ),
    ]

    result = await GetAdminEventDelivery(store, FakeDirectory()).execute(1)

    rows = {row["agent"]["id"]: row for row in result["rows"]}
    assert set(rows) == {agent_id, other_id}
    # 结算成唤醒词汇，前端 StatusBadge / rollup 都不用改口径
    ledger = rows[agent_id]["delivery"]
    assert (ledger["status"], ledger["via"], ledger["ledger_status"]) == (
        "done",
        "ledger",
        "acked",
    )
    assert (ledger["wake_id"], ledger["attempts"]) == (None, 1)
    assert ledger["acknowledged_at"] is not None
    # 有唤醒项的行仍以唤醒为准，不被账本抢口径
    assert rows[other_id]["delivery"]["via"] == "subscription"
    # 只有已回执（done）算 delivered；queued 仍是 pending，不进任何一档
    assert result["summary"] == {
        "candidates": 2,
        "delivered": 1,
        "skipped": 0,
        "failed": 0,
        "no_wake": 0,
    }
