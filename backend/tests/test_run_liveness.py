"""run 存活判定：用 listener 心跳代替盲定时器（`docs/agent-bridge.md` §5）。

判据只有一条——「这个 run 最近有没有被 listener 报活」：

| 情况 | 心跳表现 | 结果 |
|---|---|---|
| run 真的在跑 | 心跳持续报这个 run_id | 不收，跑多久都不收 |
| listener 死了 | 心跳停了 | `last_heartbeat_at` 过期 → 90 秒后收 |
| CLI 退了但回调丢了 | 心跳在，但不报这个 run | 同样过期 → 90 秒后收 |

30 分钟定时器降级为 6 小时硬上限，只防「listener 活着但一直不报这个 run」。

不连库：`FakeStore` 复现 `bridge_channel`（取每个 agent 最新 listener 通道的能力）
+ `run_record` 的语义；另有两条 SQL 形状断言，防止有人把 where 条件删掉还全绿。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy.dialects import postgresql

from app.shared.events.application.wake import (
    RETRY_BACKOFF_SECONDS,
    ReapTimeouts,
)
from app.shared.events.domain.budget import billed
from app.shared.events.domain.liveness import (
    RUN_HARD_CAP_SECONDS,
    RUN_HEARTBEAT_GRACE_SECONDS,
    RUN_LIVENESS_CAPABILITY,
)
from app.shared.events.domain.models import (
    RunRecord,
    RunState,
    WakeItem,
    WakeStatus,
)
from app.shared.events.domain.timeouts import TimeoutPolicy
from app.shared.events.domain.usage import TokenUsage
from app.shared.events.infrastructure.heartbeat import touch_runs_stmt
from app.shared.events.infrastructure.sql_store import _reapable_runs_stmt
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 12, 6, 10, 0, 0, tzinfo=CN_TZ)
LEGACY = ("turn_stream", "blocks", "cancel", "room_chat", "attachments", "installer")
MODERN = (*LEGACY, RUN_LIVENESS_CAPABILITY)


class FakeStore:
    """`bridge_channel` + `run_record` + `wake_queue` 的内存实现。

    `channels[agent_id]` 是该 agent **最新** listener 通道的能力（LATERAL 的
    `ORDER BY id DESC LIMIT 1`）；没有条目的 agent 视为从没心跳过（老 listener）。
    """

    def __init__(self) -> None:
        self.channels: dict[int, list[str]] = {}
        self.runs: dict[int, RunRecord] = {}
        self.wakes: list[WakeItem] = []
        self.commits = 0
        self._next_run = 1
        self._next_wake = 1

    # -- 测试布置 ------------------------------------------------------

    def listen(self, agent_id: int, capabilities: tuple[str, ...] = MODERN) -> None:
        self.channels[agent_id] = list(capabilities)

    def seed(
        self,
        *,
        agent_id: int = 1,
        session_id: str | None = None,
        started_at: datetime | None = None,
        last_heartbeat_at: datetime | None = None,
        attempts: int = 1,
        state: str = RunState.RUNNING.value,
    ) -> tuple[WakeItem, RunRecord]:
        wake = WakeItem(
            id=self._next_wake,
            agent_id=agent_id,
            event_id=100 + self._next_wake,
            priority=2,
            status=WakeStatus.RUNNING.value,
            attempts=attempts,
            run_after=None,
            claimed_at=NOW - timedelta(days=1),
            created_at=NOW - timedelta(days=1),
        )
        run = RunRecord(
            id=self._next_run,
            agent_id=agent_id,
            session_id=session_id or f"wake:{wake.id}",
            state=state,
            outcome=None,
            token_used=0,
            started_at=started_at or NOW,
            ended_at=None,
            last_heartbeat_at=last_heartbeat_at,
        )
        self._next_run += 1
        self._next_wake += 1
        self.wakes.append(wake)
        self.runs[run.id] = run
        return wake, run

    # -- 端口 ----------------------------------------------------------

    async def touch_runs(
        self, *, agent_id: int, run_ids: list[int] | tuple[int, ...], now: datetime
    ) -> int:
        """与 `SqlRunHeartbeat.touch_runs` 同三个条件：agent 归属 + running + id 命中。"""
        if not run_ids:
            return 0
        touched = 0
        for run_id in run_ids:
            run = self.runs.get(run_id)
            if run is None or run.agent_id != agent_id:
                continue
            if run.state != RunState.RUNNING.value:
                continue
            self.runs[run_id] = _replace(run, last_heartbeat_at=now)
            touched += 1
        return touched

    async def list_reapable_runs(
        self,
        *,
        now: datetime,
        grace_before: datetime,
        hard_cap_before: datetime,
    ) -> list[RunRecord]:
        """与 `SqlEventStore.list_reapable_runs` 同判据：心跳过期 OR 超硬上限。

        `last_heartbeat_at` 为 NULL（认领后还没打上第一次心跳）时按 `started_at` 算，
        与 SQL 侧的 `coalesce` 对齐。
        """
        reapable = []
        for run in self.runs.values():
            if run.state != RunState.RUNNING.value:
                continue
            capabilities = self.channels.get(run.agent_id, [])
            last_seen = run.last_heartbeat_at or run.started_at
            heartbeat_stale = (
                RUN_LIVENESS_CAPABILITY in capabilities and last_seen < grace_before
            )
            over_hard_cap = run.started_at < hard_cap_before
            if heartbeat_stale or over_hard_cap:
                reapable.append(run)
        return reapable

    async def lock_wake(self, wake_id: int) -> WakeItem | None:
        return await self.get_wake(wake_id)

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        return next((w for w in self.wakes if w.id == wake_id), None)

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after: datetime | None = None,
    ) -> None:
        current = next(w for w in self.wakes if w.id == wake_id)
        self.wakes[self.wakes.index(current)] = _replace(
            current,
            status=status,
            attempts=current.attempts if attempts is None else attempts,
            run_after=current.run_after if run_after is None else run_after,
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
        # 终态守卫（与 `SqlEventStore.close_run` 的 `WHERE state='running'` 对齐）
        if self.runs[run_id].state != RunState.RUNNING.value:
            return
        self.runs[run_id] = _replace(
            self.runs[run_id],
            state=state,
            outcome=outcome,
            failure_reason=failure_reason or None,
            token_used=billed(usage, token_used=token_used, unmeasured_run_tokens=unmeasured_charge)[1],
            ended_at=ended_at or NOW,
        )

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        """与 `SqlEventStore.backfill_run_usage` 同口径（item 224）：终态 + 未计量 + 实测才补。"""
        run = self.runs[run_id]
        if not usage.measured or run.state == RunState.RUNNING.value or run.token_measured:
            return False
        self.runs[run_id] = _replace(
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

    async def commit(self) -> None:
        self.commits += 1


def _replace(record, **changes):
    """`RunRecord` / `WakeItem` 都是 frozen dataclass：改值只能重建。"""
    data = {field: getattr(record, field) for field in record.__dataclass_fields__}
    data.update(changes)
    return type(record)(**data)


# ---------------------------------------------------------------------------
# 三种情况一条判据
# ---------------------------------------------------------------------------


async def test_live_run_is_never_reaped() -> None:
    """还在跑：心跳持续报这个 run_id → 跑 2 小时也不收。"""
    store = FakeStore()
    store.listen(1, MODERN)
    _, run = store.seed(started_at=NOW - timedelta(hours=2))
    await store.touch_runs(
        agent_id=1, run_ids=[run.id], now=NOW - timedelta(seconds=30)
    )

    assert await ReapTimeouts(store).execute(now=NOW) == []
    assert store.runs[run.id].state == RunState.RUNNING.value


async def test_dead_listener_run_is_reaped() -> None:
    """listener 死了：心跳停在 91 秒前 → 收，run 记 timeout，唤醒按退避回队。"""
    store = FakeStore()
    store.listen(1, MODERN)
    wake, run = store.seed(
        started_at=NOW - timedelta(hours=2),
        last_heartbeat_at=NOW - timedelta(seconds=RUN_HEARTBEAT_GRACE_SECONDS + 1),
    )

    reaped = await ReapTimeouts(store).execute(now=NOW)

    assert [item.run.id for item in reaped] == [run.id]
    assert store.runs[run.id].state == RunState.TIMEOUT.value
    assert store.wakes[0].status == WakeStatus.QUEUED.value
    assert store.wakes[0].run_after == NOW + timedelta(seconds=RETRY_BACKOFF_SECONDS[0])
    assert wake.id


async def test_lost_callback_run_is_reaped() -> None:
    """回调丢了：心跳还在（另一个 run 被报活），但这个 run 不在 active_runs 里。"""
    store = FakeStore()
    store.listen(1, MODERN)
    _, live = store.seed(started_at=NOW - timedelta(hours=2))
    _, orphan = store.seed(
        started_at=NOW - timedelta(hours=2),
        last_heartbeat_at=NOW - timedelta(seconds=RUN_HEARTBEAT_GRACE_SECONDS + 1),
    )
    # 心跳只报活 live，orphan 的 CLI 已经退了但 wake.done 丢了
    await store.touch_runs(agent_id=1, run_ids=[live.id], now=NOW)

    reaped = await ReapTimeouts(store).execute(now=NOW)

    assert [item.run.id for item in reaped] == [orphan.id]
    assert store.runs[live.id].state == RunState.RUNNING.value


async def test_run_without_first_heartbeat_uses_started_at() -> None:
    """认领后还没打上第一次心跳就死了：按 started_at 算，不是等 6 小时硬上限。"""
    store = FakeStore()
    store.listen(1, MODERN)
    _, fresh = store.seed(started_at=NOW - timedelta(seconds=30))
    _, dead = store.seed(started_at=NOW - timedelta(hours=2))

    reaped = await ReapTimeouts(store).execute(now=NOW)

    assert [item.run.id for item in reaped] == [dead.id]
    assert store.runs[fresh.id].state == RunState.RUNNING.value
    assert store.runs[dead.id].state == RunState.TIMEOUT.value


# ---------------------------------------------------------------------------
# 兼容与保险丝
# ---------------------------------------------------------------------------


async def test_legacy_listener_only_hits_hard_cap() -> None:
    """老 listener 没有 run_liveness：30 分钟不收，6 小时才收。"""
    store = FakeStore()
    store.listen(1, LEGACY)
    _, run = store.seed(
        started_at=NOW - timedelta(seconds=RUN_HARD_CAP_SECONDS - 60),
        last_heartbeat_at=NOW - timedelta(seconds=RUN_HARD_CAP_SECONDS - 60),
    )

    # 30 分钟（改造前的阈值）时不能收：老 listener 会一直跑满会话
    assert await ReapTimeouts(store).execute(now=NOW) == []
    reaped = await ReapTimeouts(store).execute(
        now=NOW + timedelta(seconds=RUN_HARD_CAP_SECONDS + 1)
    )
    assert [item.run.id for item in reaped] == [run.id]


async def test_hard_cap_beats_live_heartbeat() -> None:
    """保险丝：listener 一直报活，但 run 跑了 6 小时 → 仍收。"""
    store = FakeStore()
    store.listen(1, MODERN)
    _, run = store.seed(
        started_at=NOW - timedelta(seconds=RUN_HARD_CAP_SECONDS + 1),
        last_heartbeat_at=NOW - timedelta(seconds=1),
    )

    reaped = await ReapTimeouts(store).execute(now=NOW)

    assert [item.run.id for item in reaped] == [run.id]
    assert store.runs[run.id].state == RunState.TIMEOUT.value


# ---------------------------------------------------------------------------
# 心跳写入的两个防御条件
# ---------------------------------------------------------------------------


async def test_touch_runs_rejects_other_agents_runs() -> None:
    """越权：agent A 的 listener 报 agent B 的 run_id → 0 行，B 的行不变。"""
    store = FakeStore()
    _, theirs = store.seed(agent_id=2, started_at=NOW - timedelta(hours=1))

    touched = await store.touch_runs(agent_id=1, run_ids=[theirs.id], now=NOW)

    assert touched == 0
    assert store.runs[theirs.id].last_heartbeat_at is None


async def test_touch_runs_skips_finished_runs() -> None:
    """已收尾的行不被打时间戳：否则它永远「新鲜」，永远不被回收。"""
    store = FakeStore()
    _, done = store.seed(state=RunState.OK.value)

    assert await store.touch_runs(agent_id=1, run_ids=[done.id], now=NOW) == 0
    assert store.runs[done.id].last_heartbeat_at is None


async def test_touch_runs_noop_on_empty() -> None:
    """没在跑任何东西也要能心跳（`--once` 自检路径默认空序列）。"""
    store = FakeStore()
    assert await store.touch_runs(agent_id=1, run_ids=[], now=NOW) == 0


# ---------------------------------------------------------------------------
# SQL 形状：三个条件 / LATERAL 不能被顺手删掉
# ---------------------------------------------------------------------------


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def test_reapable_sql_uses_lateral_and_capability_gate() -> None:
    sql = _sql(
        _reapable_runs_stmt(
            grace_before=NOW - timedelta(seconds=RUN_HEARTBEAT_GRACE_SECONDS),
            hard_cap_before=NOW - timedelta(seconds=RUN_HARD_CAP_SECONDS),
        )
    )

    # LATERAL + ORDER BY id DESC LIMIT 1：bridge_channel 无唯一约束，普通 JOIN 会出多行
    assert "LATERAL" in sql
    assert "bridge_channel.id DESC" in sql
    assert "LIMIT" in sql
    # 老 listener 靠能力标记分流到硬上限分支
    assert "run_liveness" in sql
    # 没打上第一次心跳的 run 按 started_at 算，否则要等 6 小时
    assert "coalesce(run_record.last_heartbeat_at, run_record.started_at) <" in sql
    assert "started_at <" in sql


def test_touch_runs_sql_has_three_conditions() -> None:
    sql = _sql(touch_runs_stmt(agent_id=1, run_ids=[1, 2], now=NOW))

    assert "run_record.agent_id =" in sql
    assert "run_record.state =" in sql
    assert "run_record.id IN" in sql
    assert "last_heartbeat_at=" in sql


@pytest.mark.parametrize("timeout_seconds", [None, 300])
async def test_reap_timeouts_both_modes_share_one_store_call(
    timeout_seconds: int | None,
) -> None:
    """两条分支都走 `list_reapable_runs`，没有第二套收尸逻辑。

    默认分支按任务类型分档：每个不同的上限各问一次（同一个 `grace_before`、不同的
    `hard_cap_before`）；显式覆盖分支只问一次、两个阈值收敛到同一个数。
    """
    store = FakeStore()
    store.listen(1, MODERN)
    store.seed(
        started_at=NOW - timedelta(seconds=301),
        last_heartbeat_at=NOW - timedelta(seconds=301),
    )
    calls: list[tuple[datetime, datetime]] = []
    original = store.list_reapable_runs

    async def spy(*, now, grace_before, hard_cap_before):
        calls.append((grace_before, hard_cap_before))
        return await original(
            now=now, grace_before=grace_before, hard_cap_before=hard_cap_before
        )

    store.list_reapable_runs = spy  # type: ignore[method-assign]
    policy = TimeoutPolicy()
    reaped = await ReapTimeouts(
        store, policy=policy, timeout_seconds=timeout_seconds
    ).execute(now=NOW)

    if timeout_seconds is not None:
        # 运维强制：一个阈值收所有类型
        assert len(calls) == 1
        assert calls[0] == (
            NOW - timedelta(seconds=timeout_seconds),
            NOW - timedelta(seconds=timeout_seconds),
        )
    else:
        # 分档：每个不同上限问一次，心跳宽限都一样
        caps = sorted(set(policy.cap_seconds))
        assert [hard for _, hard in calls] == [
            NOW - timedelta(seconds=cap) for cap in caps
        ]
        assert {grace for grace, _ in calls} == {
            NOW - timedelta(seconds=RUN_HEARTBEAT_GRACE_SECONDS)
        }
    assert [item.run.state for item in reaped]  # 至少被查过一次
