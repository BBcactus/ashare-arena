"""P2.1 源级健康存储：状态机 / 冷却 / 回切 / 写放大。

内存实现是权威，`flush` 只写脏行；这里用假时钟与假仓储，不起数据库。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.marketdata.domain.source_health import (
    InMemorySourceHealthStore,
    SourceHealth,
)
from app.shared.kernel.data_capability import DataCapability

QUOTE = DataCapability.QUOTE


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _Repo:
    def __init__(self) -> None:
        self.flushed: list[SourceHealth] = []
        self.calls = 0

    async def load(self) -> list[SourceHealth]:
        return []

    async def flush(self, rows):
        self.calls += 1
        self.flushed = list(rows)
        return len(rows)


def _store(**kwargs) -> tuple[InMemorySourceHealthStore, _Clock, _Repo]:
    clock = _Clock(datetime(2026, 12, 2, 9, 30, tzinfo=UTC))
    repo = _Repo()
    store = InMemorySourceHealthStore(
        failure_threshold=3,
        cooldown_seconds=60.0,
        recover_successes=2,
        clock=clock,
        repository=repo,
        **kwargs,
    )
    return store, clock, repo


def test_three_failures_enter_cooling() -> None:
    store, clock, _ = _store()
    for _ in range(3):
        store.record_failure("eastmoney", QUOTE, "timeout")
    row = store.get("eastmoney", QUOTE)
    assert row is not None
    assert row.status == "cooling"
    assert row.consecutive_failures == 3
    assert row.cooldown_until == clock.now + timedelta(seconds=60)
    assert store.is_cooling("eastmoney", QUOTE)


def test_transition_emitted_once_not_every_failure() -> None:
    store, _, _ = _store()
    transitions = [store.record_failure("eastmoney", QUOTE, "timeout") for _ in range(4)]
    kinds = [t.to_status for t in transitions if t is not None]
    assert kinds == ["degraded", "cooling"]


def test_cooldown_expiry_turns_half_open() -> None:
    store, clock, _ = _store()
    for _ in range(3):
        store.record_failure("eastmoney", QUOTE, "timeout")
    clock.advance(61)
    row = store.get("eastmoney", QUOTE)
    assert row is not None
    assert store.effective_status(row) == "unknown"
    assert not store.is_cooling("eastmoney", QUOTE)


def test_recovery_needs_two_successes() -> None:
    store, clock, _ = _store()
    for _ in range(3):
        store.record_failure("eastmoney", QUOTE, "timeout")
    clock.advance(61)
    assert store.record_success("eastmoney", QUOTE, 12) is None
    assert store.get("eastmoney", QUOTE).status == "cooling"  # 半开：第一枪还不回 ok
    transition = store.record_success("eastmoney", QUOTE, 10)
    assert transition is not None
    assert transition.to_status == "ok"
    row = store.get("eastmoney", QUOTE)
    assert row is not None and row.cooldown_until is None


def test_rate_limited_degrades_before_cooling() -> None:
    store, _, _ = _store()
    store.record_failure("tencent", QUOTE, "rate_limited")
    store.record_failure("tencent", QUOTE, "rate_limited")
    row = store.get("tencent", QUOTE)
    assert row is not None and row.status == "degraded"
    store.record_failure("tencent", QUOTE, "rate_limited")
    assert store.get("tencent", QUOTE).status == "cooling"


def test_switches_24h_counts_only_within_window() -> None:
    store, clock, _ = _store()
    store.record_success("tencent", QUOTE, 10, switched=True)
    assert store.get("tencent", QUOTE).switches_24h == 1
    clock.advance(3600)
    store.record_success("tencent", QUOTE, 10, switched=True)
    assert store.get("tencent", QUOTE).switches_24h == 2
    clock.advance(25 * 3600)
    store.record_success("tencent", QUOTE, 10, switched=True)
    assert store.get("tencent", QUOTE).switches_24h == 1


def test_flush_writes_dirty_rows_once() -> None:
    store, _, repo = _store()
    store.record_success("eastmoney", QUOTE, 10)
    store.record_failure("tencent", QUOTE, "timeout")
    rows = store._dirty
    assert len(rows) == 2

    import asyncio

    written = asyncio.run(store.flush())
    assert written == 2
    assert repo.calls == 1
    assert asyncio.run(store.flush()) == 0
    assert repo.calls == 1


def test_stale_row_reads_as_unknown() -> None:
    store, clock, _ = _store(ttl_seconds=900.0)
    store.record_success("eastmoney", QUOTE, 10)
    store.record_success("eastmoney", QUOTE, 10)
    row = store.get("eastmoney", QUOTE)
    assert row is not None and row.status == "ok"
    clock.advance(901)
    assert store.effective_status(row) == "unknown"


def test_sync_catalog_disables_removed_rows() -> None:
    store, _, _ = _store()
    store.record_success("eastmoney", QUOTE, 10)
    store.sync_catalog([("eastmoney", QUOTE, True), ("tencent", QUOTE, False)])
    assert store.get("tencent", QUOTE).status == "disabled"
    assert store.get("eastmoney", QUOTE).status == "ok"
    store.sync_catalog([("tencent", QUOTE, True)])
    assert store.get("eastmoney", QUOTE).status == "disabled"
    assert store.get("tencent", QUOTE).status == "unknown"


@pytest.mark.parametrize("status", ["ok", "degraded", "cooling", "unknown", "disabled"])
def test_status_rank_is_defined(status: str) -> None:
    from app.marketdata.domain.source_health import STATUS_RANK

    assert status in STATUS_RANK
