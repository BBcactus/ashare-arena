"""633 温度/微观分 → 策略影子 `temperature` 适配器单测（item 640 / 审查修复 #2）。

覆盖：三源齐全时映射到 market/sector/stock 分数（sector = rank_pct×100，stock 用
633 纯函数同公式）；缺失/异常时显式 None + gap、不补 0；market/sector/members 走
TTL 缓存而 stock 每拍实时；无代码时不查 stock/sector。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.marketdata.application.strategy_temperature import (
    GAP_MARKET_UNAVAILABLE,
    GAP_SECTOR_MEMBER_MISSING,
    GAP_SECTOR_SCORE_UNAVAILABLE,
    GAP_SECTOR_UNAVAILABLE,
    GAP_STOCK_UNAVAILABLE,
    STRATEGY_TEMPERATURE_SOURCE,
    StrategyTemperatureProvider,
)
from app.marketdata.domain.market_temperature import stock_microstructure_score_from_micro
from app.shared.kernel.result import ToolResult

NOW = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)

MICRO = {
    "available": True,
    "ret_30s": 0.005,
    "volume_ratio_60s": 1.5,
    "book": {"available": True, "imbalance_top1": 0.2, "spread_bps": 10.0},
    "pullback_from_high": -0.01,
}


class _FakeUseCase:
    def __init__(self, result: Any = None, *, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls: list[Any] = []

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self._exc is not None:
            raise self._exc
        return self._result


class _FakeRepo:
    def __init__(self, by_board: dict[str, list[str]]) -> None:
        self._by_board = by_board
        self.kinds: list[str | None] = []

    async def sector_members_by_board(
        self, *, kind: str | None = None
    ) -> dict[str, list[str]]:
        self.kinds.append(kind)
        return self._by_board


def _scope_factory(by_board: dict[str, list[str]], *, fail: bool = False):
    @asynccontextmanager
    async def _scope():
        if fail:
            raise RuntimeError("db down")
        yield _FakeRepo(by_board)

    return _scope


def _market_ok(score: float = 66.7) -> ToolResult:
    return ToolResult.ok_result({"temperature": {"available": True, "score": score}})


def _stock_ok(micro: dict[str, Any] | None = None) -> ToolResult:
    return ToolResult.ok_result({"microstructure": micro or MICRO})


def _sector_ok(rank_pct: Any = 0.8) -> ToolResult:
    return ToolResult.ok_result(
        {"sector_temperature": {"available": True, "strength": {"rank_pct": rank_pct}}}
    )


@pytest.mark.asyncio
async def test_snapshot_with_all_633_sources_maps_scores() -> None:
    market = _FakeUseCase(_market_ok(66.7))
    stock = _FakeUseCase(_stock_ok())
    sector = _FakeUseCase(_sector_ok(0.8))
    provider = StrategyTemperatureProvider(
        market=market,
        stock=stock,
        sector=sector,
        repo_scope=_scope_factory({"BK001": ["600000"]}),
    )

    result = await provider.snapshot(NOW, ["600000"])

    expected_stock = float(stock_microstructure_score_from_micro(MICRO))
    assert expected_stock > 0
    assert result["source"] == STRATEGY_TEMPERATURE_SOURCE == "633"
    assert result["market_temperature_score"] == 66.7
    assert result["sector_temperature_score"] == {"600000": 80.0}
    assert result["stock_microstructure_score"] == {"600000": expected_stock}
    assert result["gaps"] == []
    # 个股调用参数：默认 180s 窗口、不带点/相对强度
    (args, kwargs) = stock.calls[0]
    assert args == ("600000",)
    assert kwargs["include_points"] is False
    assert kwargs["include_relative_strength"] is False
    assert kwargs["window_seconds"] == 180


@pytest.mark.asyncio
async def test_snapshot_missing_sources_are_none_with_gaps_not_zero() -> None:
    market = _FakeUseCase(ToolResult.missing("market_temperature.unavailable"))
    stock = _FakeUseCase(_stock_ok({"available": False}))
    sector = _FakeUseCase(_sector_ok(None))
    provider = StrategyTemperatureProvider(
        market=market,
        stock=stock,
        sector=sector,
        repo_scope=_scope_factory({"BK001": ["600000"]}),
    )

    result = await provider.snapshot(NOW, ["600000", "000001"])

    assert result["market_temperature_score"] is None
    assert result["stock_microstructure_score"] == {}
    assert result["sector_temperature_score"] == {}
    assert result["gaps"] == sorted(
        [
            GAP_MARKET_UNAVAILABLE,
            GAP_STOCK_UNAVAILABLE,
            GAP_SECTOR_SCORE_UNAVAILABLE,
            GAP_SECTOR_MEMBER_MISSING,
        ]
    )
    # 缺失绝不以 0 占位
    assert 0 not in result["stock_microstructure_score"].values()
    assert 0 not in result["sector_temperature_score"].values()


@pytest.mark.asyncio
async def test_snapshot_market_and_sector_unavailable_results() -> None:
    provider = StrategyTemperatureProvider(
        market=_FakeUseCase(ToolResult.missing("emotion.gap")),
        stock=_FakeUseCase(_stock_ok()),
        sector=_FakeUseCase(ToolResult.missing("sector_temperature.unknown_sector")),
        repo_scope=_scope_factory({"BK001": ["600000"]}),
    )
    result = await provider.snapshot(NOW, ["600000"])
    assert result["market_temperature_score"] is None
    assert result["sector_temperature_score"] == {}
    assert result["stock_microstructure_score"] == {
        "600000": float(stock_microstructure_score_from_micro(MICRO))
    }
    assert GAP_MARKET_UNAVAILABLE in result["gaps"]
    assert GAP_SECTOR_SCORE_UNAVAILABLE in result["gaps"]
    assert GAP_STOCK_UNAVAILABLE not in result["gaps"]


@pytest.mark.asyncio
async def test_snapshot_caches_market_sector_members_but_stock_is_fresh() -> None:
    ticks = {"t": 100.0}
    market = _FakeUseCase(_market_ok(55.0))
    stock = _FakeUseCase(_stock_ok())
    sector = _FakeUseCase(_sector_ok(0.5))
    members_calls = {"n": 0}

    @asynccontextmanager
    async def _scope():
        members_calls["n"] += 1
        yield _FakeRepo({"BK001": ["600000"]})

    provider = StrategyTemperatureProvider(
        market=market,
        stock=stock,
        sector=sector,
        repo_scope=_scope,
        clock=lambda: ticks["t"],
        cache_seconds=15.0,
        members_cache_seconds=300.0,
    )

    await provider.snapshot(NOW, ["600000"])
    ticks["t"] = 110.0
    await provider.snapshot(NOW, ["600000"])
    assert len(market.calls) == 1
    assert len(sector.calls) == 1
    assert members_calls["n"] == 1
    assert len(stock.calls) == 2  # 个股微观每拍实时，不缓存

    ticks["t"] = 116.0  # 超过 15s 缓存
    await provider.snapshot(NOW, ["600000"])
    assert len(market.calls) == 2
    assert len(sector.calls) == 2
    assert members_calls["n"] == 1  # members 缓存 300s 仍在


@pytest.mark.asyncio
async def test_snapshot_errors_degrade_to_gaps_without_raising() -> None:
    # members 正常给了 600000，但 sector 查询抛错
    provider = StrategyTemperatureProvider(
        market=_FakeUseCase(exc=RuntimeError("market boom")),
        stock=_FakeUseCase(exc=RuntimeError("stock boom")),
        sector=_FakeUseCase(exc=RuntimeError("sector boom")),
        repo_scope=_scope_factory({"BK001": ["600000"]}),
    )
    result = await provider.snapshot(NOW, ["600000"])
    assert result["market_temperature_score"] is None
    assert result["stock_microstructure_score"] == {}
    assert result["sector_temperature_score"] == {}
    assert GAP_MARKET_UNAVAILABLE in result["gaps"]
    assert GAP_STOCK_UNAVAILABLE in result["gaps"]
    assert GAP_SECTOR_UNAVAILABLE in result["gaps"]


@pytest.mark.asyncio
async def test_snapshot_members_error_degrades_to_gap() -> None:
    provider = StrategyTemperatureProvider(
        market=_FakeUseCase(_market_ok(60.0)),
        stock=_FakeUseCase(_stock_ok()),
        sector=_FakeUseCase(_sector_ok(0.4)),
        repo_scope=_scope_factory({}, fail=True),
    )
    result = await provider.snapshot(NOW, ["600000"])
    assert result["market_temperature_score"] == 60.0
    assert result["sector_temperature_score"] == {}
    assert GAP_SECTOR_MEMBER_MISSING in result["gaps"]
    assert result["stock_microstructure_score"] == {
        "600000": float(stock_microstructure_score_from_micro(MICRO))
    }


@pytest.mark.asyncio
async def test_snapshot_empty_codes_skips_stock_and_sector() -> None:
    market = _FakeUseCase(_market_ok(50.0))
    stock = _FakeUseCase(_stock_ok())
    sector = _FakeUseCase(_sector_ok(0.5))
    provider = StrategyTemperatureProvider(
        market=market,
        stock=stock,
        sector=sector,
        repo_scope=_scope_factory({"BK001": ["600000"]}),
    )
    result = await provider.snapshot(NOW, [])
    assert result["market_temperature_score"] == 50.0
    assert result["stock_microstructure_score"] == {}
    assert result["sector_temperature_score"] == {}
    assert result["gaps"] == []
    assert stock.calls == []
    assert sector.calls == []


@pytest.mark.asyncio
async def test_snapshot_sector_mapping_requests_industry_and_tie_breaks_by_board() -> None:
    """行业温度只查 industry 板块；同代码多行业时按 board_code 升序取第一。"""
    captured: list[_FakeRepo] = []

    @asynccontextmanager
    async def _scope():
        repo = _FakeRepo({"BK002": ["600000"], "BK001": ["600000"]})
        captured.append(repo)
        yield repo

    sector = _FakeUseCase(_sector_ok(0.5))
    provider = StrategyTemperatureProvider(
        market=_FakeUseCase(_market_ok(70.0)),
        stock=_FakeUseCase(_stock_ok()),
        sector=sector,
        repo_scope=_scope,
    )
    result = await provider.snapshot(NOW, ["600000"])
    assert captured[0].kinds == ["industry"]
    assert sector.calls[0][0] == ("BK001",)
    assert result["sector_temperature_score"] == {"600000": 50.0}


@pytest.mark.asyncio
async def test_snapshot_sector_rank_pct_bounds_and_decimal() -> None:
    provider = StrategyTemperatureProvider(
        market=_FakeUseCase(_market_ok(Decimal("61.5"))),
        stock=_FakeUseCase(_stock_ok()),
        sector=_FakeUseCase(_sector_ok(Decimal("0.3333"))),
        repo_scope=_scope_factory({"BK001": ["600000"]}),
    )
    result = await provider.snapshot(NOW, ["600000"])
    assert result["market_temperature_score"] == 61.5
    assert result["sector_temperature_score"] == {"600000": 33.33}
    assert result["gaps"] == []
