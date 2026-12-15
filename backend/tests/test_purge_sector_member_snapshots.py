"""`sector_member_snapshot` 保留期清理单测（数据一致性 P2-4，假仓储，不连库）。

口径：
1. `snapshot_date < today - retention_days` 的批次（成员明细 + batch 元数据）删掉，
   边界日与更新日期保留；
2. 保留天数可配（默认 180 天，一周一份快照）；
3. 分批：每批最多 `batch_size` 个 snapshot_date、每批单独提交；重跑幂等；
4. `asyncio.CancelledError` 继续抛，且不提交。
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from app.marketdata.application.purge_sector_member_snapshots import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_RETENTION_DAYS,
    PurgeSectorMemberSnapshots,
)

TODAY = date(2026, 12, 16)


class _SnapshotRepo:
    def __init__(
        self, days: dict[date, int], *, fail: BaseException | None = None
    ) -> None:
        # day -> 该日期的成员明细行数（batch 元数据固定每日 1 行）
        self.days = dict(days)
        self.deleted_calls: list[tuple[date, int]] = []
        self.commits = 0
        self._fail = fail

    async def delete_sector_member_snapshots_before(
        self, cutoff: date, *, batch_dates: int
    ) -> tuple[int, int]:
        self.deleted_calls.append((cutoff, batch_dates))
        if self._fail is not None:
            raise self._fail
        expired = sorted(day for day in self.days if day < cutoff)[:batch_dates]
        if not expired:
            return (0, 0)
        deleted_rows = 0
        for day in expired:
            deleted_rows += self.days.pop(day)
        return (deleted_rows, len(expired))

    async def commit(self) -> None:
        self.commits += 1


def test_defaults() -> None:
    assert DEFAULT_RETENTION_DAYS == 180
    assert DEFAULT_BATCH_SIZE == 1


async def test_keeps_boundary_and_fresh_snapshots() -> None:
    cutoff = TODAY - timedelta(days=180)
    repo = _SnapshotRepo(
        {
            cutoff - timedelta(days=1): 10,  # 更早 → 删
            cutoff: 20,  # 边界日：正好 180 天前 → 保留
            cutoff + timedelta(days=7): 30,  # 未超期 → 保留
            date(2026, 12, 9): 40,  # 最近 → 保留
        }
    )

    result = await PurgeSectorMemberSnapshots(repo).execute(today=TODAY)

    assert repo.deleted_calls and set(repo.deleted_calls) == {
        (cutoff, DEFAULT_BATCH_SIZE)
    }
    assert result.fact == {
        "retention_days": 180,
        "cutoff": cutoff.isoformat(),
        "deleted": 10,
        "deleted_batch_rows": 1,
        "batches": 1,
    }
    assert sorted(repo.days) == [
        cutoff,
        cutoff + timedelta(days=7),
        date(2026, 12, 9),
    ]
    assert repo.commits == 1


async def test_retention_days_is_configurable() -> None:
    snapshot_day = date(2026, 11, 1)
    short = _SnapshotRepo({snapshot_day: 5})
    short_result = await PurgeSectorMemberSnapshots(short, retention_days=30).execute(
        today=TODAY
    )
    assert short_result.fact["cutoff"] == (TODAY - timedelta(days=30)).isoformat()
    assert short_result.fact["deleted"] == 5
    assert short.days == {}

    long = _SnapshotRepo({snapshot_day: 5})
    long_result = await PurgeSectorMemberSnapshots(long, retention_days=365).execute(
        today=TODAY
    )
    assert long_result.fact["cutoff"] == (TODAY - timedelta(days=365)).isoformat()
    assert long_result.fact["deleted"] == 0
    assert long.days == {snapshot_day: 5}


async def test_batches_by_snapshot_date_and_is_idempotent() -> None:
    days = {
        date(2026, 1, 5): 3,
        date(2026, 1, 12): 4,
        date(2026, 1, 19): 5,
        date(2026, 12, 7): 6,
    }
    repo = _SnapshotRepo(days)
    use_case = PurgeSectorMemberSnapshots(repo)

    first = await use_case.execute(today=TODAY)
    assert first.fact["deleted"] == 12
    assert first.fact["deleted_batch_rows"] == 3
    assert first.fact["batches"] == 3
    assert repo.commits == 3, "每个 snapshot_date 一批、单独提交"
    assert repo.days == {date(2026, 12, 7): 6}

    second = await use_case.execute(today=TODAY)
    assert second.fact["deleted"] == 0
    assert second.fact["batches"] == 0
    assert repo.commits == 3


async def test_cancellation_propagates_without_commit() -> None:
    repo = _SnapshotRepo({}, fail=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await PurgeSectorMemberSnapshots(repo).execute(today=TODAY)
    assert repo.commits == 0


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [({"retention_days": 0}, "retention_days"), ({"batch_size": 0}, "batch_size")],
)
def test_rejects_invalid_arguments(kwargs: dict, pattern: str) -> None:
    with pytest.raises(ValueError, match=pattern):
        PurgeSectorMemberSnapshots(_SnapshotRepo({}), **kwargs)
