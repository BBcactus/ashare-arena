"""两张新表的保留期清理真库契约（数据一致性 P2-4）。

- `event_delivery`：只删终态（acked / consumed / skipped / 重试耗尽的 failed）且
  `updated_at < cutoff` 的行；在途与可重试行保留；保留天数可配；分批提交。
- `sector_member_snapshot(_batch)`：按 `snapshot_date` 整批删（明细 + batch 元数据），
  边界日保留；保留天数可配；每批一个日期、单独提交。

为什么真库：终态谓词（含 `next_attempt_at IS NULL`）、时间比较、FK 级联（明细→batch）
都是 SQL 语义，假仓储证明不了。清理只造探针日期/探针 consumer_id，断言按探针
行 + 全局前后差双重核对，不依赖库里其它测试残留。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.marketdata.application.purge_sector_member_snapshots import (
    PurgeSectorMemberSnapshots,
)
from app.marketdata.infrastructure.models import (
    SectorMemberSnapshot,
    SectorMemberSnapshotBatch,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.events.application.purge_event_deliveries import PurgeEventDeliveries
from app.shared.events.infrastructure.models import Event, EventDelivery
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

#: 事件侧固定的「现在」：离真实测试数据（2026-12）足够远，别的用例的行走不进
#: 这个 cutoff，`deleted` 数字才可断言。
EVENT_NOW = datetime(2026, 1, 10, 4, 14, tzinfo=UTC)
#: 板块快照侧固定的「今天」（自然日回推）。
SNAPSHOT_TODAY = date(2026, 12, 16)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def require_db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库就整组 skip（同其它真库用例）
        pytest.skip(f"保留期清理真库用例需要 DATABASE_URL：{exc}")
    yield


async def _cleanup_events(keys: list[str]) -> None:
    if not keys:
        return
    async with session_scope() as session:
        await session.execute(
            text("delete from event where dedupe_key = any(:keys)"), {"keys": keys}
        )


async def _seed_deliveries(
    specs: list[tuple[str, str, datetime, datetime | None]],
) -> tuple[str, str]:
    """造 1 条事件 + 若干投递行；specs = (status, updated_at, next_attempt_at)。"""
    tag = uuid.uuid4().hex[:10]
    dedupe_key = f"retention-probe-{tag}"
    consumer_id = f"probe-{tag}"
    async with session_scope() as session:
        event = Event(
            type="system.probe",
            severity=2,
            subject_type="system",
            subject_id=consumer_id,
            payload={},
            dedupe_key=dedupe_key,
            origin="scheduler",
            trace_id=f"trace-{tag}",
            as_of=EVENT_NOW,
        )
        session.add(event)
        await session.flush()
        now_rows = []
        for status, updated_at, next_attempt_at in specs:
            now_rows.append(
                EventDelivery(
                    event_id=event.id,
                    consumer_kind="webhook",
                    consumer_id=f"{consumer_id}-{len(now_rows)}",
                    mode="targeted",
                    status=status,
                    payload={},
                    attempts=0,
                    max_attempts=5,
                    next_attempt_at=next_attempt_at,
                    delivered_at=updated_at,
                    created_at=updated_at,
                    updated_at=updated_at,
                )
            )
        session.add_all(now_rows)
    return dedupe_key, consumer_id


async def _probe_statuses(consumer_prefix: str) -> dict[int, str]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select id, status, consumer_id from event_delivery "
                    "where consumer_id like :prefix order by consumer_id"
                ),
                {"prefix": f"{consumer_prefix}-%"},
            )
        ).all()
    return {i: f"{status}:{consumer_id}" for i, status, consumer_id in rows}


async def _run_event_purge(
    *, now: datetime, retention_days: int, batch_size: int = 1000
) -> dict:
    async with session_scope() as session:
        result = await PurgeEventDeliveries(
            SqlEventStore(session),
            retention_days=retention_days,
            batch_size=batch_size,
        ).execute(now=now)
    return result.fact


async def test_event_delivery_purges_only_expired_terminal_rows(require_db: None) -> None:
    cutoff = EVENT_NOW - timedelta(days=30)
    old = cutoff - timedelta(days=1)
    keys: list[str] = []
    specs = [
        ("acked", old, None),
        ("acked", cutoff, None),  # 边界：不删
        ("acked", cutoff + timedelta(minutes=1), None),  # 未超期：不删
        ("skipped", old, None),
        ("consumed", old, None),
        ("failed", old, None),  # 重试耗尽：删
        ("failed", old, old + timedelta(hours=1)),  # 可重试：不删
        ("delivered", old, None),  # 在途：不删
        ("claimed", old, None),  # 在途：不删
    ]
    dedupe_key, consumer_id = await _seed_deliveries(specs)
    keys.append(dedupe_key)
    try:
        async with session_scope() as session:
            before_global = int(
                (
                    await session.execute(
                        text(
                            "select count(*) from event_delivery "
                            "where updated_at < :cutoff and ("
                            " status in ('acked','consumed','skipped')"
                            " or (status = 'failed' and next_attempt_at is null))"
                        ),
                        {"cutoff": cutoff},
                    )
                ).scalar_one()
            )

        fact = await _run_event_purge(now=EVENT_NOW, retention_days=30)

        assert fact["deleted"] == before_global
        assert fact["cutoff"] == cutoff.isoformat()
        remaining = await _probe_statuses(consumer_id)
        labels = sorted(remaining.values())
        assert [label.split(":")[0] for label in labels] == [
            "acked",
            "acked",
            "claimed",
            "delivered",
            "failed",
        ], labels
        # 边界 / 未超期 / 可重试的保留；超期终态都删了
        statuses = [label.split(":")[0] for label in labels]
        assert statuses.count("acked") == 2
        assert statuses.count("failed") == 1  # 只有 next_attempt_at 非空那条

        async with session_scope() as session:
            after_global = int(
                (
                    await session.execute(
                        text(
                            "select count(*) from event_delivery "
                            "where updated_at < :cutoff and ("
                            " status in ('acked','consumed','skipped')"
                            " or (status = 'failed' and next_attempt_at is null))"
                        ),
                        {"cutoff": cutoff},
                    )
                ).scalar_one()
            )
        assert after_global == 0
        # 重跑幂等：第二次删 0 行
        second = await _run_event_purge(now=EVENT_NOW, retention_days=30)
        assert second["deleted"] == 0
    finally:
        await _cleanup_events(keys)


async def test_event_delivery_retention_days_is_configurable(require_db: None) -> None:
    # 10 天前：30 天保留期下不删，7 天保留期下删
    stamp = EVENT_NOW - timedelta(days=10)
    dedupe_key, consumer_id = await _seed_deliveries([("acked", stamp, None)])
    try:
        kept = await _run_event_purge(now=EVENT_NOW, retention_days=30)
        assert kept["deleted"] == 0
        assert len(await _probe_statuses(consumer_id)) == 1

        deleted = await _run_event_purge(now=EVENT_NOW, retention_days=7)
        assert deleted["deleted"] == 1
        assert await _probe_statuses(consumer_id) == {}
    finally:
        await _cleanup_events([dedupe_key])


async def test_event_delivery_batches_and_commits_per_batch(require_db: None) -> None:
    old = EVENT_NOW - timedelta(days=40)
    specs = [("acked", old, None) for _ in range(5)]
    dedupe_key, consumer_id = await _seed_deliveries(specs)
    try:
        fact = await _run_event_purge(
            now=EVENT_NOW, retention_days=30, batch_size=2
        )
        # 5 条超期探针 + 可能存在的其它超期行；至少探针全删且分 ≥3 批
        assert fact["deleted"] >= 5
        assert fact["batches"] >= 3
        assert await _probe_statuses(consumer_id) == {}
        assert (await _run_event_purge(now=EVENT_NOW, retention_days=30))["deleted"] == 0
    finally:
        await _cleanup_events([dedupe_key])


# ------------------------------------------------------------------ 板块成分快照


async def _cleanup_snapshots(board_codes: list[str]) -> None:
    if not board_codes:
        return
    async with session_scope() as session:
        await session.execute(
            text(
                "delete from sector_member_snapshot_batch where board_code = any(:codes)"
            ),
            {"codes": board_codes},
        )


async def _seed_snapshot_day(board: str, day: date, codes: list[str]) -> None:
    async with session_scope() as session:
        session.add(
            SectorMemberSnapshotBatch(
                board_code=board,
                snapshot_date=day,
                board_name="保留期探针",
                kind="concept",
                member_count=len(codes),
                expected_boards=1,
                as_of=EVENT_NOW,
                ingested_at=EVENT_NOW,
                source="probe",
            )
        )
        await session.flush()
        session.add_all(
            [
                SectorMemberSnapshot(
                    board_code=board,
                    snapshot_date=day,
                    code=code,
                    as_of=EVENT_NOW,
                    ingested_at=EVENT_NOW,
                )
                for code in codes
            ]
        )


async def _snapshot_days(board: str) -> list[date]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select snapshot_date from sector_member_snapshot_batch "
                    "where board_code = :b order by snapshot_date"
                ),
                {"b": board},
            )
        ).scalars().all()
    return list(rows)


async def _snapshot_row_count(board: str) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "select count(*) from sector_member_snapshot where board_code = :b"
                    ),
                    {"b": board},
                )
            ).scalar_one()
        )


async def _run_snapshot_purge(
    *, retention_days: int, batch_size: int = 1, today: date = SNAPSHOT_TODAY
) -> dict:
    async with session_scope() as session:
        result = await PurgeSectorMemberSnapshots(
            SqlSyncRepository(session),
            retention_days=retention_days,
            batch_size=batch_size,
        ).execute(today=today)
    return result.fact


async def test_sector_snapshot_purges_expired_days_and_keeps_boundary(
    require_db: None,
) -> None:
    tag = uuid.uuid4().hex[:8]
    board = f"BKPROBE{tag}"
    cutoff = SNAPSHOT_TODAY - timedelta(days=180)
    old_day = cutoff - timedelta(days=7)
    fresh_day = SNAPSHOT_TODAY - timedelta(days=2)
    try:
        await _seed_snapshot_day(board, old_day, ["600000", "600001", "600002"])
        await _seed_snapshot_day(board, cutoff, ["600000"])  # 边界日：保留
        await _seed_snapshot_day(board, fresh_day, ["600000", "600001"])

        fact = await _run_snapshot_purge(retention_days=180)

        assert fact["cutoff"] == cutoff.isoformat()
        assert fact["deleted"] >= 3
        assert fact["deleted_batch_rows"] >= 1
        assert fact["batches"] >= 1
        assert await _snapshot_days(board) == [cutoff, fresh_day]
        assert await _snapshot_row_count(board) == 3  # 1 + 2

        second = await _run_snapshot_purge(retention_days=180)
        assert second["deleted"] == 0
        assert second["batches"] == 0
        assert await _snapshot_days(board) == [cutoff, fresh_day]
    finally:
        await _cleanup_snapshots([board])


async def test_sector_snapshot_retention_days_is_configurable(
    require_db: None,
) -> None:
    tag = uuid.uuid4().hex[:8]
    board = f"BKPROBE{tag}"
    day = SNAPSHOT_TODAY - timedelta(days=60)  # 180 天内、30 天外
    try:
        await _seed_snapshot_day(board, day, ["600000"])

        kept = await _run_snapshot_purge(retention_days=180)
        assert kept["deleted"] == 0
        assert await _snapshot_days(board) == [day]

        deleted = await _run_snapshot_purge(retention_days=30)
        assert deleted["deleted"] == 1
        assert deleted["deleted_batch_rows"] == 1
        assert await _snapshot_days(board) == []
        assert await _snapshot_row_count(board) == 0
    finally:
        await _cleanup_snapshots([board])


async def test_sector_snapshot_batches_one_date_per_commit(require_db: None) -> None:
    tag = uuid.uuid4().hex[:8]
    board = f"BKPROBE{tag}"
    days = [
        SNAPSHOT_TODAY - timedelta(days=400),
        SNAPSHOT_TODAY - timedelta(days=390),
        SNAPSHOT_TODAY - timedelta(days=380),
    ]
    try:
        for day in days:
            await _seed_snapshot_day(board, day, ["600000", "600001"])

        fact = await _run_snapshot_purge(retention_days=180, batch_size=1)

        assert fact["deleted"] >= 6
        assert fact["deleted_batch_rows"] >= 3
        assert fact["batches"] >= 3, "三个日期至少三批（每批一个日期）"
        assert await _snapshot_days(board) == []
        assert (await _run_snapshot_purge(retention_days=180))["batches"] == 0
    finally:
        await _cleanup_snapshots([board])
