"""长任务超时按任务类型分档（item 114，owner 2026-11-23）。

覆盖三件事：
- 每一类任务拿到自己那一档上限，认不出类型的落默认档；
- 配置是唯一来源（`core/config.py` → `TimeoutPolicy`），坏配置只回退不炸；
- 超时回收记录里能看出「哪种任务、实际跑了多久、按哪一档收的」。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from app.core.config import settings
from app.shared.events.application.wake import ReapTimeouts
from app.shared.events.domain.models import RunRecord, WakeItem
from app.shared.events.domain.timeouts import (
    DEFAULT_FALLBACK_SECONDS,
    DEFAULT_TIER_SECONDS,
    StaleRun,
    TaskKind,
    TimeoutPolicy,
    describe_stale,
    find_stale_runs,
    parse_tiers,
    task_kind_of,
)
from app.shared.events.domain.usage import TokenUsage
from app.shared.kernel.time import CN_TZ
from app.system.infrastructure.task_run_repository import (
    SqlTaskRunRecorder,
    orphan_run_after_for,
)

NOW = datetime(2026, 11, 23, 15, 5, tzinfo=CN_TZ)


def _run(
    run_id: int,
    session_id: str,
    *,
    started_ago: timedelta,
    heartbeat_ago: timedelta | None = None,
    agent_id: int = 1,
) -> RunRecord:
    return RunRecord(
        id=run_id,
        agent_id=agent_id,
        session_id=session_id,
        state="running",
        outcome=None,
        token_used=0,
        started_at=NOW - started_ago,
        ended_at=None,
        origin="event",
        last_heartbeat_at=None if heartbeat_ago is None else NOW - heartbeat_ago,
    )


class FakeRunStore:
    """只实现收尸链路用到的方法。

    `list_reapable_runs` 的判据照抄 `sql_store._reapable_runs_stmt`：心跳过期（且该
    agent 的 listener 报过 `run_liveness` 能力）或出生早于 `hard_cap_before`，两条任一命中。
    `liveness=False` 模拟老 listener：只有分档上限那条分支生效。
    """

    def __init__(
        self,
        runs: list[RunRecord],
        wakes: dict[int, WakeItem] | None = None,
        *,
        liveness: bool = True,
    ) -> None:
        self.runs = {run.id: run for run in runs}
        self.wakes = wakes or {}
        self.liveness = liveness
        self.closed: list[tuple[int, str]] = []
        # 收尾时落下的失败原因（item 215：timeout 也要能事后说清为什么被收）
        self.failure_reasons: list[str | None] = []
        self.wake_updates: list[tuple[int, str, dict]] = []
        self.commits = 0

    async def list_reapable_runs(
        self, *, now: datetime, grace_before: datetime, hard_cap_before: datetime
    ) -> list[RunRecord]:
        result = []
        for run in self.runs.values():
            if run.state != "running":
                continue
            alive_since = run.last_heartbeat_at or run.started_at
            heartbeat_expired = self.liveness and alive_since < grace_before
            if heartbeat_expired or run.started_at < hard_cap_before:
                result.append(run)
        return result

    async def lock_wake(self, wake_id: int) -> WakeItem | None:
        return await self.get_wake(wake_id)

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        return self.wakes.get(wake_id)

    async def close_run(
        self,
        run_id: int,
        *,
        state: str,
        outcome: str | None,
        ended_at: datetime,
        failure_reason: str | None = None,
        usage: TokenUsage | None = None,
        unmeasured_charge: int | None = None,
    ) -> None:
        self.closed.append((run_id, state))
        self.failure_reasons.append(failure_reason)

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        """本 fake 只关心「谁被代关」，不建账；补写口径见 `SqlEventStore.backfill_run_usage`。"""
        return False

    async def update_wake(self, wake_id: int, **changes: object) -> None:
        self.wake_updates.append((wake_id, str(changes.get("status")), dict(changes)))

    async def commit(self) -> None:
        self.commits += 1


def test_each_task_kind_has_its_own_cap() -> None:
    policy = TimeoutPolicy()
    assert policy.cap_for(TaskKind.AGENT_WAKE) == 6 * 3600  # 长任务：6 小时
    assert policy.cap_for(TaskKind.MODEL_CALL) == 3600  # 单次模型调用：1 小时
    assert policy.cap_for(TaskKind.TASK_RUN) == 1800  # 采集/定时：30 分钟
    assert policy.fallback_seconds == DEFAULT_FALLBACK_SECONDS
    assert DEFAULT_FALLBACK_SECONDS == DEFAULT_TIER_SECONDS[TaskKind.AGENT_WAKE]


def test_session_prefix_maps_to_task_kind() -> None:
    assert task_kind_of("wake:12") is TaskKind.AGENT_WAKE
    assert task_kind_of("chat:abc") is TaskKind.MODEL_CALL
    assert task_kind_of("task_run:42") is TaskKind.TASK_RUN
    assert task_kind_of("") is TaskKind.UNKNOWN
    assert task_kind_of("manual:7") is TaskKind.UNKNOWN


def test_unknown_kind_falls_to_default_tier_and_says_so() -> None:
    policy = TimeoutPolicy.from_config("task_run=900", 7200)
    assert policy.resolve(TaskKind.UNKNOWN) == (7200, "default")
    assert policy.resolve(TaskKind.TASK_RUN) == (900, "tier")
    # 默认档没变时来源仍是 default，日志据此能看出「这条是按兜底档收的」
    assert TimeoutPolicy().resolve(TaskKind.UNKNOWN) == (DEFAULT_FALLBACK_SECONDS, "default")


def test_bad_config_falls_back_instead_of_crashing(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        tiers = parse_tiers("agent_wake=7200,task_run=abc,model_call=-5,unknown=9,garbage")
    assert tiers == {TaskKind.AGENT_WAKE: 7200}
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "model_call" in messages and "unknown" in messages and "garbage" not in messages


def test_settings_are_the_single_source_of_tiers() -> None:
    """配置只有一处来源：`Settings.task_timeout_tiers` / `task_timeout_default_seconds`。"""
    policy = TimeoutPolicy.from_config(
        settings.task_timeout_tiers, settings.task_timeout_default_seconds
    )
    assert set(parse_tiers(settings.task_timeout_tiers)) == {
        TaskKind.AGENT_WAKE,
        TaskKind.MODEL_CALL,
        TaskKind.TASK_RUN,
    }
    assert policy.fallback_seconds == settings.task_timeout_default_seconds == 6 * 3600


async def test_find_stale_runs_uses_each_kind_own_cap() -> None:
    store = FakeRunStore(
        [
            # 2 小时：对采集档/模型档算超时，对 agent 会话档（6 小时）不算
            _run(1, "wake:1", started_ago=timedelta(hours=2)),
            # 7 小时：超过 agent 会话档
            _run(2, "wake:2", started_ago=timedelta(hours=7)),
            # 2 小时：超过单次模型调用档（1 小时）
            _run(3, "chat:abc", started_ago=timedelta(hours=2)),
            # 1 小时：超过采集档（30 分钟）
            _run(4, "task_run:42", started_ago=timedelta(hours=1)),
            # 认不出类型：落默认档（6 小时），2 小时不收
            _run(5, "manual:7", started_ago=timedelta(hours=2)),
        ],
        liveness=False,
    )
    stale = await find_stale_runs(store, TimeoutPolicy(), now=NOW)
    by_id = {item.run.id: item for item in stale}
    assert set(by_id) == {2, 3, 4}
    assert by_id[2].kind is TaskKind.AGENT_WAKE and by_id[2].limit_seconds == 6 * 3600
    assert by_id[3].kind is TaskKind.MODEL_CALL and by_id[3].limit_seconds == 3600
    assert by_id[4].kind is TaskKind.TASK_RUN and by_id[4].limit_seconds == 1800
    assert by_id[2].limit_source == by_id[4].limit_source == "tier"
    assert by_id[4].elapsed_seconds == 3600.0


async def test_heartbeat_dead_run_is_reaped_at_its_own_cap() -> None:
    """跑着但心跳停了（listener 死了）：不管它离自己的 6 小时上限还远，90 秒后照收。"""
    store = FakeRunStore(
        [_run(1, "wake:1", started_ago=timedelta(minutes=10), heartbeat_ago=timedelta(minutes=5))]
    )
    stale = await find_stale_runs(store, TimeoutPolicy(), now=NOW)
    assert [item.run.id for item in stale] == [1]
    assert stale[0].kind is TaskKind.AGENT_WAKE
    assert stale[0].limit_seconds == 6 * 3600
    assert stale[0].limit_source == "tier"


async def test_reap_records_kind_elapsed_and_limit(caplog) -> None:
    wake = WakeItem(
        id=5,
        agent_id=1,
        event_id=9,
        priority=1,
        status="claimed",
        attempts=1,
        run_after=None,
        claimed_at=NOW,
        created_at=NOW,
    )
    store = FakeRunStore([_run(1, "wake:5", started_ago=timedelta(hours=7))], {5: wake})
    with caplog.at_level(logging.WARNING):
        reaped = await ReapTimeouts(store, policy=TimeoutPolicy()).execute(now=NOW)

    assert len(reaped) == 1
    record = reaped[0]
    assert record.kind is TaskKind.AGENT_WAKE
    assert record.limit_seconds == 6 * 3600
    assert record.limit_source == "tier"
    assert record.elapsed_seconds == 7 * 3600
    assert store.closed == [(1, "timeout")]
    assert store.failure_reasons == [
        "run=1 session=wake:5 agent=1 kind=agent_wake 实际=25200s 上限=21600s 来源=tier"
    ], "超时收尾要把判据落成失败原因，事后不用翻日志"
    # 超时仍走重试收尾（可恢复故障不直接进死信）
    assert store.wake_updates[0][1] == "queued"
    line = caplog.records[-1].getMessage()
    assert "kind=agent_wake" in line and "上限=21600s" in line and "来源=tier" in line


async def test_override_threshold_still_available_for_ops() -> None:
    store = FakeRunStore(
        [
            _run(1, "wake:1", started_ago=timedelta(seconds=400)),
            _run(2, "wake:2", started_ago=timedelta(seconds=100)),
        ],
        liveness=False,
    )
    reaped = await ReapTimeouts(
        store, policy=TimeoutPolicy(), timeout_seconds=300
    ).execute(now=NOW)
    assert [item.run.id for item in reaped] == [1]
    assert reaped[0].limit_seconds == 300
    assert reaped[0].limit_source == "override"


def test_orphan_task_run_threshold_comes_from_task_run_tier() -> None:
    """采集任务孤儿回收的 2 小时不再写死：跟着 `task_run` 档走。"""
    policy = TimeoutPolicy.from_config("task_run=600", 6 * 3600)
    assert orphan_run_after_for(policy) == timedelta(seconds=600)
    recorder = SqlTaskRunRecorder(orphan_run_after=orphan_run_after_for(policy))
    assert recorder.orphan_run_after == timedelta(seconds=600)


def test_describe_stale_is_one_greppable_line() -> None:
    record = _run(3, "chat:abc", started_ago=timedelta(hours=2))
    line = describe_stale(
        StaleRun(
            run=record,
            kind=TaskKind.MODEL_CALL,
            limit_seconds=3600,
            limit_source="tier",
            elapsed_seconds=7200.0,
        )
    )
    assert "kind=model_call" in line
    assert "实际=7200s" in line and "上限=3600s" in line and "来源=tier" in line
