"""`task_run` 孤儿 running 回收：启动即收 + 阈值兜底。

事故（2026-11-23）：进程被 kill 时 `_record_end` 不执行，`kline-daily` 的行永远停在
running。原实现启动时也带着 2 小时阈值，于是「10 分钟前被 kill 的那条」在页面上
继续显示「运行中」两小时——启动那一刻根本不存在别的实例，没有任何理由等。

现在分两层：

- **启动**：`older_than=timedelta(0)`，所有 running 行当场收成 error；
- **兜底**：进程没死、任务却被静默取消时，靠周期扫描的默认阈值（2 小时）判出来。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.shared.kernel.time import CN_TZ, now_cn
from app.system.application.scheduler import DataScheduler
from app.system.infrastructure.task_run_repository import (
    ORPHAN_RUN_AFTER,
    SqlTaskRunRecorder,
)

PREFIX = "test-orphan-"


class _History:
    """记录 `abandon_running` 的入参，不连库。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.successful_calls: list[datetime] = []

    async def abandon_running(self, **kwargs: Any) -> int:
        self.calls.append(kwargs)
        return 0

    async def successful_results_since(self, *, since: datetime) -> dict[str, object]:
        self.successful_calls.append(since)
        return {}

    async def successful_result_variants(self, *, since, task_names):
        return {name: [] for name in task_names}

    async def attempt_times_since(self, *, since, task_names):
        return {name: [] for name in task_names}


async def _noop() -> None:
    return None


# ---------------------------------------------------------------------------
# 1. 启动即收：不看年龄
# ---------------------------------------------------------------------------


def test_startup_reclaims_without_age_threshold():
    history = _History()
    scheduler = DataScheduler(settings, None, history=history)  # type: ignore[arg-type]
    scheduler._loop = _noop  # type: ignore[method-assign]  # 只验启动回收，不起调度循环

    async def scenario() -> None:
        await scheduler.start()
        await scheduler.stop()

    asyncio.run(scenario())

    assert history.calls, "启动时必须回收孤儿 running"
    assert history.calls[0]["older_than"] == timedelta(0)
    assert history.successful_calls, "启动时必须从 task_run 恢复当天已跑任务"


def test_startup_skipped_when_no_history_port():
    """没接 task_run 的场景（单测/未接库）不能因为回收而炸。"""
    scheduler = DataScheduler(settings, None)  # type: ignore[arg-type]
    scheduler._loop = _noop  # type: ignore[method-assign]

    async def scenario() -> None:
        await scheduler.start()
        await scheduler.stop()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. 周期兜底：默认阈值（进程活着，任务被静默取消）
# ---------------------------------------------------------------------------


def test_periodic_sweep_uses_default_threshold():
    history = _History()
    scheduler = DataScheduler(
        settings,  # type: ignore[arg-type]
        None,
        history=history,
        orphan_sweep_seconds=0.01,
    )

    async def scenario() -> None:
        task = asyncio.create_task(scheduler._sweep_orphans())
        await asyncio.sleep(0.05)
        scheduler._stop.set()
        await task

    asyncio.run(scenario())

    assert history.calls, "周期扫描必须真的调一次回收"
    # 兜底走实现默认阈值（2 小时）：不传 older_than
    assert all(call.get("older_than") is None for call in history.calls)
    assert ORPHAN_RUN_AFTER == timedelta(hours=2)


def test_sweep_stops_on_shutdown():
    """stop() 之后周期任务必须退出，不能留一个常驻 asyncio 任务。"""
    history = _History()
    scheduler = DataScheduler(
        settings,  # type: ignore[arg-type]
        None,
        history=history,
        orphan_sweep_seconds=30.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(scheduler._sweep_orphans())
        await asyncio.sleep(0.01)
        scheduler._stop.set()
        await asyncio.wait_for(task, timeout=1.0)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. 真库：阈值语义（老的收、新的不动）
# ---------------------------------------------------------------------------

_LOOP: asyncio.AbstractEventLoop | None = None
_ENGINE: Any = None


def _loop() -> asyncio.AbstractEventLoop:
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_LOOP)
    return _LOOP


def _engine() -> Any:
    """真库用例自建 engine：全局 `get_engine()` 的池绑在别人的 loop 上，全量跑会炸。"""
    global _ENGINE
    if _ENGINE is None:
        from sqlalchemy.ext.asyncio import create_async_engine

        from app.core.config import settings

        _ENGINE = create_async_engine(str(settings.database_url))
    return _ENGINE


