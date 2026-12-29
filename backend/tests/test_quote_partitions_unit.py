"""quote_tick / quote_book 日分区与保留期的纯规则 + 用例单测（不连库）。"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.marketdata.application.purge_quote_details import PurgeQuoteDetails
from app.marketdata.domain.quote_partitions import (
    QuotePartition,
    partition_bounds,
    partition_day,
    partition_day_of,
    partition_name,
    plan_retention,
    retention_cutoff,
)

LOOP_SCOPE = "session"


def _part(table: str, day: date) -> QuotePartition:
    return QuotePartition(table=table, name=partition_name(table, day), day=day)


class _FakeRepo:
    def __init__(self, partitions: list[QuotePartition]) -> None:
        self.partitions = list(partitions)
        self.dropped_calls: list[tuple[str, str]] = []
        self.commits = 0

    async def list_quote_partitions(self) -> list[QuotePartition]:
        return list(self.partitions)

    async def drop_quote_partition(self, table: str, name: str) -> None:
        self.dropped_calls.append((table, name))
        self.partitions = [
            item for item in self.partitions if not (item.table == table and item.name == name)
        ]

    async def commit(self) -> None:
        self.commits += 1


def test_partition_name_and_day_roundtrip() -> None:
    assert partition_name("quote_tick", date(2026, 12, 24)) == "quote_tick_20261224"
    assert partition_name("quote_book", date(2026, 1, 2)) == "quote_book_20260102"
    assert partition_day("quote_tick", "quote_tick_20261224") == date(2026, 12, 24)
    # 别的表前缀 / 非日期后缀 / 未来手工子表 → None，不删除
    assert partition_day("quote_book", "quote_tick_20261224") is None
    assert partition_day("quote_tick", "quote_tick_custom") is None
    assert partition_day("quote_tick", "quote_tick_20261340") is None
    with pytest.raises(ValueError):
        partition_name("oms_order", date(2026, 12, 24))


def test_partition_day_of_uses_shanghai_natural_day() -> None:
    # 2026-12-22 16:05 UTC = 2026-12-23 00:05 上海时间
    ts = datetime(2026, 12, 22, 16, 5, tzinfo=UTC)
    assert partition_day_of(ts) == date(2026, 12, 23)
    start, end = partition_bounds(date(2026, 12, 23))
    assert start == datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 23, 16, 0, tzinfo=UTC)


def test_retention_cutoff_counts_trading_days_only() -> None:
    # 2026-12-24 周四；往前 5 个交易日：24/23/22/21/18
    assert retention_cutoff(date(2026, 12, 24), 5) == date(2026, 12, 18)
    assert retention_cutoff(date(2026, 12, 24), 1) == date(2026, 12, 24)
    # 周六回退到周五（12-25）再往前数 5 个交易日：25/24/23/22/21
    assert retention_cutoff(date(2026, 12, 26), 5) == date(2026, 12, 21)
    # 2026 国庆后首个交易日 10-09；往前跳过 10-01~10-08 假期
    assert retention_cutoff(date(2026, 10, 9), 5) == date(2026, 9, 25)
    with pytest.raises(ValueError):
        retention_cutoff(date(2026, 12, 24), 0)


def test_plan_retention_classifies_partitions() -> None:
    today = date(2026, 12, 24)
    partitions = [
        _part("quote_tick", date(2026, 12, 24)),  # kept（今天）
        _part("quote_tick", date(2026, 12, 18)),  # kept（cutoff 当天）
        _part("quote_tick", date(2026, 12, 17)),  # candidate
        _part("quote_tick", date(2026, 12, 12)),  # 周六且早于 cutoff → 跳过不删
        _part("quote_book", date(2026, 12, 16)),  # candidate
        QuotePartition(table="quote_tick", name="quote_tick_custom", day=None),
    ]
    plan = plan_retention(partitions, today=today, retention_days=5)
    assert plan.cutoff == date(2026, 12, 18)
    assert [item.name for item in plan.candidates] == [
        "quote_book_20261216",
        "quote_tick_20261217",
    ]
    assert [item.name for item in plan.kept] == [
        "quote_tick_20261218",
        "quote_tick_20261224",
    ]
    assert [item.name for item in plan.skipped_non_trading] == ["quote_tick_20261212"]
    assert [item.name for item in plan.skipped_unrecognized] == ["quote_tick_custom"]


def _partitions_around_today() -> list[QuotePartition]:
    return [
        _part("quote_tick", date(2026, 12, 24)),  # kept
        _part("quote_tick", date(2026, 12, 18)),  # kept (cutoff)
        _part("quote_tick", date(2026, 12, 17)),  # candidate
        _part("quote_tick", date(2026, 12, 12)),  # 周六且过期 → 跳过
        _part("quote_book", date(2026, 12, 16)),  # candidate
    ]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_purge_disabled_default_never_drops() -> None:
    repo = _FakeRepo(_partitions_around_today())
    result = await PurgeQuoteDetails(repo, dry_run=False).execute(today=date(2026, 12, 24))
    assert result.fact["action"] == "disabled"
    assert result.fact["enabled"] is False
    assert [item["partition"] for item in result.fact["candidates"]] == [
        "quote_book_20261216",
        "quote_tick_20261217",
    ]
    assert result.fact["dropped"] == []
    assert repo.dropped_calls == []
    assert repo.commits == 0


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_purge_enabled_dry_run_default_is_noop() -> None:
    repo = _FakeRepo(_partitions_around_today())
    result = await PurgeQuoteDetails(repo, enabled=True).execute(today=date(2026, 12, 24))
    assert result.fact["action"] == "dry_run"
    assert result.fact["enabled"] is True
    assert result.fact["dry_run"] is True
    assert len(result.fact["candidates"]) == 2
    assert result.fact["dropped"] == []
    assert repo.dropped_calls == []


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_purge_enabled_live_drops_only_expired_and_is_idempotent() -> None:
    repo = _FakeRepo(_partitions_around_today())
    purge = PurgeQuoteDetails(repo, enabled=True, dry_run=False)
    first = await purge.execute(today=date(2026, 12, 24))
    assert first.fact["action"] == "dropped"
    assert first.fact["dropped"] == [
        {"table": "quote_book", "partition": "quote_book_20261216", "day": "2026-12-16"},
        {"table": "quote_tick", "partition": "quote_tick_20261217", "day": "2026-12-17"},
    ]
    assert repo.dropped_calls == [
        ("quote_book", "quote_book_20261216"),
        ("quote_tick", "quote_tick_20261217"),
    ]
    assert repo.commits == 1
    # 保留分区 + 非交易日分区仍在
    remaining = sorted(item.name for item in repo.partitions)
    assert remaining == [
        "quote_tick_20261212",
        "quote_tick_20261218",
        "quote_tick_20261224",
    ]
    second = await purge.execute(today=date(2026, 12, 24))
    assert second.fact["action"] == "dropped"
    assert second.fact["candidates"] == []
    assert second.fact["dropped"] == []
    assert repo.commits == 1  # 无可删不提交


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_purge_skips_non_trading_today() -> None:
    repo = _FakeRepo(_partitions_around_today())
    result = await PurgeQuoteDetails(repo, enabled=True, dry_run=False).execute(
        today=date(2026, 12, 26)  # 周六
    )
    assert result.fact["action"] == "skipped_non_trading_day"
    assert result.fact["today_is_trading_day"] is False
    assert repo.dropped_calls == []


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_purge_rejects_non_positive_retention() -> None:
    with pytest.raises(ValueError):
        PurgeQuoteDetails(_FakeRepo([]), retention_days=0)
