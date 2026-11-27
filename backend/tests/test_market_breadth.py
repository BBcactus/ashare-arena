"""全市场涨跌家数用例单测（不连库、不联网）。

覆盖：涨跌平计数（缺涨跌幅不计）、三池家数透传、coverage、进程内缓存、
上游缺失写 gap 不当 0（单边缺失仍返回另一部分）。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.breadth import GetMarketBreadth
from app.marketdata.application.sector_flow_local import SectorReference
from app.marketdata.domain.models import FlowTick, MarketFlowTickBatch
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)
DAY = date(2026, 11, 20)


def _tick(change_pct: str | None) -> FlowTick:
    return FlowTick(
        main_net=Decimal(0),
        amount=Decimal(1000),
        change_pct=Decimal(change_pct) if change_pct is not None else None,
    )


class FakeSource:
    def __init__(self, ticks: dict[str, FlowTick], error=None) -> None:
        self.ticks = ticks
        self.error = error
        self.fetch_calls = 0

    async def load_reference(
        self, trade_date: date, *, exact_day: bool = False
    ) -> SectorReference:
        return SectorReference(
            trade_date=trade_date,
            codes=tuple(self.ticks),
            members={},
            board_names={},
            board_kinds={},
        )

    async def fetch_ticks(self, codes, *, trade_date: date | None = None) -> MarketFlowTickBatch:
        self.fetch_calls += 1
        if self.error is not None:
            raise self.error
        return MarketFlowTickBatch(
            ticks={code: tick for code, tick in self.ticks.items() if code in codes},
            requested=len(codes),
            failed_batches=1,
        )


class FakePool:
    def __init__(self, count: int | None = None, *, error: bool = False) -> None:
        self.count = count
        self.error = error

    async def execute(self, trade_date: date | None = None, *, now=None) -> ToolResult:
        if self.error:
            raise DataUnavailable("pool down")
        if self.count is None:
            return missing("pool.unavailable")
        return ok({"trade_date": "2026-11-20", "count": self.count, "stocks": []})


def _use_case(
    ticks: dict[str, FlowTick] | None = None,
    *,
    zt: int | None = 3,
    zb: int | None = 2,
    dt: int | None = 1,
    source_error=None,
    zt_error: bool = False,
) -> tuple[GetMarketBreadth, FakeSource]:
    source = FakeSource(ticks or {}, source_error)
    use_case = GetMarketBreadth(
        source,  # type: ignore[arg-type]
        FakePool(zt, error=zt_error),  # type: ignore[arg-type]
        FakePool(zb),  # type: ignore[arg-type]
        FakePool(dt),  # type: ignore[arg-type]
    )
    return use_case, source


@pytest.mark.asyncio
async def test_counts_direction_and_carries_pool_counts() -> None:
    use_case, _ = _use_case(
        {
            "600000": _tick("0.01"),
            "600001": _tick("0.02"),
            "600002": _tick("-0.01"),
            "600003": _tick("0"),
            "600004": _tick(None),  # 停牌/无涨跌幅：不计入任何一类
        }
    )

    result = await use_case.execute(now=NOW)

    assert result.ok
    assert result.fact["trade_date"] == "2026-11-20"
    assert result.fact["advancing_count"] == 2
    assert result.fact["declining_count"] == 1
    assert result.fact["flat_count"] == 1
    assert result.fact["limit_up_count"] == 3
    assert result.fact["limit_down_count"] == 1
    assert result.fact["broken_board_count"] == 2
    assert result.fact["coverage"] == {
        "requested": 5,
        "quoted": 5,
        "failed_batches": 1,
    }
    assert "market_breadth.partial_coverage:1" in result.extra["notes"]


@pytest.mark.asyncio
async def test_cache_reuses_snapshot_within_ttl() -> None:
    use_case, source = _use_case({"600000": _tick("0.01")}, zt=1, zb=1, dt=1)

    first = await use_case.execute(now=NOW)
    second = await use_case.execute(now=NOW)

    assert first is second
    assert source.fetch_calls == 1


@pytest.mark.asyncio
async def test_quote_failure_keeps_pool_counts_and_records_gap_note() -> None:
    use_case, _ = _use_case(source_error=DataUnavailable("ulist down"), zt=7, zb=2, dt=1)

    result = await use_case.execute(now=NOW)

    assert result.ok
    assert result.fact["advancing_count"] is None
    assert result.fact["declining_count"] is None
    assert result.fact["flat_count"] is None
    assert result.fact["limit_up_count"] == 7
    assert any(
        note.startswith("market_breadth.quotes_unavailable")
        for note in result.extra["notes"]
    )


@pytest.mark.asyncio
async def test_pool_failure_does_not_zero_the_count() -> None:
    use_case, _ = _use_case({"600000": _tick("0.01")}, zt=None, zt_error=True)

    result = await use_case.execute(now=NOW)

    assert result.ok
    assert result.fact["limit_up_count"] is None
    assert "market_breadth.limit_up_unavailable" in result.extra["notes"]


@pytest.mark.asyncio
async def test_all_sources_missing_returns_gap() -> None:
    use_case, _ = _use_case(
        {}, zt=None, zb=None, dt=None, source_error=DataUnavailable("ulist down")
    )

    result = await use_case.execute(now=NOW)

    assert not result.ok
    assert result.gap == "market_breadth.unavailable"