@asynccontextmanager
async def _db_session():
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(_engine(), expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest.fixture(scope="module", autouse=True)
def _dispose_engine():
    yield
    global _LOOP, _ENGINE
    if _LOOP is not None and _ENGINE is not None:
        _LOOP.run_until_complete(_ENGINE.dispose())
    if _LOOP is not None:
        _LOOP.close()
        asyncio.set_event_loop(None)
    _LOOP = None
    _ENGINE = None


async def _insert(name: str, *, status: str, started_at: datetime) -> None:
    from app.system.infrastructure.models import TaskRunRow

    async with _db_session() as session:
        session.add(
            TaskRunRow(task_name=name, status=status, trigger="schedule", started_at=started_at)
        )
        await session.commit()


async def _statuses() -> dict[str, str]:
    from app.system.infrastructure.models import TaskRunRow

    async with _db_session() as session:
        rows = (
            await session.execute(
                select(TaskRunRow.task_name, TaskRunRow.status).where(
                    TaskRunRow.task_name.like(f"{PREFIX}%")
                )
            )
        ).all()
    return {name: status for name, status in rows}


async def _cleanup() -> None:
    from app.system.infrastructure.models import TaskRunRow

    async with _db_session() as session:
        await session.execute(delete(TaskRunRow).where(TaskRunRow.task_name.like(f"{PREFIX}%")))
        await session.commit()


def _scenario(body) -> Any:
    async def _run() -> Any:
        try:
            return await body()
        finally:
            await _cleanup()

    try:
        return _loop().run_until_complete(_run())
    except (OSError, SQLAlchemyError) as exc:  # 无库环境（CI）跳过，不许假绿
        pytest.skip(f"真库不可用：{exc}")


def test_default_threshold_spares_fresh_running_rows():
    """默认阈值只收「老」孤儿：刚起来的 running 行可能是真在跑的任务，不能误伤。"""
    now = datetime.now(CN_TZ)
    old = f"{PREFIX}old"
    fresh = f"{PREFIX}fresh"

    async def body() -> dict[str, str]:
        await _insert(old, status="running", started_at=now - timedelta(hours=3))
        await _insert(fresh, status="running", started_at=now - timedelta(minutes=5))
        await SqlTaskRunRecorder(scope=_db_session).abandon_running(finished_at=now_cn())
        return await _statuses()

    assert _scenario(body) == {old: "error", fresh: "running"}


def test_zero_threshold_reclaims_everything():
    """启动回收（older_than=0）连 5 分钟前的孤儿也收。"""
    now = datetime.now(CN_TZ)
    old = f"{PREFIX}old2"
    fresh = f"{PREFIX}fresh2"

    async def body() -> dict[str, str]:
        await _insert(old, status="running", started_at=now - timedelta(hours=3))
        await _insert(fresh, status="running", started_at=now - timedelta(minutes=5))
        await SqlTaskRunRecorder(scope=_db_session).abandon_running(
            finished_at=now_cn(), older_than=timedelta(0)
        )
        return await _statuses()

    assert _scenario(body) == {old: "error", fresh: "error"}


def test_attempt_times_count_error_runs_but_not_running():
    """周更每日次数：`error` 要计入（重启不能绕过上限），`running` 等孤儿回收后再算。"""
    now = datetime.now(CN_TZ).replace(microsecond=0)
    name = f"{PREFIX}weekly"
    other = f"{PREFIX}other"

    async def body() -> dict[str, list[datetime]] | None:
        await _insert(name, status="ok", started_at=now - timedelta(minutes=90))
        await _insert(name, status="error", started_at=now - timedelta(minutes=60))
        await _insert(name, status="running", started_at=now - timedelta(minutes=30))
        await _insert(other, status="ok", started_at=now - timedelta(minutes=30))
        recorder = SqlTaskRunRecorder(scope=_db_session)
        return await recorder.attempt_times_since(
            since=now - timedelta(hours=2), task_names=[name]
        )

    attempts = _scenario(body)

    assert attempts is not None
    assert list(attempts) == [name]
    # 新→旧：error(60m) / ok(90m)；running 与其它任务都不算
    assert len(attempts[name]) == 2
    assert attempts[name][0] > attempts[name][1]
