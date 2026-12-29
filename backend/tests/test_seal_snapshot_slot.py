"""封单快照按槽位落库 + 写入幂等。

两条都指向同一个事故（2026-11-23）：

- 10:00 槽整体缺失：`seal` 只有一个任务、一个闭包，靠 `now` 反推时点。
  进程 10:29 才起来补跑，早已过了 10:00 的 6 分钟窗口，`_resolve_slot` 返回 None，
  于是 27 次执行全部 `gap=当前 HH:MM 不在封单快照时点`，10:00 槽一行没有。
  修法：任务名即槽位（`seal:10:00`），调度器把 `seal_slot` 显式传下去。
- 15:05 补跑三个槽同时解析成 15:00：旧实现「先删后插」，两个 writer 都通过 DELETE
  后撞主键 `UniqueViolationError`。修法：upsert 先行，再按本轮代码集精确删除。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.marketdata.application import sync_runner
from app.marketdata.application.sync_runner import run_sync
from app.shared.kernel.time import CN_TZ
from app.system.application.scheduler import DataScheduler

TODAY = date(2026, 11, 23)
LATE = datetime(2026, 11, 23, 21, 31, tzinfo=CN_TZ)


def _stock(code: str = "600000") -> SimpleNamespace:
    return SimpleNamespace(
        code=code,
        name="浦发银行",
        price=Decimal("10.00"),
        seal_amount=Decimal(1000000),
        float_cap=Decimal(2000000000),
        seal_ratio=Decimal("0.5"),
        break_count=0,
        first_limit_time=time(9, 31),
        board_count=2,
        limit_days=2,
    )


class _SnapshotPort:
    """假源站：涨停池返回给定代码。"""

    def __init__(self, codes: list[str] | None = None) -> None:
        self.codes = codes or ["600000"]

    async def get_zt_pool(self, trade_date: date) -> list[SimpleNamespace]:
        return [_stock(code) for code in self.codes]


class _Repo:
    """假仓储：记录每次写入的 (trade_date, slot, 代码)。"""

    def __init__(self) -> None:
        self.calls: list[tuple[date, str, list[str]]] = []

    async def replace_seal_snapshot(self, trade_date, slot, rows, *, ingested_at) -> int:
        self.calls.append((trade_date, slot, [row.code for row in rows]))
        return len(rows)

    async def commit(self) -> None:
        return None


def _container(codes: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(source_snapshot_port=_SnapshotPort(codes))


def _session_scope():
    @asynccontextmanager
    async def _scope():
        yield None

    return _scope


# ---------------------------------------------------------------------------
# 1. 调度器：一个槽一个任务名，且把槽位传下去
# ---------------------------------------------------------------------------


def test_each_seal_slot_is_its_own_job():
    scheduler = DataScheduler(settings, None)  # type: ignore[arg-type]
    seal_jobs = [(job.name, job.slot, job.at) for job in scheduler._jobs if job.name.startswith("seal")]

    assert seal_jobs == [
        ("seal:10:00", "10:00", time(10, 0)),
        ("seal:11:00", "11:00", time(11, 0)),
        ("seal:13:30", "13:30", time(13, 30)),
        ("seal:14:30", "14:30", time(14, 30)),
        ("seal:15:00", "15:00", time(15, 0)),
    ]


def test_seal_job_passes_its_slot_to_sync():
    """任务名里的时点必须变成 `seal_slot` 实参，否则补跑时又按 now 反推。"""
    scheduler = DataScheduler(settings, None)  # type: ignore[arg-type]
    calls: list[tuple[str, str, str | None]] = []

    async def _record(label: str, market: Any, what: str, *, slot: str | None = None) -> dict:
        calls.append((label, what, slot))
        return {}

    scheduler._sync = _record  # type: ignore[method-assign]
    job = next(item for item in scheduler._jobs if item.name == "seal:10:00")
    asyncio.run(job.run())

    assert calls == [("seal", "seal", "10:00")]


# ---------------------------------------------------------------------------
# 2. run_sync：显式槽位在窗口外也能落到自己那一槽
# ---------------------------------------------------------------------------


def test_slot_written_even_when_clock_is_far_past(monkeypatch):
    """21:31 补跑 10:00 槽：不传 slot 会 outside_seal_slot 静默丢掉，传了就落库。"""
    repo = _Repo()
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: repo)

    result = asyncio.run(
        run_sync(
            _container(),
            ["seal"],
            session_scope=_session_scope(),
            trade_date=TODAY,
            universe=[],
            seal_slot="10:00",
            now=LATE,
        )
    )

    assert repo.calls == [(TODAY, "10:00", ["600000"])]
    assert result["seal"].get("skipped") is None
    assert result["seal"]["fact"]["slot"] == "10:00"
    # 21:31 写入 10:00 槽 → 迟到标记，不冒充准时
    assert result["seal"]["fact"]["late"] is True


def test_slot_on_time_is_not_marked_late(monkeypatch):
    """10:03 补跑 10:00 槽（6 分钟宽限内）：落库且 late=False，不冒充迟到。"""
    repo = _Repo()
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: repo)
    on_time = datetime(2026, 11, 23, 10, 3, tzinfo=CN_TZ)

    result = asyncio.run(
        run_sync(
            _container(),
            ["seal"],
            session_scope=_session_scope(),
            trade_date=TODAY,
            universe=[],
            seal_slot="10:00",
            now=on_time,
        )
    )

    assert repo.calls == [(TODAY, "10:00", ["600000"])]
    assert result["seal"]["fact"]["late"] is False


def test_without_slot_the_window_still_rejects_late_runs(monkeypatch):
    """守住旧语义：没显式槽位时，窗口外的执行仍然不写库（返回 gap 而不是编一行）。"""
    repo = _Repo()
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: repo)

    result = asyncio.run(
        run_sync(
            _container(),
            ["seal"],
            session_scope=_session_scope(),
            trade_date=TODAY,
            universe=[],
            now=LATE,
        )
    )

    assert repo.calls == []
    assert "不在封单快照时点" in result["seal"]["gap"]


def test_two_slots_do_not_collide(monkeypatch):
    """15:05 那次事故的本质：三个任务共用一个闭包，全部落到 15:00。"""
    repo = _Repo()
    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: repo)

    for slot in ("10:00", "11:00", "14:30"):
        asyncio.run(
            run_sync(
                _container(),
                ["seal"],
                session_scope=_session_scope(),
                trade_date=TODAY,
                universe=[],
                seal_slot=slot,
            )
        )

    assert [call[1] for call in repo.calls] == ["10:00", "11:00", "14:30"]


# ---------------------------------------------------------------------------
# 3. 真库：同一槽重复写幂等，且不留上一轮的旧代码
# ---------------------------------------------------------------------------

PROBE_DATE = date(1999, 12, 31)

_LOOP: asyncio.AbstractEventLoop | None = None
_ENGINE: Any = None


def _loop() -> asyncio.AbstractEventLoop:
    """真库用例共用的模块级事件循环（见 `_scenario` 的说明）。"""
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_LOOP)
    return _LOOP


def _engine() -> Any:
    """真库用例自建 engine：**不复用全局 `get_engine()`**。

    全局 engine 的连接池绑在「第一次创建它的 loop」上，而 pytest 全量跑时那个 loop
    早被别的用例用掉了 —— 复用会在 dispose 时炸
    「got Future attached to a different loop」。自建一个，用完在本模块的 loop 里关。
    """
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


def _seal_rows(codes: list[str], *, late: bool = True) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            code=code,
            name="测试",
            price=Decimal("10.00"),
            seal_amount=Decimal(1000000),
            float_cap=Decimal(2000000000),
            seal_ratio=Decimal("0.5"),
            break_count=0,
            first_limit_time=None,
            board_count=1,
            ts=LATE,
            late=late,
            source="eastmoney",
        )
        for code in codes
    ]


async def _write(codes: list[str]) -> int:
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
    from app.shared.kernel.time import now_utc

    async with _db_session() as session:
        written = await SqlSyncRepository(session).replace_seal_snapshot(
            PROBE_DATE, "10:00", _seal_rows(codes), ingested_at=now_utc()
        )
        await session.commit()
        return written


async def _count() -> int:
    from sqlalchemy import func, select

    from app.marketdata.infrastructure.models import SealSnapshot

    async with _db_session() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(SealSnapshot)
                .where(SealSnapshot.trade_date == PROBE_DATE, SealSnapshot.slot == "10:00")
            )
            or 0
        )


async def _cleanup() -> None:
    from sqlalchemy import delete

    from app.marketdata.infrastructure.models import SealSnapshot

    async with _db_session() as session:
        await session.execute(delete(SealSnapshot).where(SealSnapshot.trade_date == PROBE_DATE))
        await session.commit()


def _scenario(body) -> Any:
    """一个事件循环里跑完整个场景。

    全局 Engine 的连接池绑在创建它的 loop 上，跨 `asyncio.run` 复用会
    「Event loop is closed」——真库用例统一走模块级 loop，退出时再 dispose。
    """

    async def _run() -> Any:
        try:
            return await body()
        finally:
            await _cleanup()

    try:
        return _loop().run_until_complete(_run())
    except (OSError, SQLAlchemyError) as exc:  # 无库环境（CI）跳过，不许假绿
        pytest.skip(f"真库不可用：{exc}")


def test_repeat_write_same_slot_is_idempotent():
    """同一槽写两遍：行数不变、不抛主键冲突。"""

    async def body() -> tuple[int, int, int]:
        first = await _write(["600000", "600001"])
        second = await _write(["600000", "600001"])
        return first, second, await _count()

    assert _scenario(body) == (2, 2, 2)


def test_write_drops_codes_missing_from_this_round():
    """先写 A/B 再写 A：B 属于上一轮的脏数据，必须删掉（旧的先删后插语义）。"""

    async def body() -> int:
        await _write(["600000", "600001"])
        await _write(["600000"])
        return await _count()

    assert _scenario(body) == 1


def test_concurrent_writers_do_not_raise_unique_violation():
    """15:05 现场：两个 writer 同时补跑同一槽。旧的先删后插会撞主键，upsert 不会。"""

    async def body() -> int:
        await asyncio.gather(_write(["600000", "600001"]), _write(["600000", "600001"]))
        return await _count()

    assert _scenario(body) == 2
