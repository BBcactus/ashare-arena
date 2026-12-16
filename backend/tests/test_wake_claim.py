"""唤醒认领交接单测（不连库）：SSE 只通知、认领只归 listener、超租约回收。

wake 88 事故：SSE 端点在服务端 `ClaimWakes` 后把载荷丢掉，listener 再轮询
只能拿到 queued，永远执行不了 → dead。这里锁死三条不变式。
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

from app.shared.events.application.wake import (
    ClaimWakes,
    PeekWakes,
    ReapStaleClaims,
)
from app.shared.events.domain.models import (
    EventRecord,
    RunRecord,
    WakeItem,
)
from app.shared.kernel.time import now_utc


class FakeStore:
    """事件端口最小实现：只要 wake_queue + run_record 两张表。"""

    def __init__(self) -> None:
        self.wakes: list[WakeItem] = []
        self.runs: dict[str, RunRecord] = {}
        self.events: dict[int, EventRecord] = {}
        self.commits = 0
        self._next_run = 1

    # -- 测试布置 ------------------------------------------------------

    def add_wake(
        self,
        wake_id: int,
        *,
        agent_id: int = 3,
        status: str = "queued",
        attempts: int = 1,
        claimed_at=None,
        run_after=None,
        event_id: int | None = None,
    ) -> WakeItem:
        wake = WakeItem(
            id=wake_id,
            agent_id=agent_id,
            event_id=event_id or wake_id,
            priority=2,
            status=status,
            attempts=attempts,
            run_after=run_after,
            claimed_at=claimed_at,
            created_at=now_utc(),
        )
        self.wakes.append(wake)
        return wake

    def add_run(self, wake_id: int, *, state: str = "running") -> RunRecord:
        run = RunRecord(
            id=self._next_run,
            agent_id=3,
            session_id=f"wake:{wake_id}",
            state=state,
            outcome=None,
            token_used=0,
            started_at=now_utc(),
            ended_at=None,
        )
        self._next_run += 1
        self.runs[run.session_id] = run
        return run

    # -- 端口 ----------------------------------------------------------

    async def list_wakes(
        self, *, agent_id: int | None = None, status: str | None = None, ready_at=None, limit: int = 50
    ) -> list[WakeItem]:
        rows = [
            w
            for w in self.wakes
            if (agent_id is None or w.agent_id == agent_id)
            and (status is None or w.status == status)
            and (ready_at is None or w.run_after is None or w.run_after <= ready_at)
        ]
        return rows[:limit]

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after=None,
    ) -> None:
        for i, wake in enumerate(self.wakes):
            if wake.id != wake_id:
                continue
            self.wakes[i] = replace(
                wake,
                status=status,
                attempts=wake.attempts if attempts is None else attempts,
                run_after=run_after if run_after is not None else wake.run_after,
            )
            return

    async def claim_wakes(self, *, limit: int, now, agent_id: int | None = None) -> list[WakeItem]:
        claimed: list[WakeItem] = []
        for i, wake in enumerate(self.wakes):
            if len(claimed) >= limit:
                break
            if wake.status != "queued":
                continue
            if agent_id is not None and wake.agent_id != agent_id:
                continue
            if wake.run_after is not None and wake.run_after > now:
                continue
            self.wakes[i] = replace(
                wake, status="claimed", claimed_at=now, attempts=wake.attempts + 1
            )
            claimed.append(self.wakes[i])
        return claimed

    async def sum_tokens_since(self, agent_id: int, since) -> int:
        """本用例不测预算：没有用量 = 0，三级闸都不触发（超预算用例见 test_token_budget_*）。"""
        return 0

    async def sum_room_tokens_since(self, room_id: int, since) -> int:
        return 0

    async def get_event(self, event_id: int) -> EventRecord | None:
        return self.events.get(event_id)

    async def open_run(
        self,
        *,
        agent_id: int,
        session_id: str,
        origin: str,
        access: str,
        room_id: int | None = None,
        trigger_event_id: int | None = None,
    ) -> RunRecord:
        run = RunRecord(
            id=self._next_run,
            agent_id=agent_id,
            session_id=session_id,
            state="running",
            outcome=None,
            token_used=0,
            started_at=now_utc(),
            ended_at=None,
            origin=origin,
            access=access,
        )
        self._next_run += 1
        self.runs[session_id] = run
        return run

    async def get_run_by_session(self, session_id: str) -> RunRecord | None:
        return self.runs.get(session_id)

    async def commit(self) -> None:
        self.commits += 1


def test_peek_reports_queued_wake_without_claiming() -> None:
    store = FakeStore()
    wake = store.add_wake(88)

    found = asyncio_run(PeekWakes(store).execute(agent_id=3))

    assert [w.id for w in found] == [wake.id]
    assert store.wakes[0].status == "queued"  # 只看一眼，绝不改状态


def test_peek_skips_wake_scheduled_in_future() -> None:
    store = FakeStore()
    store.add_wake(90, run_after=now_utc() + timedelta(minutes=5))

    assert asyncio_run(PeekWakes(store).execute(agent_id=3)) == []


def test_claim_removes_wake_from_peek() -> None:
    store = FakeStore()
    store.add_wake(88)

    claimed = asyncio_run(ClaimWakes(store).execute(agent_id=3))
    found = asyncio_run(PeekWakes(store).execute(agent_id=3))

    assert [w.id for w, _ in claimed] == [88]
    assert found == []
    assert store.wakes[0].status == "running"


def test_stale_claim_requeues_without_burning_attempt() -> None:
    store = FakeStore()
    store.add_wake(
        88, status="claimed", attempts=2, claimed_at=now_utc() - timedelta(minutes=5)
    )

    requeued = asyncio_run(ReapStaleClaims(store).execute())

    assert [w.id for w in requeued] == [88]
    assert store.wakes[0].status == "queued"
    assert store.wakes[0].attempts == 1  # 认领时 +1，回收回退


def test_fresh_claim_and_running_run_are_kept() -> None:
    store = FakeStore()
    store.add_wake(88, status="claimed", claimed_at=now_utc())
    store.add_wake(
        89,
        status="claimed",
        claimed_at=now_utc() - timedelta(minutes=5),
    )
    store.add_run(89)

    requeued = asyncio_run(ReapStaleClaims(store).execute())

    assert requeued == []
    assert store.wakes[0].status == "claimed"
    assert store.wakes[1].status == "claimed"


def test_reaped_claim_can_be_claimed_again() -> None:
    store = FakeStore()
    store.add_wake(
        88, status="claimed", attempts=2, claimed_at=now_utc() - timedelta(minutes=5)
    )
    asyncio_run(ReapStaleClaims(store).execute())

    again = asyncio_run(ClaimWakes(store).execute(agent_id=3))

    assert [w.id for w, _ in again] == [88]
    assert store.wakes[0].status == "running"
    assert store.wakes[0].attempts == 2


def asyncio_run(coro):
    return asyncio.run(coro)
