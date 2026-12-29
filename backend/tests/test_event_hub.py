"""事件中枢单测：类型目录 / 发布五道关 / 唤醒队列容错契约。

不连库：`FakeStore` 复现 `EventStorePort` 的语义（dedupe、SKIP LOCKED、预算计数）。
连库语义（唯一索引、`FOR UPDATE`）由 `alembic upgrade head` + 集成测试覆盖。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.shared.events.application.publish import (
    REFLOW_GUARD_SECONDS,
    PublishEvent,
)
from app.shared.events.application.wake import (
    MAX_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    ClaimWakes,
    CompleteWake,
    FailWake,
    ReapTimeouts,
    RequeueUnexecutedWake,
    expired_receipt_fact,
    session_of,
)
from app.shared.events.domain.budget import billed
from app.shared.events.domain.catalog import (
    EVENT_SEVERITY,
    SCHEDULE_TYPES,
    is_registered,
    match_type,
    severity_of,
)
from app.shared.events.domain.liveness import RUN_HARD_CAP_SECONDS
from app.shared.events.domain.models import (
    AccessLevel,
    EventRecord,
    NewEvent,
    RunRecord,
    RunState,
    Severity,
    WakeItem,
    WakePolicyRecord,
    WakeStatus,
    access_for_origin,
)
from app.shared.events.domain.usage import TokenUsage
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from tests.support_events import RecordingSubscriptionSkips

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


class FakeStore(RecordingSubscriptionSkips):
    """事件流 + 唤醒队列 + 运行账的内存实现。"""

    def __init__(self) -> None:
        self.events: list[EventRecord] = []
        self.by_dedupe: dict[str, EventRecord] = {}
        self.policies: dict[int, WakePolicyRecord] = {}
        self.wakes: list[WakeItem] = []
        self.runs: dict[int, RunRecord] = {}
        self.commits = 0
        self._next_event = 1
        self._next_wake = 1
        self._next_run = 1
        self._now = NOW

    # -- 事件 -----------------------------------------------------------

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
            as_of=event.as_of or self._now,
            created_at=self._now,
        )
        self._next_event += 1
        self.events.append(record)
        self.by_dedupe[record.dedupe_key] = record
        return record, True

    async def get_event(self, event_id: int) -> EventRecord | None:
        return next((e for e in self.events if e.id == event_id), None)

    async def list_events(
        self,
        *,
        types: Sequence[str] | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[EventRecord]:
        rows = self.events
        if types:
            rows = [e for e in rows if e.type in types]
        if subject_type:
            rows = [e for e in rows if e.subject_type == subject_type]
        if subject_id:
            rows = [e for e in rows if e.subject_id == subject_id]
        if since:
            rows = [e for e in rows if e.created_at >= since]
        if until:
            rows = [e for e in rows if e.created_at <= until]
        return rows[offset : offset + limit]

    async def lock_publish_quota(self, *, key: str) -> None:
        # 内存 Fake 不跑并发：真实仓储用事务级 advisory lock 串行化配额判定
        return None

    async def count_events(
        self,
        *,
        types: Sequence[str] | None = None,
        origin: str | None = None,
        since: datetime | None = None,
        room_id: int | None = None,
    ) -> int:
        rows = self.events
        if types:
            rows = [e for e in rows if e.type in types]
        if origin:
            rows = [e for e in rows if e.origin == origin]
        # 群聊社交配额按房间计数（`payload.room_id` 在 SQL 里是 text 比较）
        if room_id is not None:
            rows = [e for e in rows if e.payload.get("room_id") == room_id]
        if since:
            rows = [e for e in rows if e.created_at >= since]
        return len(rows)

    # -- 订阅 -----------------------------------------------------------

    async def list_policies(
        self, *, agent_ids: Sequence[int] | None = None
    ) -> list[WakePolicyRecord]:
        rows = list(self.policies.values())
        if agent_ids:
            rows = [p for p in rows if p.agent_id in agent_ids]
        return rows

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        self.policies[policy.agent_id] = policy
        return policy

    # -- 唤醒队列 -------------------------------------------------------

    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        pending = {
            w.event_id for w in self.wakes if w.agent_id == agent_id and w.status == "queued"
        }
        return any(
            event.id in pending and event.type == event_type for event in self.events
        )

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
                status=WakeStatus.QUEUED.value,
                attempts=0,
                run_after=run_after,
                claimed_at=None,
                created_at=self._now,
            )
        )
        self._next_wake += 1
        return True

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return sum(
            1 for w in self.wakes if w.agent_id == agent_id and w.created_at >= since
        )
    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        # 测试里没有运行记录（= 0 token），token 预算不生效；要测超预算的用例自带假实现
        return 0


    async def claim_wakes(
        self, *, limit: int, now: datetime, agent_id: int | None = None
    ) -> list[WakeItem]:
        ready = [
            w
            for w in self.wakes
            if w.status == WakeStatus.QUEUED.value
            and (w.run_after is None or w.run_after <= now)
            and (agent_id is None or w.agent_id == agent_id)
        ][:limit]
        claimed: list[WakeItem] = []
        for w in ready:
            updated = WakeItem(
                id=w.id,
                agent_id=w.agent_id,
                event_id=w.event_id,
                priority=w.priority,
                status=WakeStatus.CLAIMED.value,
                attempts=w.attempts + 1,
                run_after=w.run_after,
                claimed_at=now,
                created_at=w.created_at,
            )
            self._replace_wake(updated)
            claimed.append(updated)
        return claimed

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after: datetime | None = None,
    ) -> None:
        current = next(w for w in self.wakes if w.id == wake_id)
        self._replace_wake(
            WakeItem(
                id=current.id,
                agent_id=current.agent_id,
                event_id=current.event_id,
                priority=current.priority,
                status=status,
                attempts=current.attempts if attempts is None else attempts,
                run_after=current.run_after if run_after is None else run_after,
                claimed_at=current.claimed_at,
                created_at=current.created_at,
            )
        )

    def _replace_wake(self, item: WakeItem) -> None:
        for i, w in enumerate(self.wakes):
            if w.id == item.id:
                self.wakes[i] = item
                return

    async def list_wakes(
        self,
        *,
        agent_id: int | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[WakeItem]:
        rows = self.wakes
        if agent_id is not None:
            rows = [w for w in rows if w.agent_id == agent_id]
        if status is not None:
            rows = [w for w in rows if w.status == status]
        return rows[:limit]

    async def lock_wake(self, wake_id: int) -> WakeItem | None:
        return await self.get_wake(wake_id)

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        return next((w for w in self.wakes if w.id == wake_id), None)

    # -- 运行账 ---------------------------------------------------------

    async def open_run(
        self,
        *,
        agent_id: int,
        session_id: str,
        origin: str = "",
        access: str = "held",
        room_id: int | None = None,
        trigger_event_id: int | None = None,
    ) -> RunRecord:
        run = RunRecord(
            id=self._next_run,
            agent_id=agent_id,
            session_id=session_id,
            state=RunState.RUNNING.value,
            outcome=None,
            token_used=0,
            started_at=self._now,
            ended_at=None,
            origin=origin,
            access=access,
            room_id=room_id,
        )
        self._next_run += 1
        self.runs[run.id] = run
        return run

    async def close_run(
        self,
        run_id: int,
        *,
        state: str,
        outcome: str | None = None,
        failure_reason: str | None = None,
        token_used: int = 0,
        ended_at: datetime | None = None,
        usage: TokenUsage | None = None,
        unmeasured_charge: int | None = None,
    ) -> None:
        usage, token_used = billed(usage, token_used=token_used, unmeasured_run_tokens=unmeasured_charge)
        run = self.runs[run_id]
        # 终态守卫（与 `SqlEventStore.close_run` 的 `WHERE state='running'` 对齐）
        if run.state != RunState.RUNNING.value:
            return
        self.runs[run_id] = RunRecord(
            id=run.id,
            agent_id=run.agent_id,
            session_id=run.session_id,
            state=state,
            outcome=outcome,
            failure_reason=failure_reason or None,
            token_used=token_used,
            started_at=run.started_at,
            ended_at=ended_at or self._now,
        )

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        """与 `SqlEventStore.backfill_run_usage` 同口径（item 224）：终态 + 未计量 + 实测才补。"""
        run = self.runs[run_id]
        if not usage.measured or run.state == RunState.RUNNING.value or run.token_measured:
            return False
        self.runs[run_id] = replace(
            run,
            token_used=usage.total,
            token_measured=True,
            token_input=usage.input,
            token_output=usage.output,
            token_cache_read=usage.cache_read,
            token_cache_write=usage.cache_write,
            token_billed=usage.total,
            usage_source=usage.source,
        )
        return True

    async def list_reapable_runs(
        self,
        *,
        now: datetime,
        grace_before: datetime,
        hard_cap_before: datetime,
    ) -> list[RunRecord]:
        """与 `SqlEventStore` 同判据；本假存储没有 listener channel = 老 listener。"""
        return [
            r
            for r in self.runs.values()
            if r.state == RunState.RUNNING.value and r.started_at < hard_cap_before
        ]

    async def get_run_by_session(self, session_id: str) -> RunRecord | None:
        """与 `SqlEventStore` 同语义：优先最新 running，否则最新一条。"""
        matched = [r for r in self.runs.values() if r.session_id == session_id]
        if not matched:
            return None
        running = [r for r in matched if r.state == RunState.RUNNING.value]
        return max(running or matched, key=lambda r: r.id)

    async def commit(self) -> None:
        self.commits += 1

    # -- 测试夹具 -------------------------------------------------------

    def subscribe(self, agent_id: int, *patterns: str, **budget) -> WakePolicyRecord:
        policy = WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=list(patterns),
            subscribe_where={},
            priority=2,
            budget=budget,
        )
        self.policies[agent_id] = policy
        return policy


def event(type_: str = "market.limit_up", **kwargs) -> NewEvent:
    payload = {"code": "600000", "test": True}
    return NewEvent(
        type=type_,
        subject_type="stock",
        subject_id="600000",
        payload=payload,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 类型目录
# ---------------------------------------------------------------------------


def test_catalog_matches_docs_terms() -> None:
    """事件 type 必须登记在目录里，severity 全在 0/1/2 三档。"""
    assert set(EVENT_SEVERITY.values()) <= {0, 1, 2}
    assert is_registered("market.limit_up")
    assert not is_registered("market.随便写的")
    assert severity_of("risk.stop_loss") == int(Severity.P0)
    assert severity_of("未知类型") == int(Severity.P2)  # 兜底 P2，不静默丢


def test_schedule_types_are_self_trigger_guarded() -> None:
    assert "schedule.open" in SCHEDULE_TYPES
    assert "market.limit_up" not in SCHEDULE_TYPES


@pytest.mark.parametrize(
    ("pattern", "event_type", "hit"),
    [
        ("market.limit_up", "market.limit_up", True),
        ("market.*", "market.limit_up", True),
        ("market.*", "risk.stop_loss", False),
        ("trading.order_filled", "trading.order_partial", False),
        ("*", "market.limit_up", True),
    ],
)
def test_match_type(pattern: str, event_type: str, hit: bool) -> None:
    assert match_type(pattern, event_type) is hit


# ---------------------------------------------------------------------------
# 发布：五道关
# ---------------------------------------------------------------------------


async def test_publish_unregistered_type_rejected() -> None:
    store = FakeStore()
    with pytest.raises(InvalidArgument, match="未注册的事件类型"):
        await PublishEvent(store).execute(event("market.不存在的类型"), now=NOW)


async def test_publish_agent_cannot_spawn_schedule_tick() -> None:
    store = FakeStore()
    store.subscribe(1, "schedule.*")
    with pytest.raises(Forbidden, match="防自激"):
        await PublishEvent(store).execute(
            event("schedule.open", origin="agent:1"), now=NOW
        )


async def test_publish_dedupe_returns_first_event_only() -> None:
    store = FakeStore()
    store.subscribe(1, "market.*")
    publisher = PublishEvent(store)
    first = await publisher.execute(event(dedupe_key="zt:600000"), now=NOW)
    second = await publisher.execute(event(dedupe_key="zt:600000"), now=NOW)

    assert first.created is True
    assert second.created is False
    assert second.event.id == first.event.id
    assert len(store.events) == 1
    assert len(store.wakes) == 1  # 重复发布不重复入队


async def test_publish_wakes_only_subscribed_agents() -> None:
    store = FakeStore()
    store.subscribe(1, "market.*")
    store.subscribe(2, "risk.*")
    receipt = await PublishEvent(store).execute(event("market.limit_up"), now=NOW)

    assert receipt.woken_agents == [1]
    assert [w.agent_id for w in store.wakes] == [1]


async def test_publish_where_filter() -> None:
    store = FakeStore()
    policy = WakePolicyRecord(
        agent_id=1,
        subscribe_on=["market.*"],
        subscribe_where={"pct": {"gte": 5}},
        priority=2,
        budget={},
    )
    store.policies[1] = policy
    publisher = PublishEvent(store)

    hit = await publisher.execute(
        NewEvent(
            type="market.limit_up",
            subject_type="stock",
            subject_id="600000",
            payload={"pct": 10},
        ),
        now=NOW,
    )
    assert hit.woken_agents == [1]

    miss = await publisher.execute(
        NewEvent(
            type="market.limit_up",
            subject_type="stock",
            subject_id="600001",
            payload={"pct": 1},
        ),
        now=NOW,
    )
    assert miss.woken_agents == []


async def test_publish_reflow_guard_blocks_self_echo() -> None:
    """agent 自己发的事件 60 秒内不回灌自己（防自激）。"""
    store = FakeStore()
    store.subscribe(1, "agent.*")
    publisher = PublishEvent(store)

    early = await publisher.execute(event("agent.self_trigger", origin="agent:1"), now=NOW)
    assert early.woken_agents == []
    assert early.skipped_agents == [1]

    late = await publisher.execute(
        event("agent.self_trigger", origin="agent:1", dedupe_key="late"),
        now=NOW + timedelta(seconds=REFLOW_GUARD_SECONDS + 1),
    )
    assert late.woken_agents == [1]


async def test_publish_budget_drops_p2_but_keeps_p0() -> None:
    """超每日唤醒预算：P1/P2 丢弃，P0 永远投递。"""
    store = FakeStore()
    store.subscribe(1, "market.*", "risk.*", max_wakes_per_day=1)
    publisher = PublishEvent(store)

    await publisher.execute(event("market.limit_up", dedupe_key="e1"), now=NOW)
    over = await publisher.execute(event("market.limit_up", dedupe_key="e2"), now=NOW)
    assert over.woken_agents == []
    assert over.skipped_agents == [1]

    critical = await publisher.execute(event("risk.stop_loss", dedupe_key="e3"), now=NOW)
    assert critical.woken_agents == [1]


async def test_publish_priority_is_queue_scale_of_policy_and_severity() -> None:
    store = FakeStore()
    store.policies[1] = WakePolicyRecord(
        agent_id=1, subscribe_on=["*"], subscribe_where={}, priority=2, budget={}
    )
    await PublishEvent(store).execute(event("risk.stop_loss"), now=NOW)
    # P0 → 队列最高档 2（越大越急）；P1→1、P2→0
    assert store.wakes[0].priority == 2


async def test_p2_same_type_coalesces_into_one_pending_wake() -> None:
    """P1/P2 同类事件只留一条未认领唤醒（巡检一次投 28 只涨停不该唤醒 28 次）。"""
    store = FakeStore()
    store.policies[1] = WakePolicyRecord(
        agent_id=1, subscribe_on=["market.*"], subscribe_where={}, priority=2, budget={}
    )
    publisher = PublishEvent(store)
    first = await publisher.execute(
        event("market.limit_up", dedupe_key="d1"), now=NOW
    )
    second = await publisher.execute(
        event("market.limit_up", dedupe_key="d2"), now=NOW
    )
    third = await publisher.execute(
        event("market.break_board", dedupe_key="d3"), now=NOW
    )

    assert first.woken_agents == [1]
    assert second.created is True and second.woken_agents == []  # 事件照落库，只是不重复唤醒
    assert second.skipped_agents == [1]
    assert third.woken_agents == [1]  # 不同类型另起一条
    assert len(store.wakes) == 2


async def test_p0_is_never_coalesced() -> None:
    """P0（风控/止损）必须每条都推——错过一次止损告警比刷屏危险得多。"""
    store = FakeStore()
    store.policies[1] = WakePolicyRecord(
        agent_id=1, subscribe_on=["risk.*"], subscribe_where={}, priority=0, budget={}
    )
    publisher = PublishEvent(store)
    await publisher.execute(event("risk.stop_loss", dedupe_key="a"), now=NOW)
    await publisher.execute(event("risk.stop_loss", dedupe_key="b"), now=NOW)
    assert len(store.wakes) == 2


# ---------------------------------------------------------------------------
# 唤醒队列：认领 / 收尾 / 重试 / 超时
# ---------------------------------------------------------------------------


async def _queued(store: FakeStore, *, agent_id: int = 1) -> WakeItem:
    store.subscribe(agent_id, "market.*")
    await PublishEvent(store).execute(
        event("market.limit_up", dedupe_key=f"e{len(store.events)}"), now=NOW
    )
    return store.wakes[-1]


async def test_claim_opens_run_and_marks_running() -> None:
    store = FakeStore()
    wake = await _queued(store)
    claimed = await ClaimWakes(store).execute(now=NOW)

    assert len(claimed) == 1
    item, run = claimed[0]
    assert item.id == wake.id
    assert run.session_id == session_of(wake) == f"wake:{wake.id}"
    assert run.state == RunState.RUNNING.value
    assert store.wakes[0].status == WakeStatus.RUNNING.value
    assert store.wakes[0].attempts == 1


async def test_claim_records_origin_and_access() -> None:
    """owner 显式指令 → full；平台自动事件 → held（`agent-listener.md` §6）。"""
    store = FakeStore()
    store.subscribe(1, "*")
    await PublishEvent(store).execute(
        event("human.directive", origin="human:1", dedupe_key="d1"), now=NOW
    )
    await PublishEvent(store).execute(
        event("market.limit_up", origin="scheduler", dedupe_key="d2"), now=NOW
    )

    claimed = await ClaimWakes(store).execute(now=NOW, limit=10)
    by_origin = {run.origin: run.access for _, run in claimed}

    assert by_origin["human:1"] == AccessLevel.FULL.value
    assert by_origin["scheduler"] == AccessLevel.HELD.value


def test_access_for_origin_defaults_to_held() -> None:
    assert access_for_origin("human:7") is AccessLevel.FULL
    assert access_for_origin("OWNER") is AccessLevel.FULL
    assert access_for_origin("agent:3") is AccessLevel.HELD
    assert access_for_origin("scheduler") is AccessLevel.HELD
    assert access_for_origin("") is AccessLevel.HELD


async def test_claim_respects_run_after() -> None:
    store = FakeStore()
    wake = await _queued(store)
    await store.update_wake(wake.id, status="queued", run_after=NOW + timedelta(seconds=30))

    assert await ClaimWakes(store).execute(now=NOW) == []
    assert len(await ClaimWakes(store).execute(now=NOW + timedelta(seconds=31))) == 1


async def test_claim_filters_by_agent_for_sse() -> None:
    store = FakeStore()
    await _queued(store, agent_id=1)
    await _queued(store, agent_id=2)

    claimed = await ClaimWakes(store).execute(now=NOW, agent_id=2)
    assert [item.agent_id for item, _ in claimed] == [2]


async def test_complete_wake_closes_run_and_is_idempotent() -> None:
    store = FakeStore()
    await _queued(store)
    (_, run) = (await ClaimWakes(store).execute(now=NOW))[0]

    result = await CompleteWake(store).execute(
        session_id=run.session_id, outcome="acted", summary="加了一笔", now=NOW
    )
    assert result["run_closed"] is True
    assert result["idempotent"] is False
    assert store.runs[run.id].state == RunState.OK.value
    assert store.runs[run.id].outcome == "acted"
    assert store.wakes[0].status == WakeStatus.DONE.value

    again = await CompleteWake(store).execute(
        session_id=run.session_id, outcome="acted", now=NOW
    )
    assert again["idempotent"] is True


async def test_complete_wake_rejects_bad_outcome_and_unknown_session() -> None:
    store = FakeStore()
    wake = await _queued(store)
    (_, run) = (await ClaimWakes(store).execute(now=NOW))[0]

    with pytest.raises(InvalidArgument, match="outcome"):
        await CompleteWake(store).execute(session_id=run.session_id, outcome="随便", now=NOW)
    with pytest.raises(NotFound):
        await CompleteWake(store).execute(session_id="wake:999", outcome="acted", now=NOW)
    assert wake.id  # 未污染


async def test_fail_wake_backs_off_then_goes_dead() -> None:
    store = FakeStore()
    wake = await _queued(store)
    (_, run) = (await ClaimWakes(store).execute(now=NOW))[0]

    await FailWake(store).execute(wake_id=wake.id, run_id=run.id, now=NOW)
    retried = store.wakes[0]
    assert retried.status == WakeStatus.QUEUED.value
    assert retried.run_after == NOW + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
    assert store.runs[run.id].state == RunState.FAILED.value

    # 反复「重新认领 → 再失败」到上限后进死信（attempts 只在认领时 +1）
    moment = NOW
    for _ in range(MAX_ATTEMPTS):
        moment += timedelta(seconds=600)
        claimed = await ClaimWakes(store).execute(now=moment)
        if not claimed:
            break
        _, next_run = claimed[0]
        await FailWake(store).execute(wake_id=wake.id, run_id=next_run.id, now=moment)
    assert store.wakes[0].status == WakeStatus.DEAD.value
    assert store.wakes[0].attempts >= MAX_ATTEMPTS


async def test_reap_timeouts_closes_stale_runs_and_requeues() -> None:
    """超时只代关 run；唤醒按退避回队（不走 dead）——见 test_wake_timeout_retry.py。

    这个假存储没有 listener channel，按老 listener 走 6 小时硬上限。
    """
    store = FakeStore()
    wake = await _queued(store)
    (_, run) = (await ClaimWakes(store).execute(now=NOW))[0]

    assert (
        await ReapTimeouts(store).execute(
            now=NOW + timedelta(seconds=RUN_HARD_CAP_SECONDS - 1)
        )
        == []
    )
    moment = NOW + timedelta(seconds=RUN_HARD_CAP_SECONDS + 1)
    reaped = await ReapTimeouts(store).execute(now=moment)
    assert [item.run.id for item in reaped] == [run.id]
    assert store.runs[run.id].state == RunState.TIMEOUT.value
    assert store.wakes[0].status == WakeStatus.QUEUED.value
    assert store.wakes[0].run_after == moment + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
    assert wake.id


async def test_redelivery_closes_current_run_and_ends_the_loop() -> None:
    """item 168 现场复盘：重投多轮，`wake.done` 只能关**当前**那条 run。

    线上 `wake:529` 攒了 4 条 `timeout`、同一个 batch 回放 4 次「已中断」：认领即开
    run，排队中的 run 没有心跳 → 判超时回队 → 再认领再开一条，而 `wake.done` 关的
    是最早那条旧 run（幂等 200），正在跑的那条永远关不掉。修好后：历史 run 原样保留，
    当前那条被关掉，唤醒转 done 且不再被认领。
    """
    store = FakeStore()
    wake = await _queued(store)

    # 第一轮：认领后长时间没轮到自己（线上排了 4 分钟），被 reaper 收成 timeout 回队
    (_, first) = (await ClaimWakes(store).execute(now=NOW))[0]
    reaped_at = NOW + timedelta(seconds=RUN_HARD_CAP_SECONDS + 1)
    await ReapTimeouts(store).execute(now=reaped_at)
    assert store.runs[first.id].state == RunState.TIMEOUT.value

    # 重投第二轮（退避 5 秒后）：开了一条新 run
    later = reaped_at + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
    (_, second) = (await ClaimWakes(store).execute(now=later))[0]
    assert second.id != first.id

    # 这一轮真的跑完：done 必须关 second
    fact = await CompleteWake(store).execute(
        session_id=session_of(wake), outcome="acted", now=later
    )
    assert fact["idempotent"] is False
    assert store.runs[second.id].state == RunState.OK.value
    assert store.runs[first.id].state == RunState.TIMEOUT.value  # 历史行不动
    assert store.wakes[0].status == WakeStatus.DONE.value

    # 重复 done（网络重试/重投）走幂等；这条唤醒也不会再被认领
    again = await CompleteWake(store).execute(
        session_id=session_of(wake), outcome="acted", now=later
    )
    assert again["idempotent"] is True
    assert await ClaimWakes(store).execute(now=later + timedelta(hours=1)) == []


async def test_expired_done_receipt_never_closes_the_current_run() -> None:
    """过期回执（旧 listener 跑完上一轮才回调）按 run_id 幂等拒绝（item 398 后续）。

    红线：同一 `wake:{id}` 被超时代关并重新认领后，迟到的 `wake.done` 不能关掉
    正在跑的新 run，也不能把唤醒落成 done——否则新一轮的事件流被静默掐断。
    """
    store = FakeStore()
    wake = await _queued(store)
    (_, first) = (await ClaimWakes(store).execute(now=NOW))[0]
    reaped_at = NOW + timedelta(seconds=RUN_HARD_CAP_SECONDS + 1)
    await ReapTimeouts(store).execute(now=reaped_at)
    later = reaped_at + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
    (_, second) = (await ClaimWakes(store).execute(now=later))[0]

    fact = await CompleteWake(store).execute(
        session_id=session_of(wake),
        outcome="acted",
        token_used=12_000,
        expected_run_id=first.id,
        now=later,
    )
    assert fact == expired_receipt_fact()
    assert store.runs[second.id].state == RunState.RUNNING.value, "当前 run 不许被关"
    assert store.wakes[0].status == WakeStatus.RUNNING.value, "唤醒不许落 done"

    # 当前这一轮自己收尾仍然正常
    done = await CompleteWake(store).execute(
        session_id=session_of(wake),
        outcome="acted",
        expected_run_id=second.id,
        now=later,
    )
    assert done["run_closed"] is True and done["idempotent"] is False
    assert store.runs[second.id].state == RunState.OK.value
    assert store.runs[first.id].state == RunState.TIMEOUT.value  # 历史行不动
    assert store.wakes[0].status == WakeStatus.DONE.value


async def test_expired_unexecuted_receipt_cannot_requeue_the_new_round() -> None:
    """同一条红线管 `attempt_executed=False`：旧 listener 一句「上游拒绝」不能把
    新一轮重新塞回队列（那会让新 run 白烧一次尝试额度）。"""
    store = FakeStore()
    wake = await _queued(store)
    (_, first) = (await ClaimWakes(store).execute(now=NOW))[0]
    reaped_at = NOW + timedelta(seconds=RUN_HARD_CAP_SECONDS + 1)
    await ReapTimeouts(store).execute(now=reaped_at)
    later = reaped_at + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
    (_, second) = (await ClaimWakes(store).execute(now=later))[0]
    attempts = store.wakes[0].attempts

    fact = await RequeueUnexecutedWake(store).execute(
        session_id=session_of(wake),
        reason="上游拒绝：认证失败；本轮未执行",
        expected_run_id=first.id,
        now=later,
    )
    assert fact == expired_receipt_fact()
    assert store.runs[second.id].state == RunState.RUNNING.value
    assert store.wakes[0].status == WakeStatus.RUNNING.value
    assert store.wakes[0].attempts == attempts
