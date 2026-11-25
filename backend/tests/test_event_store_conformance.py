"""事件存储一致性验收：事件日志 / 唤醒队列 / 运行账三类语义（S5）。

这份文件是**换存储/换队列时的验收标准**（`docs/plan/core-assets-plan.md` §5.1 S5）：
断言只走 `EventStorePort` 的方法，不 import `SqlEventStore` 的内部实现。第二个存储
实现只要在 `STORE_IMPLEMENTATIONS` 注册一个 harness，整组断言原样复用。

三类语义各成一个 `Test*` 类、各取一份干净命名空间，某一类红了不影响另外两类定位：

1. 事件日志：写入即持久（换 session 能读到）、可按追加序回放、同幂等键不产生重复；
2. 唤醒队列：一条唤醒只被消费一次、失败可回队重投而不是丢、重投不产生重复唤醒；
3. 运行账：开始/结束/失败状态可查、终态不会被拉回 running、失败原因保留。

语义契约正文见 `docs/architecture.md` §4.6 与 `docs/agent-wake-flow.md` §1.8。

跑法（真库不可用时整组 skip；用例自己清掉本次写入的行，不动种子数据）：

    cd backend && .venv/Scripts/python.exe -m pytest tests/test_event_store_conformance.py -q
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.shared.events.application.wake import FailWake
from app.shared.events.domain.models import NewEvent, RunRecord
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.kernel.time import CN_TZ

#: 固定「现在」，避免用例受时钟影响；事件 as_of / 唤醒 run_after 都用它推。
NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


@dataclass(frozen=True, slots=True)
class Namespace:
    """一次 conformance 运行的唯一命名空间。

    共享真库里同时跑着真实数据，所有写入都带这个 token / agent_id：
    事件按 `trace_id` 前缀可清，唤醒与运行账按 `agent_id` 可清。
    """

    token: str
    agent_id: int

    @property
    def trace_prefix(self) -> str:
        return f"conf-{self.token}"

    def key(self, name: str) -> str:
        """幂等键（事件 dedupe_key 用）。"""
        return f"conf:{self.token}:{name}"

    def trace(self, name: str) -> str:
        """链路号（一次用例内的同一条业务链）。"""
        return f"{self.trace_prefix}:{name}"

    def session_id(self, name: str) -> str:
        """运行账的会话号（唤醒用 `wake:{id}`，这里用独立前缀避免撞真数据）。"""
        return f"conf-session:{self.token}:{name}"


def _new_namespace() -> Namespace:
    token = uuid.uuid4().hex[:12]
    # 真实 agent_id 目前是几千以内；取一个远离真实区间的随机值，既不会撞种子数据，
    # 也不需要依赖 agent 表有对应的行（这三张表对 agent_id 都没有外键）。
    agent_id = 1_500_000_000 + int(uuid.uuid4().int % 400_000_000)
    return Namespace(token=token, agent_id=agent_id)


class StoreHarness(Protocol):
    """存储实现的测试适配器：换实现只需实现它，断言一行不改。"""

    namespace: Namespace

    def open(self) -> EventStorePort:
        """打开一个**独立会话**的存储实例；换实例读得到才算「持久化」。"""

    async def cleanup(self) -> None:
        """清掉本命名空间写入的全部行并释放连接。"""


class SqlStoreHarness:
    """`SqlEventStore` + 真 PostgreSQL 的 harness。"""

    def __init__(self) -> None:
        self.namespace = _new_namespace()
        self._engine = None
        self._sessions: list[AsyncSession] = []

    async def start(self) -> None:
        # NullPool：每个用例自建自释，不把连接池绑到别的测试循环上。
        self._engine = create_async_engine(settings.database_url, poolclass=NullPool)
        async with self._engine.connect() as conn:
            await conn.execute(text("select 1"))

    def open(self) -> EventStorePort:
        assert self._engine is not None, "start() 之前不能 open()"
        session = async_sessionmaker(self._engine, expire_on_commit=False)()
        self._sessions.append(session)
        return SqlEventStore(session)

    async def cleanup(self) -> None:
        for session in self._sessions:
            await session.close()
        if self._engine is None:
            return
        agent_id = self.namespace.agent_id
        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM wake_queue WHERE agent_id = :a"), {"a": agent_id}
                )
                await conn.execute(
                    text("DELETE FROM run_record WHERE agent_id = :a"), {"a": agent_id}
                )
                await conn.execute(
                    text("DELETE FROM event WHERE trace_id LIKE :p"),
                    {"p": f"{self.namespace.trace_prefix}%"},
                )
        finally:
            await self._engine.dispose()


#: 存储实现清单：第二个实现（换队列 / 换库）在这里加一项，三类断言直接复用。
STORE_IMPLEMENTATIONS: dict[str, Callable[[], StoreHarness]] = {
    "sql": SqlStoreHarness,
}


@pytest_asyncio.fixture(params=sorted(STORE_IMPLEMENTATIONS))
async def harness(request: pytest.FixtureRequest):
    impl = STORE_IMPLEMENTATIONS[request.param]()
    starter = getattr(impl, "start", None)
    if starter is not None:
        try:
            await starter()
        except Exception as exc:  # noqa: BLE001 - 环境缺失（无 PG / 密码错）= skip，不是代码 bug
            pytest.skip(f"存储实现 {request.param} 不可用，跳过 conformance：{exc}")
    try:
        yield impl
    finally:
        await impl.cleanup()


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _event(
    harness: StoreHarness,
    name: str,
    *,
    payload: dict | None = None,
    dedupe_key: str | None = None,
    trace: str | None = None,
    as_of: datetime | None = None,
) -> NewEvent:
    ns = harness.namespace
    return NewEvent(
        type="agent.note",
        subject_type="agent",
        subject_id=str(ns.agent_id),
        payload=payload or {},
        dedupe_key=dedupe_key or ns.key(name),
        origin="rule",
        trace_id=trace or ns.trace(name),
        as_of=as_of or NOW,
    )


def _failure_reason(run: RunRecord) -> str | None:
    """从运行账里取失败原因。

    契约只要求「失败原因事后可查」，不规定字段名：新实现把原因放在
    `failure_reason` / `error` / `reason` 任一属性（或在 `RunRecord` 上加等价字段）
    都算满足。当前实现三者都没有，所以这条语义是破的（见下面 xfail）。
    """
    for attr in ("failure_reason", "error", "reason"):
        value = getattr(run, attr, None)
        if value:
            return str(value)
    return None


async def _seed_wake(harness: StoreHarness) -> tuple[EventStorePort, int]:
    """落一条事件 + 对它的唤醒项，返回 (store, event_id)。"""
    ns = harness.namespace
    store = harness.open()
    event, created = await store.append(_event(harness, "seed-wake"))
    assert created is True
    assert await store.enqueue_wake(
        event_id=event.id, agent_id=ns.agent_id, priority=1
    ) is True
    await store.commit()
    return store, event.id


# ---------------------------------------------------------------------------
# 一、事件日志
# ---------------------------------------------------------------------------


class TestEventLogSemantics:
    """事件日志：写入即持久、按序回放、幂等键不产生重复。"""

    async def test_append_is_durable_across_sessions(self, harness: StoreHarness):
        ns = harness.namespace
        event = _event(harness, "durable", payload={"v": 1})
        store = harness.open()
        record, created = await store.append(event)
        assert created is True
        await store.commit()

        # 换一个全新会话读：能读到才叫「写入即持久」，进程内缓存不算。
        loaded = await harness.open().get_event(record.id)
        assert loaded is not None
        assert loaded.id == record.id
        assert loaded.type == event.type
        assert loaded.subject_type == "agent"
        assert loaded.subject_id == str(ns.agent_id)
        assert loaded.payload == {"v": 1}
        assert loaded.dedupe_key == event.dedupe_key
        assert loaded.as_of == NOW

    async def test_replay_preserves_append_order(self, harness: StoreHarness):
        ns = harness.namespace
        trace = ns.trace("replay")
        store = harness.open()
        appended: list[int] = []
        for seq in range(3):
            # as_of 故意乱序：回放顺序必须由追加顺序（id）决定，不能靠 as_of 猜。
            record, created = await store.append(
                _event(
                    harness,
                    f"replay-{seq}",
                    payload={"seq": seq},
                    trace=trace,
                    as_of=NOW + timedelta(seconds=(2, 0, 1)[seq]),
                )
            )
            assert created is True
            appended.append(record.id)
        await store.commit()

        replayed = await harness.open().list_events_by_trace(trace)
        assert [item.id for item in replayed] == appended
        assert [item.payload["seq"] for item in replayed] == [0, 1, 2]

    async def test_same_dedupe_key_returns_existing_event(self, harness: StoreHarness):
        ns = harness.namespace
        key = ns.key("dedupe")
        store = harness.open()
        first, first_created = await store.append(
            _event(harness, "dedupe-a", dedupe_key=key, payload={"v": 1})
        )
        second, second_created = await store.append(
            _event(harness, "dedupe-b", dedupe_key=key, payload={"v": 2})
        )
        assert first_created is True
        assert second_created is False, "同幂等键的第二次追加必须命中已有事件"
        assert second.id == first.id
        await store.commit()

        reader = harness.open()
        total, rows = await reader.find_events(dedupe_key=key)
        assert total == 1, "同样的输入不能产生重复事件"
        assert [item.id for item in rows] == [first.id]
        # 幂等命中是「返回首条」，不是「用后到的载荷覆盖」。
        assert rows[0].payload == {"v": 1}


# ---------------------------------------------------------------------------
# 二、唤醒队列
# ---------------------------------------------------------------------------


class TestWakeQueueSemantics:
    """唤醒队列：只消费一次、失败可重投、重投不重复。"""

    async def test_enqueue_is_idempotent_per_event_and_agent(self, harness: StoreHarness):
        ns = harness.namespace
        store = harness.open()
        event, created = await store.append(_event(harness, "enqueue"))
        assert created is True
        first = await store.enqueue_wake(event_id=event.id, agent_id=ns.agent_id, priority=1)
        second = await store.enqueue_wake(event_id=event.id, agent_id=ns.agent_id, priority=1)
        assert first is True
        assert second is False, "同一事件对同一 agent 只能入队一次"
        await store.commit()

        rows = await harness.open().list_wakes_for_event(event.id)
        assert len([item for item in rows if item.agent_id == ns.agent_id]) == 1

    async def test_a_wake_is_consumed_at_most_once(self, harness: StoreHarness):
        ns = harness.namespace
        store, event_id = await _seed_wake(harness)

        claimed = await store.claim_wakes(limit=10, now=NOW, agent_id=ns.agent_id)
        mine = [item for item in claimed if item.agent_id == ns.agent_id]
        assert len(mine) == 1
        assert mine[0].event_id == event_id
        assert mine[0].status == "claimed"
        assert mine[0].attempts == 1
        await store.commit()

        again = await harness.open().claim_wakes(limit=10, now=NOW, agent_id=ns.agent_id)
        assert [item for item in again if item.agent_id == ns.agent_id] == [], (
            "已认领的唤醒不能被第二个消费者再领一次"
        )

    async def test_failed_wake_is_requeued_not_lost(self, harness: StoreHarness):
        ns = harness.namespace
        store, event_id = await _seed_wake(harness)
        claimed = await store.claim_wakes(limit=10, now=NOW, agent_id=ns.agent_id)
        wake = next(item for item in claimed if item.agent_id == ns.agent_id)
        await store.commit()

        # 消费失败：回队并给出已到期的重投时间（生产里由 FailWake 的退避算出来）。
        await store.update_wake(
            wake.id, status="queued", run_after=NOW - timedelta(seconds=1)
        )
        await store.commit()

        retried = await harness.open().claim_wakes(limit=10, now=NOW, agent_id=ns.agent_id)
        mine = [item for item in retried if item.agent_id == ns.agent_id]
        assert [item.id for item in mine] == [wake.id], "失败必须重投同一条唤醒，不能丢"
        assert mine[0].attempts == wake.attempts + 1, "重投次数要累计，供死信判定用"

        rows = await harness.open().list_wakes_for_event(event_id)
        assert len([item for item in rows if item.agent_id == ns.agent_id]) == 1, (
            "重投不能复制出一条新的唤醒"
        )


# ---------------------------------------------------------------------------
# 三、运行账
# ---------------------------------------------------------------------------


class TestRunHistorySemantics:
    """运行账：开始/结束/失败可查、终态不回 running、失败原因保留。"""

    async def test_run_lifecycle_is_queryable(self, harness: StoreHarness):
        ns = harness.namespace
        session_id = ns.session_id("lifecycle")
        store = harness.open()
        run = await store.open_run(
            agent_id=ns.agent_id, session_id=session_id, origin="scheduler", access="held"
        )
        assert run.state == "running"
        assert run.ended_at is None
        await store.commit()

        running = await harness.open().list_runs(ns.agent_id)
        assert [item.id for item in running] == [run.id]
        assert running[0].state == "running"

        closer = harness.open()
        await closer.close_run(run.id, state="ok", outcome="acted", ended_at=NOW)
        await closer.commit()

        closed = await harness.open().get_run_by_session(session_id)
        assert closed is not None
        assert closed.id == run.id
        assert closed.state == "ok"
        assert closed.outcome == "acted"
        assert closed.ended_at == NOW

    async def test_failed_run_state_is_queryable(self, harness: StoreHarness):
        ns = harness.namespace
        session_id = ns.session_id("failed")
        store = harness.open()
        run = await store.open_run(agent_id=ns.agent_id, session_id=session_id)
        await store.commit()
        await store.close_run(run.id, state="failed", outcome=None, ended_at=NOW)
        await store.commit()

        failed = await harness.open().get_run_by_session(session_id)
        assert failed is not None
        assert failed.state == "failed"
        assert failed.outcome is None
        assert failed.ended_at == NOW, "失败的运行账也要有结束时间，才能算耗时"

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "SqlEventStore.close_run 无条件覆盖 state：已 ok 的 run 再被 close_run(state='running') "
            "会拉回 running 并重置 ended_at。终态应不可回退（迟到/重复的失败回调不能改写已完成的账）。"
        ),
    )
    async def test_terminal_run_cannot_return_to_running(self, harness: StoreHarness):
        ns = harness.namespace
        session_id = ns.session_id("terminal")
        store = harness.open()
        run = await store.open_run(agent_id=ns.agent_id, session_id=session_id)
        await store.commit()
        await store.close_run(run.id, state="ok", outcome="acted", ended_at=NOW)
        await store.commit()

        try:
            # 实现可以选择「忽略」或「抛领域异常拒绝」这次非法迁移，两种都算守住契约。
            await store.close_run(
                run.id, state="running", ended_at=NOW + timedelta(seconds=30)
            )
            await store.commit()
        except Exception:  # noqa: BLE001, S110 - 拒绝非法迁移是本契约允许的一种实现
            pass

        reloaded = (await harness.open().list_runs(ns.agent_id))[0]
        assert reloaded.state == "ok", "已结束的 run 不能被改回 running"
        assert reloaded.ended_at == NOW, "终态时间不能被后到的回调重置"

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "FailWake.execute(reason=...) 收了 reason 却没用：run_record 没有 reason/error 列，"
            "wake_queue 也没有，失败原因直接丢失。契约要求失败原因事后可查。"
        ),
    )
    async def test_failure_reason_is_retained(self, harness: StoreHarness):
        ns = harness.namespace
        reason = "CLI 退出码 3：上游 429"
        store = harness.open()
        event, created = await store.append(_event(harness, "failure"))
        assert created is True
        assert await store.enqueue_wake(
            event_id=event.id, agent_id=ns.agent_id, priority=0
        ) is True
        await store.commit()

        claimed = await store.claim_wakes(limit=10, now=NOW, agent_id=ns.agent_id)
        wake = next(item for item in claimed if item.agent_id == ns.agent_id)
        run = await store.open_run(
            agent_id=ns.agent_id, session_id=f"conf-session:{ns.token}:wake:{wake.id}"
        )
        await store.commit()

        await FailWake(store).execute(
            wake_id=wake.id, run_id=run.id, reason=reason, now=NOW
        )

        failed = next(
            item
            for item in await harness.open().list_runs(ns.agent_id)
            if item.id == run.id
        )
        assert failed.state == "failed"
        assert _failure_reason(failed) == reason, (
            "失败原因必须落进运行账，事后再查得到（新实现在 RunRecord 上暴露 "
            "failure_reason / error / reason 之一即可）"
        )
