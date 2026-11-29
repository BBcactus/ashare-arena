"""唤醒超时收尾：按退避回队重试，而不是直接进死信（`docs/agent-bridge.md` §5）。

超时（系统判卡死）和 `wake.failure`（agent 主动报错）是同一件事的两种触发源，
收尾口径必须一致：`attempts` 没用完就按 5s/30s/2min 回队列，用完才进死信。
run 记录的 state 仍记 `timeout`（不是 `failed`），否则「超时率」统计会失真。

不连库：`FakeStore` 只复现 `wake_queue` + `run_record` 两张表的语义。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.shared.events.application.wake import (
    MAX_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    FailWake,
    ReapTimeouts,
)
from app.shared.events.domain.budget import billed
from app.shared.events.domain.liveness import (
    RUN_HARD_CAP_SECONDS,
    RUN_LIVENESS_CAPABILITY,
)
from app.shared.events.domain.models import (
    RunRecord,
    RunState,
    WakeItem,
    WakeStatus,
)
from app.shared.events.domain.timeouts import StaleRun, TaskKind
from app.shared.events.domain.usage import TokenUsage
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


class FakeStore:
    """`wake_queue` + `run_record` 的内存实现：只写超时收尾用得上的方法。

    默认 `capabilities` 为空 = 老 listener（不上报 active_runs），只走 6 小时硬上限。
    """

    def __init__(self) -> None:
        self.wakes: list[WakeItem] = []
        self.runs: dict[int, RunRecord] = {}
        self.commits = 0
        self.capabilities: list[str] = []
        self._next_wake = 1
        self._next_run = 1

    # -- 测试布置 ------------------------------------------------------

    def seed(
        self,
        *,
        attempts: int = 1,
        session_id: str | None = None,
        started_at: datetime | None = None,
        last_heartbeat_at: datetime | None = None,
    ) -> tuple[WakeItem, RunRecord]:
        """造一条已认领的唤醒 + 一条 running 运行账（默认已超硬上限）。"""
        wake = WakeItem(
            id=self._next_wake,
            agent_id=1,
            event_id=100 + self._next_wake,
            priority=2,
            status=WakeStatus.RUNNING.value,
            attempts=attempts,
            run_after=None,
            claimed_at=NOW - timedelta(hours=8),
            created_at=NOW - timedelta(hours=8),
        )
        started = started_at or NOW - timedelta(seconds=RUN_HARD_CAP_SECONDS + 1)
        run = RunRecord(
            id=self._next_run,
            agent_id=1,
            session_id=session_id or f"wake:{wake.id}",
            state=RunState.RUNNING.value,
            outcome=None,
            token_used=0,
            started_at=started,
            ended_at=None,
            # 迁移把存量 running 行的 last_heartbeat_at 补成 started_at，假存储同口径
            last_heartbeat_at=started if last_heartbeat_at is None else last_heartbeat_at,
        )
        self._next_wake += 1
        self._next_run += 1
        self.wakes.append(wake)
        self.runs[run.id] = run
        return wake, run

    # -- 端口 ----------------------------------------------------------

    async def lock_wake(self, wake_id: int) -> WakeItem | None:
        return await self.get_wake(wake_id)

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        return next((w for w in self.wakes if w.id == wake_id), None)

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

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after: datetime | None = None,
    ) -> None:
        current = next(w for w in self.wakes if w.id == wake_id)
        self.wakes[self.wakes.index(current)] = WakeItem(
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
            ended_at=ended_at or NOW,
            origin=run.origin,
            access=run.access,
            last_heartbeat_at=run.last_heartbeat_at,
        )

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        """与 `SqlEventStore.backfill_run_usage` 同口径（item 224）：终态 + 未计量 + 实测才补。"""
        run = self.runs[run_id]
        if not usage.measured or run.state == RunState.RUNNING.value or run.token_measured:
            return False
        self.runs[run_id] = RunRecord(
            id=run.id,
            agent_id=run.agent_id,
            session_id=run.session_id,
            state=run.state,
            outcome=run.outcome,
            failure_reason=run.failure_reason,
            token_used=usage.total,
            started_at=run.started_at,
            ended_at=run.ended_at,
            origin=run.origin,
            access=run.access,
            last_heartbeat_at=run.last_heartbeat_at,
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
        """与 `SqlEventStore.list_reapable_runs` 同判据：心跳过期分支 + 硬上限分支。"""
        liveness = RUN_LIVENESS_CAPABILITY in self.capabilities
        return [
            r
            for r in self.runs.values()
            if r.state == RunState.RUNNING.value
            and (
                (
                    liveness
                    and r.last_heartbeat_at is not None
                    and r.last_heartbeat_at < grace_before
                )
                or r.started_at < hard_cap_before
            )
        ]

    async def commit(self) -> None:
        self.commits += 1


# ---------------------------------------------------------------------------
# 超时 → 按退避回队
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("attempts", "delay"),
    [
        (1, RETRY_BACKOFF_SECONDS[0]),
        (2, RETRY_BACKOFF_SECONDS[1]),
        (3, RETRY_BACKOFF_SECONDS[2]),
    ],
)
async def test_timeout_requeues_with_backoff(attempts: int, delay: int) -> None:
    store = FakeStore()
    wake, run = store.seed(attempts=attempts)

    reaped = await ReapTimeouts(store).execute(now=NOW)

    assert [item.run.id for item in reaped] == [run.id]
    assert store.wakes[0].status == WakeStatus.QUEUED.value
    assert store.wakes[0].run_after == NOW + timedelta(seconds=delay)
    assert wake.id  # 未被替换成别的行
    assert store.commits == 1


async def test_timeout_goes_dead_only_after_max_attempts() -> None:
    store = FakeStore()
    _, run = store.seed(attempts=MAX_ATTEMPTS)

    await ReapTimeouts(store).execute(now=NOW)

    assert store.wakes[0].status == WakeStatus.DEAD.value
    assert store.wakes[0].run_after is None
    assert store.runs[run.id].state == RunState.TIMEOUT.value


async def test_run_state_stays_timeout_not_failed() -> None:
    """回归：超时和 agent 报错在运行账里必须分得开，否则超时率统计会失真。"""
    for attempts in (1, MAX_ATTEMPTS):
        store = FakeStore()
        wake, run = store.seed(attempts=attempts)

        await ReapTimeouts(store).execute(now=NOW)

        assert store.runs[run.id].state == RunState.TIMEOUT.value
        assert wake.id


async def test_reap_returns_every_timed_out_run_and_skips_fresh_ones() -> None:
    """返回值语义不变：`reaped` = 这次代关了哪几个 run（带类型/时长/上限），跟唤醒最终去哪无关。"""
    store = FakeStore()
    stale_a, run_a = store.seed(attempts=1)
    stale_b, run_b = store.seed(attempts=1, session_id="chat:1")  # 非唤醒会话也照样代关
    _, run_fresh = store.seed(started_at=NOW)

    reaped = await ReapTimeouts(store).execute(now=NOW)

    assert isinstance(reaped, list)
    assert all(isinstance(item, StaleRun) for item in reaped)
    assert all(isinstance(item.run, RunRecord) for item in reaped)
    assert {item.run.id for item in reaped} == {run_a.id, run_b.id}
    # 采集/模型/会话各拿自己那一档上限：chat 会话走 model_call 档
    kinds = {item.run.session_id: item.kind for item in reaped}
    assert kinds["chat:1"] is TaskKind.MODEL_CALL
    assert store.runs[run_fresh.id].state == RunState.RUNNING.value
    assert stale_a.id != stale_b.id


async def test_custom_timeout_seconds_shifts_deadline() -> None:
    store = FakeStore()
    store.seed(attempts=1, started_at=NOW - timedelta(seconds=301))

    assert await ReapTimeouts(store, timeout_seconds=300).execute(now=NOW) != []
    store2 = FakeStore()
    store2.seed(attempts=1, started_at=NOW - timedelta(seconds=301))
    assert await ReapTimeouts(store2).execute(now=NOW) == []


# ---------------------------------------------------------------------------
# 口径对称：FailWake 行为不变
# ---------------------------------------------------------------------------


async def test_fail_wake_keeps_same_backoff_and_failed_state() -> None:
    store = FakeStore()
    wake, run = store.seed(attempts=1)

    state = await FailWake(store).execute(
        wake_id=wake.id, run_id=run.id, reason="CLI 退出码 3", now=NOW
    )

    assert state == RunState.FAILED.value
    assert store.runs[run.id].state == RunState.FAILED.value
    # item 215：reason 必须落进运行账，不能收了就丢（契约见 conformance 同名断言）
    assert store.runs[run.id].failure_reason == "CLI 退出码 3"
    assert store.wakes[0].status == WakeStatus.QUEUED.value
    assert store.wakes[0].run_after == NOW + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
