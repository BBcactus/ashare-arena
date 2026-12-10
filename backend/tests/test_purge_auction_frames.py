"""`auction_frame` 保留期清理单测（S4，假仓储，不连库）。

三条口径：
1. `trade_date < today - 30 天` 的删掉，边界日（正好 30 天前）与更新的一行都不动；
2. 重跑幂等：第二次删 0 行、不报错；
3. `asyncio.CancelledError` 继续抛，且不 commit。
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from app.marketdata.application.purge_auction_frames import (
    DEFAULT_RETENTION_DAYS,
    PurgeAuctionFrames,
)

TODAY = date(2026, 12, 10)


class _AuctionFrameRepo:
    def __init__(self, days: list[date], *, fail: BaseException | None = None) -> None:
        self.days = set(days)
        self.deleted_calls: list[date] = []
        self.commits = 0
        self._fail = fail

    async def delete_auction_frames_before(self, cutoff: date) -> int:
        self.deleted_calls.append(cutoff)
        if self._fail is not None:
            raise self._fail
        doomed = {day for day in self.days if day < cutoff}
        self.days -= doomed
        return len(doomed)

    async def commit(self) -> None:
        self.commits += 1


def test_default_retention_is_30_days() -> None:
    assert DEFAULT_RETENTION_DAYS == 30


async def test_keeps_rows_within_30_days_and_deletes_older() -> None:
    cutoff = TODAY - timedelta(days=30)
    repo = _AuctionFrameRepo(
        [
            cutoff - timedelta(days=1),  # 更早 → 删
            cutoff,  # 边界日：正好 30 天前 → 保留
            cutoff + timedelta(days=1),  # 30 天内 → 保留
            date(2026, 12, 9),  # 最近 → 保留
        ]
    )

    result = await PurgeAuctionFrames(repo).execute(today=TODAY)  # type: ignore[arg-type]

    assert repo.deleted_calls == [cutoff]
    assert result.fact == {
        "retention_days": 30,
        "cutoff": cutoff.isoformat(),
        "deleted": 1,
    }
    assert repo.days == {cutoff, cutoff + timedelta(days=1), date(2026, 12, 9)}
    assert repo.commits == 1


async def test_second_run_is_idempotent() -> None:
    cutoff = TODAY - timedelta(days=30)
    repo = _AuctionFrameRepo([cutoff - timedelta(days=3), cutoff + timedelta(days=2)])
    use_case = PurgeAuctionFrames(repo)  # type: ignore[arg-type]

    first = await use_case.execute(today=TODAY)
    second = await use_case.execute(today=TODAY)

    assert first.fact["deleted"] == 1
    assert second.fact["deleted"] == 0
    assert repo.commits == 2, "第二次也要 commit（删 0 行也是合法的一次清理）"


async def test_cancellation_propagates_without_commit() -> None:
    repo = _AuctionFrameRepo([], fail=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await PurgeAuctionFrames(repo).execute(today=TODAY)  # type: ignore[arg-type]
    assert repo.commits == 0


def test_rejects_non_positive_retention() -> None:
    with pytest.raises(ValueError, match="retention_days"):
        PurgeAuctionFrames(_AuctionFrameRepo([]), retention_days=0)  # type: ignore[arg-type]
