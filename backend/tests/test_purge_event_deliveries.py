"""`event_delivery` 保留期清理单测（数据一致性 P2-4，假仓储，不连库）。

口径：
1. 只删终态（`acked` / `consumed` / `skipped` / 彻底失败的 `failed`）且
   `updated_at < now - retention_days` 的行；边界时刻与未超期行保留；
   在途（`delivered` / `claimed`）与可重试的 `failed`（next_attempt_at 非空）永不删；
2. 保留天数可配：retention_days=7 与 30 的 cutoff 不同；
3. 分批：每批最多 batch_size 行、每批单独提交；重跑幂等（第二次删 0 行）；
4. `asyncio.CancelledError` 继续抛，且不提交。

已知边界（F9）：本文件假仓储在内存里重复实现了「终态」谓词，把 SQL 谓词改错（例如连可重试
`failed` 也删）时这里仍会绿；改动删除谓词必须同时跑真库用例 `tests/test_retention_purge_db.py`。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.shared.events.application.purge_event_deliveries import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_RETENTION_DAYS,
    PurgeEventDeliveries,
)

NOW = datetime(2026, 12, 16, 4, 14, tzinfo=UTC)


@dataclass
class _Row:
    id: int
    status: str
    updated_at: datetime
    next_attempt_at: datetime | None = None


class _DeliveryStore:
    def __init__(self, rows: list[_Row], *, fail: BaseException | None = None) -> None:
        self.rows = {row.id: row for row in rows}
        self.deleted_calls: list[tuple[datetime, int]] = []
        self.commits = 0
        self._fail = fail

    async def delete_terminal_deliveries_before(
        self, cutoff: datetime, *, limit: int
    ) -> int:
        self.deleted_calls.append((cutoff, limit))
        if self._fail is not None:
            raise self._fail
        doomed = [
            row
            for row in sorted(self.rows.values(), key=lambda r: r.id)
            if row.updated_at < cutoff and _is_terminal(row)
        ][:limit]
        for row in doomed:
            self.rows.pop(row.id, None)
        return len(doomed)

    async def commit(self) -> None:
        self.commits += 1


def _is_terminal(row: _Row) -> bool:
    if row.status in ("acked", "consumed", "skipped"):
        return True
    return row.status == "failed" and row.next_attempt_at is None


def test_defaults() -> None:
    assert DEFAULT_RETENTION_DAYS == 30
    assert DEFAULT_BATCH_SIZE == 1000


def test_keeps_fresh_boundary_and_non_terminal_rows() -> None:
    cutoff = NOW - timedelta(days=30)
    old = cutoff - timedelta(days=1)
    rows = [
        _Row(1, "acked", old),  # 超期终态 → 删
        _Row(2, "acked", cutoff),  # 边界：正好等于 cutoff → 保留
        _Row(3, "acked", cutoff + timedelta(minutes=1)),  # 未超期 → 保留
        _Row(4, "skipped", old),  # 超期旁路终态 → 删
        _Row(5, "consumed", old),  # 合并终态 → 删
        _Row(6, "failed", old, None),  # 重试耗尽（next_attempt_at 为空）→ 删
        _Row(7, "failed", old, old + timedelta(hours=1)),  # 可重试 failed → 保留
        _Row(8, "delivered", old),  # 在途 → 保留
        _Row(9, "claimed", old),  # 在途 → 保留
    ]
    store = _DeliveryStore(rows)

    result = asyncio.run(PurgeEventDeliveries(store).execute(now=NOW))

    assert store.deleted_calls and set(store.deleted_calls) == {
        (cutoff, DEFAULT_BATCH_SIZE)
    }
    assert sorted(store.rows) == [2, 3, 7, 8, 9]
    assert result.fact == {
        "retention_days": 30,
        "cutoff": cutoff.isoformat(),
        "deleted": 4,
        "batches": 1,
    }
    assert store.commits == 1


async def test_retention_days_is_configurable() -> None:
    ten_days_ago = NOW - timedelta(days=10)
    rows = [_Row(1, "acked", ten_days_ago), _Row(2, "acked", NOW - timedelta(days=2))]

    short = _DeliveryStore([*rows])
    result_short = await PurgeEventDeliveries(short, retention_days=7).execute(now=NOW)
    assert result_short.fact["cutoff"] == (NOW - timedelta(days=7)).isoformat()
    assert result_short.fact["deleted"] == 1
    assert sorted(short.rows) == [2]

    long = _DeliveryStore([*rows])
    result_long = await PurgeEventDeliveries(long, retention_days=30).execute(now=NOW)
    assert result_long.fact["cutoff"] == (NOW - timedelta(days=30)).isoformat()
    assert result_long.fact["deleted"] == 0, "30 天保留期下 10 天前的行必须保留"
    assert sorted(long.rows) == [1, 2]


async def test_batches_and_second_run_is_idempotent() -> None:
    old = NOW - timedelta(days=40)
    rows = [_Row(i, "acked", old) for i in range(1, 6)] + [
        _Row(6, "acked", NOW - timedelta(days=1))
    ]
    store = _DeliveryStore(rows)
    use_case = PurgeEventDeliveries(store, batch_size=2)

    first = await use_case.execute(now=NOW)
    assert first.fact["deleted"] == 5
    assert first.fact["batches"] == 3
    assert store.commits == 3, "每批提交一次（2 + 2 + 1）"
    assert sorted(store.rows) == [6]

    second = await use_case.execute(now=NOW)
    assert second.fact["deleted"] == 0
    assert second.fact["batches"] == 0
    assert store.commits == 3, "没有删到行就不开事务提交"


async def test_cancellation_propagates_without_commit() -> None:
    store = _DeliveryStore([], fail=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await PurgeEventDeliveries(store).execute(now=NOW)
    assert store.commits == 0


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"retention_days": 0}, "retention_days"),
        ({"batch_size": 0}, "batch_size"),
        ({"batch_size": 10_001}, "batch_size"),
    ],
)
def test_rejects_invalid_arguments(kwargs: dict, pattern: str) -> None:
    with pytest.raises(ValueError, match=pattern):
        PurgeEventDeliveries(_DeliveryStore([]), **kwargs)
