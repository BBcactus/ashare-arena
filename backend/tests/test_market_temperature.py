"""item 633 盘中市场温度 / 情绪 / 微观结构特征快照测试。

覆盖：纯函数固定样例数值、未来数据剔除、缺数据/过期/未启用不补 0、非交易时段，
以及三个只读用例（概览 / 个股 / 板块）与日志/摘要上限。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.marketdata.application.get_market_temperature import (
    GetMarketTemperature,
    GetSectorTemperature,
    GetStockTemperature,
)
from app.marketdata.domain.market_temperature import (
    COMPONENT_WEIGHTS,
    GAP_BOOK_STALE,
    GAP_BOOK_UNAVAILABLE,
    GAP_LARGE_ORDER_UNAVAILABLE,
    GAP_LIMIT_PRICE_UNAVAILABLE,
    GAP_NO_SAMPLES,
    GAP_VOLUME_5M_BASE_MISSING,
    GAP_VOLUME_PREV_ZERO,
    TEMPERATURE_RULE_VERSION,
    TempBook,
    TempTick,
    build_market_temperature,
    build_sector_linkage,
    classify_stage,
    compute_microstructure,
    median_clock,
    render_market_summary,
    render_sector_summary,
    render_stock_summary,
    temperature_payload_status,
)
from app.marketdata.domain.models import DepthLevel
from app.marketdata.domain.quote_stream import (
    QuoteStreamFrame,
    QuoteStreamRing,
    StreamBook,
    StreamTick,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult

CST = timezone(timedelta(hours=8))
DAY = date(2026, 12, 24)  # 周四，交易日
WEEKEND = date(2026, 12, 26)  # 周六


def _dt(hour: int, minute: int, second: int = 0, *, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=CST)


def _tick(
    ts: datetime,
    price: Any,
    *,
    volume: int = 1000,
    amount: Any = None,
    change_pct: Any = None,
    limit_up: Any = None,
) -> TempTick:
    price_dec = price if isinstance(price, Decimal) else Decimal(str(price))
    if amount is None:
        # 均价固定 10.00，便于验证 VWAP 偏离（不是 price*volume 的平凡值）
        amount_dec = Decimal("10.00") * Decimal(volume)
    else:
        amount_dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    return TempTick(
        ts=ts,
        price=price_dec,
        change_pct=None if change_pct is None else Decimal(str(change_pct)),
        volume=volume,
        amount=amount_dec,
        limit_up=None if limit_up is None else Decimal(str(limit_up)),
    )


def _levels(*pairs: tuple[str, int]) -> tuple[DepthLevel, ...]:
    return tuple(DepthLevel(price=Decimal(price), qty=qty) for price, qty in pairs)


def _repo_scope(repo: Any):
    @asynccontextmanager
    async def _cm() -> AsyncIterator[Any]:
        yield repo

    return _cm


# ---------------------------------------------------------------------------
# 纯函数：微观结构
# ---------------------------------------------------------------------------


def _ticks_13() -> list[TempTick]:
    """10:00:00–10:06:00 每 30s 一拍，价格 10.00→10.60，累计量 1000*(i+1)^2，均价 10.00。"""
    base = _dt(10, 0, 0)
    return [
        _tick(
            base + timedelta(seconds=30 * i),
            Decimal("10.00") + Decimal("0.05") * i,
            volume=1000 * (i + 1) ** 2,
        )
        for i in range(13)
    ]


def test_compute_microstructure_fixed_sample_values() -> None:
    moment = _dt(10, 6, 0)
    out = compute_microstructure(ticks=_ticks_13(), window_seconds=180, now=moment)

    assert out["available"] is True
    assert out["samples"] == 7  # 10:03:00..10:06:00
    assert out["first_ts"] == _dt(10, 3, 0)
    assert out["last_ts"] == moment
    assert out["price"] == 10.6
    assert out["ret_30s"] == 0.0047  # 10.60/10.55-1
    assert out["ret_60s"] == 0.0095  # 10.60/10.50-1
    assert out["ret_window"] == 0.0291  # 10.60/10.30-1
    assert out["high"] == 10.6
    assert out["low"] == 10.3
    assert out["pullback_from_high"] == 0.0
    assert out["vwap"] == 10.0
    assert out["vwap_deviation"] == 0.06
    assert out["volume_last_60s"] == 48000  # v12 - v10
    assert out["volume_prev_60s"] == 40000  # v10 - v8
    assert out["volume_ratio_60s"] == 1.2
    assert out["volume_change_60s"] == 0.2
    assert out["volume_surge"] is False
    # 前 5 分钟均量 = (v10 - v0)/5 = (121000-1000)/5 = 24000 → 48000/24000 = 2.0
    assert out["volume_ratio_5m"] == 2.0
    assert out["price_volume"]["state"] == "价涨量增"
    assert out["price_volume"]["divergent"] is False
    assert out["data_age_seconds"] == 0.0
    assert out["stale"] is False
    assert out["book"] == {"available": False}
    assert out["at_limit_up"] is None
    assert out["seal"] is None
    assert out["large_order"] is None
    assert len(out["points"]) == 7
    assert out["points"][0]["ts"] == _dt(10, 3, 0)
    assert out["points"][-1]["ts"] == moment
    gaps = set(out["gaps"])
    assert GAP_BOOK_UNAVAILABLE in gaps
    assert GAP_LIMIT_PRICE_UNAVAILABLE in gaps
    assert GAP_LARGE_ORDER_UNAVAILABLE in gaps
    assert GAP_VOLUME_5M_BASE_MISSING not in gaps  # 默认 180s 窗口也能算 5 分钟量比


def test_compute_microstructure_drops_future_samples() -> None:
    moment = _dt(10, 5, 0)
    out = compute_microstructure(ticks=_ticks_13(), window_seconds=180, now=moment)

    assert out["available"] is True
    assert out["last_ts"] == moment
    assert out["price"] == 10.5  # 10:05:00 的价，不是 10:06:00 的 10.60
    assert out["samples"] == 7  # 10:02:00..10:05:00
    assert all(point["ts"] <= moment for point in out["points"])
    assert out["high"] == 10.5
    assert out["high"] <= 10.5


def test_compute_microstructure_no_samples_and_all_future() -> None:
    empty = compute_microstructure(ticks=(), now=_dt(10, 6, 0))
    assert empty == {
        "available": False,
        "samples": 0,
        "window_seconds": 180,
        "gaps": [GAP_NO_SAMPLES],
    }
    future = compute_microstructure(ticks=[_tick(_dt(10, 7, 0), "10.50")], now=_dt(10, 6, 0))
    assert future["available"] is False
    assert future["gaps"] == [GAP_NO_SAMPLES]


def test_compute_microstructure_five_minute_ratio_with_default_window() -> None:
    """回归：默认窗口 180s 也要能回看 6 分钟前的量能基线算 5 分钟量比。"""
    ticks = [
        _tick(_dt(10, 0, 0), "10.00", volume=1000),
        _tick(_dt(10, 2, 0), "10.00", volume=1000),
        _tick(_dt(10, 3, 0), "10.00", volume=10000),
        _tick(_dt(10, 4, 0), "10.00", volume=10000),
        _tick(_dt(10, 5, 0), "10.00", volume=20000),
        _tick(_dt(10, 6, 0), "10.00", volume=26000),
    ]
    out = compute_microstructure(ticks=ticks, window_seconds=180, now=_dt(10, 6, 0))

    assert out["samples"] == 4  # 10:03..10:06
    assert out["volume_last_60s"] == 6000  # 26000 - 20000
    assert out["volume_prev_60s"] == 10000  # 20000 - 10000
    assert out["volume_ratio_60s"] == 0.6
    # 前 5 分钟均量 = (20000 - 1000) / 5 = 3800 → 6000 / 3800 = 1.5789
    assert out["volume_ratio_5m"] == 1.5789
    assert GAP_VOLUME_5M_BASE_MISSING not in out["gaps"]

    # 去掉 10:00:00 基线后，5 分钟量比缺失且写 gap（不补 0）
    no_base = compute_microstructure(ticks=ticks[1:], window_seconds=180, now=_dt(10, 6, 0))
    assert no_base["volume_ratio_5m"] is None
    assert GAP_VOLUME_5M_BASE_MISSING in no_base["gaps"]


def test_compute_microstructure_zero_prev_volume_gap() -> None:
    ticks = [
        _tick(_dt(10, 4, 0), "10.00", volume=5000),
        _tick(_dt(10, 5, 0), "10.00", volume=5000),
        _tick(_dt(10, 6, 0), "10.00", volume=8000),
    ]
    out = compute_microstructure(ticks=ticks, window_seconds=180, now=_dt(10, 6, 0))
    assert out["volume_ratio_60s"] is None
    assert out["volume_change_60s"] is None
    assert out["volume_surge"] is False
    assert GAP_VOLUME_PREV_ZERO in out["gaps"]


def test_compute_microstructure_book_fields_and_imbalance() -> None:
    ticks = [
        _tick(_dt(10, 5, 0), "10.00", volume=1000, limit_up="11.00"),
        _tick(_dt(10, 5, 30), "10.00", volume=2000, limit_up="11.00"),
        _tick(_dt(10, 6, 0), "10.00", volume=3000, limit_up="11.00"),
    ]
    book = TempBook(
        ts=_dt(10, 5, 30),
        bids=_levels(("10.00", 600), ("9.99", 400)),
        asks=_levels(("10.02", 400), ("10.03", 100)),
    )
    out = compute_microstructure(ticks=ticks, books=[book], window_seconds=180, now=_dt(10, 6, 0))

    detail = out["book"]
    assert detail["available"] is True
    assert detail["bid_levels"] == 2
    assert detail["ask_levels"] == 2
    # (10.02-10.00)/10.01*10000 = 19.980019… → 19.98 bps
    assert detail["spread_bps"] == 19.98
    assert detail["imbalance_top1"] == 0.2  # (600-400)/1000
    assert detail["imbalance_top5"] == 0.3333  # (1000-500)/1500
    assert detail["age_seconds"] == 30.0
    assert detail["stale"] is False
    assert out["at_limit_up"] is False
    assert out["seal"] is None
    assert GAP_BOOK_UNAVAILABLE not in out["gaps"]


def test_compute_microstructure_book_stale_and_invalid_levels() -> None:
    ticks = [_tick(_dt(10, 6, 0), "10.00", limit_up="11.00")]
    book = TempBook(
        ts=_dt(10, 4, 0),
        bids=_levels(("0", 500), ("10.00", 100)),  # 首档无效 → 整侧截断为空
        asks=_levels(("10.05", 100)),
    )
    out = compute_microstructure(ticks=ticks, books=[book], window_seconds=180, now=_dt(10, 6, 0))

    detail = out["book"]
    assert detail["available"] is True
    assert detail["bid_levels"] == 0
    assert detail["best_bid"] is None
    assert detail["best_ask"] == 10.05
    assert detail["spread_bps"] is None
    assert detail["imbalance_top1"] is None
    assert detail["imbalance_top5"] == -1.0
    assert detail["age_seconds"] == 120.0
    assert detail["stale"] is True
    assert GAP_BOOK_STALE in out["gaps"]
    # 未来盘口不得参与（book 晚于 now 被剔除）
    future_book = TempBook(ts=_dt(10, 7, 0), bids=_levels(("10.00", 100)))
    ignored = compute_microstructure(
        ticks=ticks, books=[future_book], window_seconds=180, now=_dt(10, 6, 0)
    )
    assert ignored["book"] == {"available": False}


def test_compute_microstructure_limit_up_seal_change() -> None:
    ticks = [
        _tick(_dt(10, 5, 0), "11.00", volume=1000, limit_up="11.00"),
        _tick(_dt(10, 5, 30), "11.00", volume=2000, limit_up="11.00"),
        _tick(_dt(10, 6, 0), "11.00", volume=3000, limit_up="11.00"),
    ]
    books = [
        TempBook(ts=_dt(10, 5, 0), bids=_levels(("11.00", 4000)), asks=()),
        TempBook(ts=_dt(10, 5, 30), bids=_levels(("11.00", 6000)), asks=()),
    ]
    out = compute_microstructure(ticks=ticks, books=books, window_seconds=180, now=_dt(10, 6, 0))

    assert out["at_limit_up"] is True
    seal = out["seal"]
    assert seal is not None
    assert seal["seal_volume"] == 6000
    assert seal["seal_amount"] == 66000.0
    assert seal["seal_change_60s"] == 0.5  # 6000/4000 - 1
    assert seal["broken"] is False
    assert out["book"]["imbalance_top1"] is None  # 无卖盘
    assert out["book"]["imbalance_top5"] == 1.0
    assert out["book"]["spread_bps"] is None


def test_compute_microstructure_seal_broken_when_bid_vanishes() -> None:
    ticks = [
        _tick(_dt(10, 5, 0), "11.00", volume=1000, limit_up="11.00"),
        _tick(_dt(10, 6, 0), "11.00", volume=2000, limit_up="11.00"),
    ]
    books = [
        TempBook(ts=_dt(10, 5, 0), bids=_levels(("11.00", 4000)), asks=()),
        TempBook(ts=_dt(10, 5, 30), bids=_levels(("11.00", 0)), asks=()),
    ]
    out = compute_microstructure(ticks=ticks, books=books, window_seconds=180, now=_dt(10, 6, 0))
    seal = out["seal"]
    assert seal is not None
    assert seal["seal_volume"] == 0
    assert seal["seal_change_60s"] == -1.0
    assert seal["broken"] is True
    assert out["book"]["bid_levels"] == 0


def test_compute_microstructure_points_bounded() -> None:
    base = _dt(10, 0, 0)
    ticks = [
        _tick(base + timedelta(seconds=10 * i), "10.00", volume=1000 + i * 100) for i in range(60)
    ]
    out = compute_microstructure(ticks=ticks, window_seconds=900, now=_dt(10, 10, 0))
    assert out["available"] is True
    assert len(out["points"]) == 40
    assert out["points"][0]["ts"] == ticks[0].ts
    assert out["points"][-1]["ts"] == ticks[-1].ts


# ---------------------------------------------------------------------------
# 纯函数：市场温度打分与阶段
# ---------------------------------------------------------------------------


def test_build_market_temperature_fixed_values_all_available() -> None:
    out = build_market_temperature(
        money_effect={
            "available": True,
            "zt_count": 60,
            "dt_count": 5,
            "max_board": 6,
            "promote_rate": 0.5,
            "premium_avg": 0.01,
            "zb_rate": 0.2,
        },
        seal_quality={"available": True, "seal_ratio_avg": 0.02},
        sector_linkage={"available": True, "max_change_pct": 0.06},
    )
    assert out["available"] is True
    assert out["rule_version"] == TEMPERATURE_RULE_VERSION
    assert out["score"] == 78.6
    assert out["stage"] == "高潮"
    assert out["coverage"] == 1.0
    assert out["available_weight"] == 100
    assert out["missing_components"] == []
    assert out["score_range"] == [0.0, 100.0]
    assert out["display_only"] is True
    components = out["components"]
    assert set(components) == set(COMPONENT_WEIGHTS)
    assert components["zt_dt_balance"]["value"] == 0.9231  # 60/65
    assert components["zt_dt_balance"]["contribution"] == 18.46
    assert components["ladder_height"]["value"] == 1.0
    assert components["ladder_height"]["contribution"] == 15.0
    assert components["premium_avg"]["value"] == 0.6667
    assert components["sector_strength"]["normalized"] == 1.0
    assert all(item["formula"] for item in components.values())


def test_build_market_temperature_missing_components_are_renormalized() -> None:
    out = build_market_temperature(
        money_effect={
            "available": True,
            "zt_count": 60,
            "dt_count": 10,
            "max_board": 6,
            "promote_rate": None,
            "premium_avg": None,
            "zb_rate": None,
        },
        seal_quality={"available": True, "seal_ratio_avg": 0.03},
        sector_linkage={"available": True, "max_change_pct": 0.025},
    )
    assert out["available_weight"] == 60  # 20 + 15 + 10 + 15
    assert out["coverage"] == 0.6
    # (20*0.8571 + 15 + 10 + 15*0.5) / 60 * 100 = 82.7
    assert out["score"] == 82.7
    assert out["stage"] == "高潮"
    assert out["missing_components"] == [
        "promote_rate",
        "premium_avg",
        "break_heat_inverse",
    ]


def test_build_market_temperature_insufficient_coverage_no_score() -> None:
    out = build_market_temperature(
        money_effect={
            "available": True,
            "zt_count": 10,
            "dt_count": 10,
            "max_board": None,
            "promote_rate": None,
            "premium_avg": None,
            "zb_rate": None,
        },
        seal_quality={"available": False},
        sector_linkage={"available": False},
    )
    assert out["available"] is False
    assert out["score"] is None
    assert out["stage"] == "unknown"
    assert out["coverage"] == 0.2
    assert out["available_weight"] == 20
    assert len(out["missing_components"]) == 6


@pytest.mark.parametrize(
    ("score", "zb_rate", "zt_count", "expected"),
    [
        (19.9, 0.1, 30, "冰点"),
        (20.0, 0.1, 30, "退潮"),
        (39.9, 0.1, 30, "退潮"),
        (40.0, 0.27, 30, "修复"),
        (40.0, 0.28, 25, "分歧"),
        (40.0, 0.28, 24, "修复"),
        (61.9, 0.2, 30, "修复"),
        (62.0, 0.34, 30, "发酵"),
        (62.0, 0.35, 30, "分歧"),
        (77.9, 0.35, 30, "分歧"),
        (78.0, 0.0, 30, "高潮"),
        (None, 0.1, 30, "unknown"),
    ],
)
def test_classify_stage_thresholds(
    score: float | None, zb_rate: float, zt_count: int, expected: str
) -> None:
    stage, reason = classify_stage(score=score, coverage=0.8, zb_rate=zb_rate, zt_count=zt_count)
    assert stage == expected
    assert reason


def test_classify_stage_low_coverage_forces_unknown() -> None:
    stage, _ = classify_stage(score=90.0, coverage=0.4, zb_rate=0.1, zt_count=30)
    assert stage == "unknown"


# ---------------------------------------------------------------------------
# 纯函数：板块联动 / 时间中位 / 摘要 / 状态
# ---------------------------------------------------------------------------


def _boards() -> list[dict[str, Any]]:
    return [
        {
            "board_code": "BK0475",
            "board_name": "酿酒",
            "change_pct": "0.06",
            "zt_count": 5,
            "share": "0.10",
            "crowd": "1.2",
            "rank": 1,
            "up_count": 80,
            "down_count": 20,
            "main_net": "1000",
        },
        {
            "board_code": "BK0476",
            "board_name": "银行",
            "change_pct": "0.03",
            "zt_count": 0,
            "share": "0.20",
            "crowd": "1.0",
            "rank": 2,
            "up_count": 50,
            "down_count": 50,
            "main_net": "-500",
        },
        {
            "board_code": "BK0477",
            "board_name": "煤炭",
            "change_pct": "-0.01",
            "zt_count": 2,
            "share": "0.05",
            "crowd": "0.9",
            "rank": 3,
            "up_count": 10,
            "down_count": 90,
            "main_net": "200",
        },
    ]


def test_build_sector_linkage_fixed_values() -> None:
    out = build_sector_linkage(
        boards=_boards(),
        kind="industry",
        trade_date="2026-12-24",
        stale=False,
        data_source="sector_flow_tick",
        flow_missing_count=0,
        coverage={"total": 3, "quoted": 3, "missing": 0},
        top_n=5,
    )
    assert out["available"] is True
    assert out["board_count"] == 3
    assert out["quoted_count"] == 3
    assert out["zt_board_count"] == 2
    assert out["diffusion_ratio"] == 0.6667
    assert out["up_ratio"] == 0.4667  # 140 / 300
    assert out["main_net_positive_ratio"] == 0.6667  # 2 / 3
    assert out["max_change_pct"] == 0.06
    assert [row["board_name"] for row in out["strongest"]] == ["酿酒", "银行", "煤炭"]
    assert [row["board_name"] for row in out["hottest"]] == ["酿酒", "煤炭"]
    assert out["gaps"] == []


def test_build_sector_linkage_top_n_and_gaps() -> None:
    out = build_sector_linkage(
        boards=_boards(),
        kind="industry",
        trade_date="2026-12-24",
        stale=True,
        flow_missing_count=1,
        coverage={"total": 4, "quoted": 3, "missing": 1},
        top_n=1,
    )
    assert len(out["strongest"]) == 1
    assert len(out["hottest"]) == 1
    assert set(out["gaps"]) == {
        "sector_linkage.flow_missing",
        "sector_linkage.snapshot_missing",
        "sector_linkage.stale",
    }
    empty = build_sector_linkage(boards=[], kind="concept", trade_date=None)
    assert empty["available"] is False
    assert empty["strongest"] == []


def test_median_clock() -> None:
    assert median_clock(["09:35:00", "10:00", "2026-12-24T09:40:12", None, "bad"]) == "09:40"
    # 偶数个取两中值平均：09:30 / 09:40:00 / 09:50 / 10:00 → 09:45
    assert median_clock(["09:30", "10:00", "09:40:00", "09:50"]) == "09:45"
    assert median_clock([]) is None
    assert median_clock([None, ""]) is None


def test_temperature_payload_status_semantics() -> None:
    requested = ("money_effect", "seal_quality", "sector_linkage", "turnover")
    all_ok = {name: True for name in requested}
    assert temperature_payload_status(requested=requested, available=all_ok, stale=False) == (
        "ok",
        [],
    )
    assert temperature_payload_status(requested=requested, available=all_ok, stale=True) == (
        "stale",
        [],
    )
    partial = dict(all_ok, sector_linkage=False)
    assert temperature_payload_status(requested=requested, available=partial, stale=True) == (
        "partial",
        ["sector_linkage"],
    )
    none = {name: False for name in requested}
    status, missing = temperature_payload_status(requested=requested, available=none, stale=False)
    assert status == "not_available"
    assert missing == list(requested)


def test_render_summaries_are_bounded_and_use_dash_for_missing() -> None:
    overview = {
        "trade_date": "2026-12-24",
        "temperature": {"score": None, "stage": "unknown"},
        "money_effect": {"available": False, "reason": "无三池数据"},
        "seal_quality": {"available": False},
        "sector_linkage": {"available": False},
        "turnover": {"available": False},
        "gaps": ["money_effect.unavailable", "turnover.capture_unavailable"],
    }
    text = render_market_summary(overview, max_chars=800)
    assert len(text) <= 800
    assert "温度 —/100 unknown" in text
    assert "赚钱效应：不可用（无三池数据）" in text
    assert "封板：不可用" in text
    assert "板块：不可用" in text
    assert "成交额：不可用" in text
    assert "缺口：money_effect.unavailable、turnover.capture_unavailable" in text
    assert "0/100" not in text
    assert len(render_market_summary(overview, max_chars=30)) == 30
    assert render_market_summary(overview, max_chars=30).endswith("…")

    stock = {"code": "600519", "microstructure": {"available": False}}
    stock_text = render_stock_summary(stock, max_chars=400)
    assert "微观结构不可用" in stock_text
    assert len(render_stock_summary(stock, max_chars=12)) == 12
    assert render_stock_summary(stock, max_chars=12).endswith("…")

    sector = {"sector_code": "BK0475", "sector_temperature": {"available": False}}
    sector_text = render_sector_summary(sector, max_chars=400)
    assert "板块特征不可用" in sector_text
    assert len(render_sector_summary(sector, max_chars=10)) == 10


# ---------------------------------------------------------------------------
# 用例：个股微观结构（ring 优先 / DB 回退 / 缺口 / 非交易时段）
# ---------------------------------------------------------------------------


class _FakeRepo:
    def __init__(
        self,
        *,
        ticks: list[dict[str, Any]] | None = None,
        books: list[dict[str, Any]] | None = None,
        name: str | None = "贵州茅台",
        capture: datetime | None = None,
        prev_capture: datetime | None = None,
        turnover: tuple[Decimal, int] | None = None,
        prev_turnover: tuple[Decimal, int] | None = None,
        meta: dict[str, Any] | None = None,
        members: list[str] | None = None,
        limit_counts: dict[str, int] | None = None,
    ) -> None:
        self.ticks = list(ticks or [])
        self.books = list(books or [])
        self.name = name
        self.capture = capture
        self.prev_capture = prev_capture
        self.turnover = turnover
        self.prev_turnover = prev_turnover
        self.meta = meta
        self.members = list(members or [])
        self.limit_counts = dict(limit_counts or {})
        self.tick_calls: list[dict[str, Any]] = []
        self.book_calls: list[dict[str, Any]] = []
        self.name_calls: list[str] = []
        self.prev_capture_calls: list[dict[str, Any]] = []
        self.forbid_market_queries = False

    async def recent_quote_ticks(
        self, code: str, *, since: datetime, until: datetime | None = None, limit: int = 600
    ) -> list[dict[str, Any]]:
        if self.forbid_market_queries:
            raise AssertionError("ring 有数据时不应回退 DB tick")
        self.tick_calls.append({"code": code, "since": since, "until": until, "limit": limit})
        return list(self.ticks)

    async def recent_quote_books(
        self, code: str, *, since: datetime, until: datetime | None = None, limit: int = 120
    ) -> list[dict[str, Any]]:
        if self.forbid_market_queries:
            raise AssertionError("ring 有数据时不应回退 DB book")
        self.book_calls.append({"code": code, "since": since, "until": until, "limit": limit})
        return list(self.books)

    async def stock_name(self, code: str) -> str | None:
        self.name_calls.append(code)
        return self.name

    async def latest_sector_flow_capture(self, *, trade_date: date) -> datetime | None:
        return self.capture

    async def sector_flow_capture_at_or_before(
        self, *, trade_date: date, at_or_before: datetime
    ) -> datetime | None:
        self.prev_capture_calls.append({"trade_date": trade_date, "at_or_before": at_or_before})
        return self.prev_capture

    async def sector_flow_tick_turnover(
        self, *, captured_at: datetime
    ) -> tuple[Decimal | None, int]:
        if self.prev_capture is not None and captured_at == self.prev_capture:
            return self.prev_turnover or (None, 0)
        return self.turnover or (None, 0)

    async def sector_meta_row(self, board_code: str) -> dict[str, Any] | None:
        return self.meta

    async def sector_member_codes(self, board_code: str, *, limit: int = 5000) -> list[str]:
        return list(self.members)

    async def sector_limit_up_counts(self, codes: list[str], day: date) -> dict[str, int]:
        return dict(self.limit_counts)


class _FakeRelativeStrength:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, code: str, **kwargs: Any) -> ToolResult:
        self.calls.append((code, kwargs))
        return self.result


def _db_tick_rows(
    day: date = DAY, *, prices: tuple[str, ...] = ("10.00", "10.05", "10.10", "10.15", "10.20")
) -> list[dict[str, Any]]:
    base = datetime(day.year, day.month, day.day, 10, 4, 0, tzinfo=CST)
    rows: list[dict[str, Any]] = []
    volume = 0
    for index, price in enumerate(prices):
        volume += 1000 * (index + 1)
        rows.append(
            {
                "ts": base + timedelta(seconds=30 * index),
                "price": Decimal(price),
                "change_pct": Decimal("0.02"),
                "volume": volume,
                "amount": Decimal("10.00") * Decimal(volume),
            }
        )
    return rows


async def test_stock_temperature_db_fallback_fixed_values() -> None:
    moment = _dt(10, 6, 0)
    repo = _FakeRepo(
        ticks=_db_tick_rows(),
        books=[
            {
                "ts": _dt(10, 5, 30),
                "bids": [("10.19", 500), ("10.18", 300)],
                "asks": [("10.21", 100), ("10.22", 100)],
            }
        ],
    )
    service = GetStockTemperature(repo_scope=_repo_scope(repo))

    result = await service.execute("600519", now=moment)

    assert result.ok is True
    assert result.as_of == moment
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["code"] == "600519"
    assert fact["name"] == "贵州茅台"
    assert fact["status"] == "ok"
    assert fact["trade_date"] == "2026-12-24"
    assert fact["rule_version"] == TEMPERATURE_RULE_VERSION
    assert fact["display_only"] is True
    assert fact["source"] == {
        "ticks": "quote_tick_db",
        "books": "quote_book_db",
        "ring_enabled": False,
        "window_seconds": 180,
        "db_lookback_seconds": 1800,
    }
    assert fact["context"]["is_trading_day"] is True
    assert fact["context"]["is_continuous_trading"] is True
    assert fact["relative_strength"] is None

    micro = fact["microstructure"]
    assert micro["available"] is True
    assert micro["samples"] == 5
    assert micro["price"] == 10.2
    assert micro["ret_30s"] == 0.0049  # 10.20/10.15-1
    assert micro["ret_60s"] == 0.0099  # 10.20/10.10-1
    assert micro["vwap"] == 10.0
    assert micro["vwap_deviation"] == 0.02
    assert micro["at_limit_up"] is None  # DB 回退无涨停价，不编造
    assert micro["stale"] is False
    book = micro["book"]
    assert book["available"] is True
    assert book["spread_bps"] == 19.61  # (10.21-10.19)/10.20*10000
    assert book["imbalance_top1"] == 0.6667  # (500-100)/600
    assert book["imbalance_top5"] == 0.6  # (800-200)/1000
    assert book["age_seconds"] == 30.0
    assert book["stale"] is False
    assert len(micro["points"]) == 5
    assert GAP_LIMIT_PRICE_UNAVAILABLE in fact["gaps"]
    assert GAP_LARGE_ORDER_UNAVAILABLE in fact["gaps"]

    assert len(repo.tick_calls) == 1
    assert repo.tick_calls[0]["code"] == "600519"
    assert repo.tick_calls[0]["since"] == moment - timedelta(seconds=1800)
    assert repo.tick_calls[0]["until"] == moment
    assert len(repo.book_calls) == 1
    assert repo.name_calls == ["600519"]

    summary = fact["summary"]
    assert isinstance(summary, str)
    assert len(summary) <= 400
    assert "600519 10.2" in summary
    assert "均价偏离 +2.00%" in summary
    assert "30s +0.49% 60s +0.99%" in summary


async def test_stock_temperature_include_flags_and_relative_strength() -> None:
    moment = _dt(10, 6, 0)
    repo = _FakeRepo(ticks=_db_tick_rows())
    rs_fact = {
        "rs": 0.05,
        "rs_percentile": 0.9,
        "rank": 3,
        "population": 100,
        "window": 20,
        "benchmark": "hs300",
        "benchmark_label": "沪深300",
        "stock_return": 0.10,
        "benchmark_return": 0.05,
        "trade_date": "2026-12-24",
        "anchor_date": "2026-11-26",
        "stale": False,
        "realtime": False,
    }
    rs = _FakeRelativeStrength(
        ToolResult.ok_result(rs_fact, evidence="relative_strength", as_of=moment)
    )
    service = GetStockTemperature(repo_scope=_repo_scope(repo), relative_strength=rs)

    result = await service.execute("sh600519", window_seconds=60, include_points=False, now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["code"] == "600519"
    assert fact["microstructure"]["points"] == []
    assert fact["source"]["window_seconds"] == 60
    assert fact["source"]["db_lookback_seconds"] == 1800
    assert repo.tick_calls[0]["since"] == moment - timedelta(seconds=1800)
    assert fact["relative_strength"] == {
        "available": True,
        "rs": 0.05,
        "rs_percentile": 0.9,
        "rank": 3,
        "population": 100,
        "window": 20,
        "benchmark": "hs300",
        "benchmark_label": "沪深300",
        "stock_return": 0.10,
        "benchmark_return": 0.05,
        "trade_date": "2026-12-24",
        "anchor_date": "2026-11-26",
        "stale": False,
        "realtime": False,
    }
    assert rs.calls == [("600519", {})]

    # 关掉相对强度：不调用 RS 用例；窗口 900 → db lookback = 2700
    rs2 = _FakeRelativeStrength(ToolResult.missing("should.not.be.called"))
    service2 = GetStockTemperature(repo_scope=_repo_scope(repo), relative_strength=rs2)
    result2 = await service2.execute(
        "600519",
        window_seconds=900,
        include_relative_strength=False,
        now=moment,
    )
    fact2 = result2.fact
    assert isinstance(fact2, dict)
    assert fact2["relative_strength"] is None
    assert rs2.calls == []
    assert fact2["source"]["db_lookback_seconds"] == 2700


async def test_stock_temperature_window_validation() -> None:
    repo = _FakeRepo()
    service = GetStockTemperature(repo_scope=_repo_scope(repo))
    with pytest.raises(InvalidArgument):
        await service.execute("600519", window_seconds=29)
    with pytest.raises(InvalidArgument):
        await service.execute("600519", window_seconds=901)
    with pytest.raises(InvalidArgument):
        await service.execute("not-a-code")


async def test_stock_temperature_ring_priority_and_book() -> None:
    ring = QuoteStreamRing()
    t1, t2, t3 = _dt(10, 5, 0), _dt(10, 5, 30), _dt(10, 6, 0)

    def _stream_tick(ts: datetime, price: str, volume: int) -> StreamTick:
        return StreamTick(
            code="600519",
            price=Decimal(price),
            change_pct=Decimal("0.03"),
            volume=volume,
            amount=Decimal(volume) * Decimal("10.00"),
            open=None,
            high=None,
            low=None,
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=ts,
        )

    # 一拍一个 code 只有一条 tick（tick_map 按 code 去重），三拍分三帧追加
    ring.append_frame(
        QuoteStreamFrame(
            seq=1,
            trade_date=DAY,
            ts=t1,
            as_of=t1,
            source="tencent",
            ticks=(_stream_tick(t1, "10.20", 1000),),
        )
    )
    ring.append_frame(
        QuoteStreamFrame(
            seq=2,
            trade_date=DAY,
            ts=t2,
            as_of=t2,
            source="tencent",
            ticks=(_stream_tick(t2, "10.25", 2000),),
            books=(
                StreamBook(
                    code="600519",
                    bids=(DepthLevel(price=Decimal("10.29"), qty=5000),),
                    asks=(DepthLevel(price=Decimal("10.31"), qty=1000),),
                    as_of=t2,
                ),
            ),
        )
    )
    ring.append_frame(
        QuoteStreamFrame(
            seq=3,
            trade_date=DAY,
            ts=t3,
            as_of=t3,
            source="tencent",
            ticks=(_stream_tick(t3, "10.30", 3000),),
        )
    )

    moment = _dt(10, 6, 30)  # 最后一拍 30s 前，仍未 stale
    repo = _FakeRepo(name="贵州茅台")
    repo.forbid_market_queries = True
    service = GetStockTemperature(repo_scope=_repo_scope(repo), ring=lambda: ring)

    result = await service.execute("600519", now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "ok"
    assert fact["source"]["ticks"] == "quote_stream_ring"
    assert fact["source"]["books"] == "quote_stream_ring"
    assert fact["source"]["ring_enabled"] is True
    micro = fact["microstructure"]
    assert micro["available"] is True
    assert micro["samples"] == 3
    assert micro["price"] == 10.3
    assert micro["vwap"] == 10.0
    assert micro["vwap_deviation"] == 0.03
    assert micro["at_limit_up"] is False  # 10.30 < 11.00
    assert micro["seal"] is None
    assert micro["data_age_seconds"] == 30.0
    assert micro["stale"] is False
    book = micro["book"]
    assert book["available"] is True
    assert book["spread_bps"] == 19.42  # (10.31-10.29)/10.30*10000 = 19.417… → 19.42
    assert book["imbalance_top1"] == 0.6667
    assert book["imbalance_top5"] == 0.6667
    assert GAP_BOOK_UNAVAILABLE not in fact["gaps"]
    assert result.as_of == t3
    assert repo.name_calls == ["600519"]


async def test_stock_temperature_unavailable_and_stale_status() -> None:
    moment = _dt(10, 6, 0)
    empty_repo = _FakeRepo(ticks=[], books=[], name=None)
    service = GetStockTemperature(repo_scope=_repo_scope(empty_repo))
    result = await service.execute("600519", now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "not_available"
    assert result.ok is True
    assert fact["microstructure"]["available"] is False
    assert fact["gaps"] == [GAP_NO_SAMPLES]
    assert fact["summary"] == "600519 微观结构不可用（窗口内无行情样本）"
    assert result.as_of == moment

    # 只有 1 拍且已在 120s 前：仍可用但标记 stale
    stale_repo = _FakeRepo(
        ticks=[
            {
                "ts": _dt(10, 4, 0),
                "price": Decimal("10.00"),
                "change_pct": Decimal("0.01"),
                "volume": 1000,
                "amount": Decimal(10000),
            }
        ],
        books=[],
        name="贵州茅台",
    )
    service2 = GetStockTemperature(repo_scope=_repo_scope(stale_repo))
    result2 = await service2.execute("600519", now=moment)
    fact2 = result2.fact
    assert isinstance(fact2, dict)
    assert fact2["status"] == "stale"
    micro = fact2["microstructure"]
    assert micro["available"] is True
    assert micro["samples"] == 1
    assert micro["stale"] is True
    assert micro["data_age_seconds"] == 120.0
    assert "数据已过期" in fact2["summary"]


async def test_stock_temperature_non_trading_context() -> None:
    lunch_moment = _dt(12, 0, 0)
    repo = _FakeRepo(
        ticks=[
            {
                "ts": _dt(11, 59, 30),
                "price": Decimal("10.00"),
                "change_pct": None,
                "volume": 1000,
                "amount": Decimal(10000),
            },
            {
                "ts": lunch_moment,
                "price": Decimal("10.10"),
                "change_pct": None,
                "volume": 2000,
                "amount": Decimal(20000),
            },
        ]
    )
    service = GetStockTemperature(repo_scope=_repo_scope(repo))
    result = await service.execute("600519", now=lunch_moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "ok"
    assert fact["context"]["is_trading_day"] is True
    assert fact["context"]["is_continuous_trading"] is False

    weekend_moment = _dt(10, 0, 30, day=WEEKEND)
    weekend_repo = _FakeRepo(
        ticks=[
            {
                "ts": _dt(10, 0, 0, day=WEEKEND),
                "price": Decimal("10.00"),
                "change_pct": None,
                "volume": 1000,
                "amount": Decimal(10000),
            },
            {
                "ts": weekend_moment,
                "price": Decimal("10.10"),
                "change_pct": None,
                "volume": 2000,
                "amount": Decimal(20000),
            },
        ]
    )
    service2 = GetStockTemperature(repo_scope=_repo_scope(weekend_repo))
    result2 = await service2.execute("600519", now=weekend_moment)
    fact2 = result2.fact
    assert isinstance(fact2, dict)
    assert fact2["trade_date"] == "2026-12-26"
    assert fact2["context"]["is_trading_day"] is False


# ---------------------------------------------------------------------------
# 用例：市场温度概览
# ---------------------------------------------------------------------------


class _FakeEmotion:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls: list[datetime | None] = []

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        self.calls.append(now)
        return self.result


class _FakeZtPool:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls: list[datetime | None] = []

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        self.calls.append(now)
        return self.result


class _FakeSealDay:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls = 0

    async def execute(self) -> ToolResult:
        self.calls += 1
        return self.result


class _FakeSectorBoard:
    def __init__(self, results: dict[str, ToolResult]) -> None:
        self.results = results
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self, *, kind: str = "industry", sort: str = "share", now: datetime | None = None
    ) -> ToolResult:
        self.calls.append({"kind": kind, "sort": sort, "now": now})
        return self.results.get(
            kind,
            ToolResult.missing(f"sector_board.{kind}_unavailable", as_of=now),
        )


CAPTURED = _dt(10, 5, 30)
PREV_CAPTURED = _dt(10, 5, 0, day=date(2026, 12, 23))


def _emotion_overview_fact() -> dict[str, Any]:
    stocks = [
        {
            "code": f"60000{i}",
            "name": f"样本{i}",
            "price": "10.00",
            "change_pct": "0.10",
            "seal_ratio": "0.02",
            "first_limit_time": "09:35:00",
        }
        for i in range(4)
    ]
    return {
        "trade_date": "2026-12-24",
        "zt_count": 60,
        "zb_count": 12,
        "dt_count": 5,
        "max_board": 6,
        "zb_rate": "0.2",
        "promote_rate": "0.5",
        "premium_avg": "0.01",
        "sentiment": "高潮",
        "metrics": {"height": 6},
        "weather": [],
        "warnings": [],
        "ladder": [{"days": 1, "label": "首板", "count": 40, "stocks": stocks}],
    }


def _seal_day_fact() -> dict[str, Any]:
    return {
        "trade_date": "2026-12-24",
        "slots": [
            {
                "slot": "10:00",
                "count": 30,
                "seal_amount": "1000000",
                "avg_seal_ratio": "0.02",
                "late": False,
            }
        ],
        "top": [
            {
                "code": "600001",
                "name": "样本0",
                "seal_amount": "3000000",
                "seal_ratio": "0.02",
                "board_count": 3,
            }
        ],
    }


def _zt_pool_fact() -> dict[str, Any]:
    return {
        "trade_date": "2026-12-24",
        "is_final": False,
        "count": 3,
        "notes": [],
        "stocks": [
            {
                "code": "600001",
                "seal_ratio": "0.03",
                "seal_amount": "3000000",
                "amount": "100000000",
                "break_count": 0,
                "first_limit_time": "09:35:00",
            },
            {
                "code": "600002",
                "seal_ratio": "0.01",
                "seal_amount": "1000000",
                "amount": "50000000",
                "break_count": 2,
                "first_limit_time": "10:01:00",
            },
            {
                "code": "600003",
                "seal_ratio": "0.02",
                "seal_amount": "2000000",
                "amount": "0",
                "break_count": 0,
                "first_limit_time": None,
            },
        ],
    }


def _industry_boards() -> list[dict[str, Any]]:
    return [
        {
            "board_code": "BK0475",
            "board_name": "酿酒",
            "change_pct": "0.04",
            "zt_count": 2,
            "share": "0.1",
            "crowd": "1.2",
            "rank": 1,
            "up_count": 30,
            "down_count": 10,
            "main_net": "1000",
        },
        {
            "board_code": "BK0476",
            "board_name": "银行",
            "change_pct": "0.01",
            "zt_count": 0,
            "share": "0.2",
            "crowd": "1.0",
            "rank": 2,
            "up_count": 10,
            "down_count": 20,
            "main_net": "-100",
        },
    ]


def _concept_boards() -> list[dict[str, Any]]:
    return [
        {
            "board_code": "BK9999",
            "board_name": "AI",
            "change_pct": "0.06",
            "zt_count": 5,
            "share": "0.05",
            "crowd": "1.5",
            "rank": 1,
            "up_count": 40,
            "down_count": 10,
            "main_net": "500",
        }
    ]


def _board_result(
    kind: str, boards: list[dict[str, Any]], *, stale: bool = False, trade_date: str = "2026-12-24"
) -> ToolResult:
    return ToolResult.ok_result(
        {
            "kind": kind,
            "trade_date": trade_date,
            "stale": stale,
            "boards": boards,
            "flow_missing_count": 0,
            "coverage": {"total": len(boards), "quoted": len(boards), "missing": 0},
            "data_source": "sector_flow_tick",
            "source": "local",
            "captured_at": CAPTURED,
        },
        evidence="sector board",
        as_of=CAPTURED,
    )


def _overview_service(
    *,
    emotion: ToolResult | None = None,
    zt_pool: ToolResult | None = None,
    seal_day: ToolResult | None = None,
    boards: dict[str, ToolResult] | None = None,
    repo: _FakeRepo | None = None,
    summary_max_chars: int = 800,
) -> tuple[GetMarketTemperature, dict[str, Any]]:
    moment = _dt(10, 6, 0)
    emotion = emotion or ToolResult.ok_result(
        _emotion_overview_fact(), evidence="emotion", as_of=moment
    )
    zt_pool = zt_pool or ToolResult.ok_result(_zt_pool_fact(), evidence="zt_pool", as_of=moment)
    seal_day = seal_day or ToolResult.ok_result(_seal_day_fact(), evidence="seal_day", as_of=moment)
    boards = boards or {
        "industry": _board_result("industry", _industry_boards()),
        "concept": _board_result("concept", _concept_boards()),
    }
    repo = repo or _FakeRepo(
        capture=CAPTURED,
        prev_capture=PREV_CAPTURED,
        turnover=(Decimal(50000000000), 4000),
        prev_turnover=(Decimal(40000000000), 3900),
    )
    fakes = {
        "emotion": _FakeEmotion(emotion),
        "zt_pool": _FakeZtPool(zt_pool),
        "seal_day": _FakeSealDay(seal_day),
        "sector_board": _FakeSectorBoard(boards),
        "repo": repo,
    }
    service = GetMarketTemperature(
        emotion=fakes["emotion"],
        zt_pool=fakes["zt_pool"],
        seal_day=fakes["seal_day"],
        sector_board=fakes["sector_board"],
        repo_scope=_repo_scope(repo),
        clock=lambda: moment,
        summary_max_chars=summary_max_chars,
    )
    return service, fakes


async def test_overview_ok_fixed_values() -> None:
    moment = _dt(10, 6, 0)
    service, fakes = _overview_service()

    result = await service.execute(now=moment)

    assert result.ok is True
    assert result.as_of == moment
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "ok"
    assert fact["rule_version"] == TEMPERATURE_RULE_VERSION
    assert fact["display_only"] is True
    assert fact["unavailable_sections"] == []
    assert fact["gaps"] == []
    assert fact["trade_date"] == "2026-12-24"
    assert fact["context"]["is_trading_day"] is True
    assert fact["context"]["is_continuous_trading"] is True
    assert fact["limits"] == {
        "ladder_stocks_per_level": 3,
        "hottest_boards": 5,
        "summary_max_chars": 800,
    }

    # 温度分与阶段
    temperature = fact["temperature"]
    assert temperature["available"] is True
    assert temperature["score"] == 78.6
    assert temperature["stage"] == "高潮"
    assert temperature["coverage"] == 1.0
    assert temperature["missing_components"] == []

    # 赚钱效应（梯队每档只留前 3 只）
    money = fact["money_effect"]
    assert money["available"] is True
    assert money["zt_count"] == 60
    assert money["zb_count"] == 12
    assert money["dt_count"] == 5
    assert money["max_board"] == 6
    assert money["zb_rate"] == 0.2
    assert money["promote_rate"] == 0.5
    assert money["premium_avg"] == 0.01
    assert len(money["ladder"]) == 1
    assert len(money["ladder"][0]["stocks"]) == 3

    # 封板质量
    seal = fact["seal_quality"]
    assert seal["available"] is True
    assert seal["sample_count"] == 3
    assert seal["seal_ratio_avg"] == 0.02
    assert seal["seal_to_amount_avg"] == 0.025
    assert seal["opened_count"] == 1
    assert seal["opened_ratio"] == 0.3333
    assert seal["first_seal_median"] == "09:48"
    assert seal["coverage"] == {"total": 3, "seal_ratio_quoted": 3, "amount_quoted": 2}
    assert seal["is_final"] is False
    assert seal["snapshot"]["slot"] == "10:00"
    assert seal["snapshot"]["stale"] is False
    assert len(seal["snapshot"]["top"]) == 1

    # 板块联动
    linkage = fact["sector_linkage"]
    assert linkage["available"] is True
    assert linkage["board_count"] == 3
    assert linkage["quoted_count"] == 3
    assert linkage["zt_board_count"] == 2
    assert linkage["diffusion_ratio"] == 0.6667
    assert linkage["max_change_pct"] == 0.06
    assert [row["board_name"] for row in linkage["strongest"]] == ["AI", "酿酒", "银行"]
    assert [row["board_name"] for row in linkage["hottest"]] == ["AI", "酿酒"]
    assert linkage["stale"] is False
    assert set(linkage["by_kind"]) == {"industry", "concept"}
    assert fakes["sector_board"].calls == [
        {"kind": "industry", "sort": "change", "now": moment},
        {"kind": "concept", "sort": "change", "now": moment},
    ]

    # 成交额变化（今日拍 vs 昨日同时刻拍）
    turnover = fact["turnover"]
    assert turnover["available"] is True
    assert turnover["amount"] == 50000000000.0
    assert turnover["code_count"] == 4000
    assert turnover["prev_amount"] == 40000000000.0
    assert turnover["amount_change_ratio"] == 0.25
    assert turnover["age_seconds"] == 30.0
    assert turnover["stale"] is False
    assert turnover["captured_at_text"] == "10:05"
    assert turnover["prev_trade_date"] == "2026-12-23"
    assert turnover["gaps"] == []
    assert fakes["repo"].prev_capture_calls == [
        {
            "trade_date": date(2026, 12, 23),
            "at_or_before": datetime(2026, 12, 23, 10, 5, 30, tzinfo=CST),
        }
    ]

    # 摘要 ≤ 800 字符且关键字段成行
    summary = fact["summary"]
    assert isinstance(summary, str)
    assert 0 < len(summary) <= 800
    assert "温度 78.6/100 高潮（2026-12-24）" in summary
    assert "赚钱效应：涨停 60 / 炸板 12（炸板率 20.0%）/ 跌停 5；最高 6 板；晋级率 50.0%" in summary
    assert "昨日涨停溢价 +1.00%" in summary
    assert "首封中位 09:48" in summary
    assert "快照 10:00" in summary
    assert "板块：涨停板块 2/3；最强 AI +6.00%；龙头方向 AI（5 涨停）" in summary
    assert "成交额：500.0亿；较昨日同期 +25.00%（拍于 10:05）" in summary
    assert "缺口" not in summary


async def test_overview_summary_respects_max_chars() -> None:
    service, _ = _overview_service(summary_max_chars=40)
    result = await service.execute(now=_dt(10, 6, 0))
    fact = result.fact
    assert isinstance(fact, dict)
    summary = fact["summary"]
    assert len(summary) == 40
    assert summary.endswith("…")
    assert fact["limits"]["summary_max_chars"] == 40


async def test_overview_all_unavailable_reports_gaps_not_fabricated_zeros() -> None:
    moment = _dt(10, 6, 0)
    missing = ToolResult.missing("无数据", evidence="e", as_of=moment)
    repo = _FakeRepo(capture=None)
    service, _ = _overview_service(
        emotion=missing,
        zt_pool=missing,
        seal_day=missing,
        boards={
            "industry": ToolResult.missing("sector_board.empty", as_of=moment),
            "concept": ToolResult.missing("sector_board.empty", as_of=moment),
        },
        repo=repo,
    )

    result = await service.execute(now=moment)

    assert result.ok is True
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "not_available"
    assert fact["unavailable_sections"] == [
        "money_effect",
        "seal_quality",
        "sector_linkage",
        "turnover",
    ]
    temperature = fact["temperature"]
    assert temperature["available"] is False
    assert temperature["score"] is None
    assert temperature["stage"] == "unknown"
    assert len(temperature["missing_components"]) == 7

    # 不编造 0：不可用分块里没有 zt_count 之类的数值字段被填成 0
    money = fact["money_effect"]
    assert money["available"] is False
    assert "zt_count" not in money
    assert money["gaps"] == ["money_effect.unavailable"]
    seal = fact["seal_quality"]
    assert seal["available"] is False
    assert seal["snapshot"] is None
    assert seal["sample_count"] == 0
    assert seal["seal_ratio_avg"] is None
    assert "seal_quality.zt_pool_unavailable" in seal["gaps"]
    assert "seal_quality.snapshot_unavailable" in seal["gaps"]
    linkage = fact["sector_linkage"]
    assert linkage["available"] is False
    assert linkage["strongest"] == []
    assert linkage["hottest"] == []
    assert fact["turnover"]["available"] is False
    assert fact["turnover"]["reason"] == "turnover.no_capture"

    gaps = set(fact["gaps"])
    assert {
        "money_effect.unavailable",
        "seal_quality.zt_pool_unavailable",
        "seal_quality.snapshot_unavailable",
        "sector_linkage.industry_unavailable",
        "sector_linkage.concept_unavailable",
        "turnover.capture_unavailable",
    } <= gaps
    summary = fact["summary"]
    assert "温度 —/100 unknown" in summary
    assert "赚钱效应：不可用" in summary
    assert "封板：不可用" in summary
    assert "板块：不可用" in summary
    assert "成交额：不可用" in summary
    assert "缺口：" in summary


async def test_overview_partial_missing_section_still_scores_with_coverage() -> None:
    moment = _dt(10, 6, 0)
    service, _ = _overview_service(
        boards={
            "industry": ToolResult.missing("sector_board.empty", as_of=moment),
            "concept": ToolResult.missing("sector_board.empty", as_of=moment),
        }
    )
    result = await service.execute(now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "partial"
    assert fact["unavailable_sections"] == ["sector_linkage"]
    temperature = fact["temperature"]
    assert temperature["available"] is True
    assert temperature["coverage"] == 0.85
    assert temperature["score"] == 74.9
    assert temperature["stage"] == "发酵"
    assert "sector_strength" in temperature["missing_components"]
    assert "sector_linkage.industry_unavailable" in fact["gaps"]
    assert "板块：不可用" in fact["summary"]


async def test_overview_stale_turnover_marks_status_stale() -> None:
    moment = _dt(10, 6, 0)
    old_capture = moment - timedelta(minutes=10)
    repo = _FakeRepo(
        capture=old_capture,
        prev_capture=PREV_CAPTURED,
        turnover=(Decimal(50000000000), 4000),
        prev_turnover=(Decimal(40000000000), 3900),
    )
    service, _ = _overview_service(repo=repo)
    result = await service.execute(now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "stale"
    assert fact["turnover"]["stale"] is True
    assert fact["turnover"]["age_seconds"] == 600.0
    assert "turnover.stale" in fact["gaps"]
    # 陈旧不改变温度分（只是贴标签），缺口会进摘要
    assert fact["temperature"]["score"] == 78.6
    assert "缺口：" in fact["summary"]


async def test_overview_turnover_missing_prev_capture_no_fabricated_change() -> None:
    moment = _dt(10, 6, 0)
    repo = _FakeRepo(
        capture=CAPTURED,
        prev_capture=None,
        turnover=(Decimal(50000000000), 4000),
    )
    service, _ = _overview_service(repo=repo)
    result = await service.execute(now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    turnover = fact["turnover"]
    assert turnover["available"] is True
    assert turnover["amount_change_ratio"] is None
    assert turnover["prev_amount"] is None
    assert "turnover.prev_capture_unavailable" in turnover["gaps"]
    assert "较昨日同期 —" in fact["summary"]


async def test_overview_handles_exceptions_as_gaps() -> None:
    moment = _dt(10, 6, 0)

    class _BoomEmotion:
        async def execute(self, *, now: datetime | None = None) -> ToolResult:
            raise RuntimeError("boom")

    class _BoomBoard:
        async def execute(self, **kwargs: Any) -> ToolResult:
            raise RuntimeError("boom")

    repo = _FakeRepo(capture=None)
    service = GetMarketTemperature(
        emotion=_BoomEmotion(),  # type: ignore[arg-type]
        zt_pool=_FakeZtPool(ToolResult.missing("x")),
        seal_day=_FakeSealDay(ToolResult.missing("x")),
        sector_board=_BoomBoard(),  # type: ignore[arg-type]
        repo_scope=_repo_scope(repo),
        clock=lambda: moment,
    )
    result = await service.execute(now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "not_available"
    assert fact["money_effect"]["available"] is False
    assert "money_effect.unavailable" in fact["gaps"]
    assert "sector_linkage.industry_unavailable" in fact["gaps"]
    assert "sector_linkage.concept_unavailable" in fact["gaps"]


# ---------------------------------------------------------------------------
# 用例：板块温度
# ---------------------------------------------------------------------------


def _emotion_sector_fact(*, trade_date: str = "2026-12-24") -> dict[str, Any]:
    return {
        "trade_date": trade_date,
        "ladder": [
            {
                "days": 3,
                "label": "3板",
                "count": 2,
                "stocks": [
                    {
                        "code": "600519",
                        "name": "贵州茅台",
                        "price": "11.00",
                        "change_pct": "0.10",
                        "seal_ratio": "0.02",
                        "first_limit_time": "09:35:00",
                    },
                    {
                        "code": "000001",
                        "name": "平安银行",
                        "price": "12.00",
                        "change_pct": "0.10",
                        "seal_ratio": "0.05",
                        "first_limit_time": "09:31:00",
                    },
                ],
            },
            {
                "days": 2,
                "label": "2板",
                "count": 1,
                "stocks": [
                    {
                        "code": "000002",
                        "name": "万科A",
                        "price": "8.00",
                        "change_pct": "0.10",
                        "seal_ratio": "0.03",
                        "first_limit_time": "10:00:00",
                    }
                ],
            },
            {
                "days": 1,
                "label": "首板",
                "count": 1,
                "stocks": [
                    {
                        "code": "600000",
                        "name": "浦发银行",
                        "price": "9.50",
                        "change_pct": "0.10",
                        "seal_ratio": "0.01",
                        "first_limit_time": "10:15:00",
                    }
                ],
            },
        ],
    }


def _sector_boards(*, stale: bool = False, with_target: bool = True) -> list[dict[str, Any]]:
    boards = [
        {
            "board_code": "BK0476",
            "board_name": "银行",
            "change_pct": "0.02",
            "zt_count": 0,
            "share": "0.2",
            "crowd": "1.0",
            "rank": 2,
            "rank_pct": 2.0 / 3,
            "up_count": 20,
            "down_count": 30,
            "main_net": "-100",
            "flow_missing": False,
            "snapshot_missing": False,
        },
        {
            "board_code": "BK0477",
            "board_name": "煤炭",
            "change_pct": "-0.01",
            "zt_count": 0,
            "share": "0.05",
            "crowd": "0.9",
            "rank": 3,
            "rank_pct": 1.0 / 3,
            "up_count": 5,
            "down_count": 45,
            "main_net": "200",
            "flow_missing": False,
            "snapshot_missing": False,
        },
    ]
    if with_target:
        boards.insert(
            0,
            {
                "board_code": "BK0475",
                "board_name": "酿酒行业",
                "change_pct": "0.04",
                "zt_count": 2,
                "share": "0.1",
                "crowd": "1.2",
                "rank": 1,
                "rank_pct": 1.0,
                "up_count": 30,
                "down_count": 10,
                "main_net": "1000",
                "flow_missing": False,
                "snapshot_missing": False,
            },
        )
    return boards


def _sector_service(
    *,
    repo: _FakeRepo | None = None,
    emotion_fact: dict[str, Any] | None = None,
    boards_result: ToolResult | None = None,
) -> tuple[GetSectorTemperature, _FakeEmotion, _FakeSectorBoard]:
    moment = _dt(10, 6, 0)
    repo = repo or _FakeRepo(
        meta={"board_code": "BK0475", "board_name": "酿酒行业", "kind": "industry"},
        members=["600519", "000002", "600000"],
        limit_counts={"BK0475": 2},
    )
    emotion = _FakeEmotion(
        ToolResult.ok_result(
            emotion_fact or _emotion_sector_fact(), evidence="emotion", as_of=moment
        )
    )
    boards_result = boards_result or _board_result("industry", _sector_boards())
    board = _FakeSectorBoard({"industry": boards_result, "concept": boards_result})
    service = GetSectorTemperature(
        repo_scope=_repo_scope(repo),
        emotion=emotion,  # type: ignore[arg-type]
        sector_board=board,  # type: ignore[arg-type]
        clock=lambda: moment,
    )
    return service, emotion, board


async def test_sector_temperature_fixed_values() -> None:
    moment = _dt(10, 6, 0)
    service, emotion, board_fake = _sector_service()

    result = await service.execute("bk0475", now=moment)

    assert result.ok is True
    assert result.as_of == CAPTURED
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["sector_code"] == "BK0475"
    assert fact["sector_name"] == "酿酒行业"
    assert fact["kind"] == "industry"
    assert fact["status"] == "ok"
    assert fact["trade_date"] == "2026-12-24"
    assert fact["rule_version"] == TEMPERATURE_RULE_VERSION
    assert fact["display_only"] is True
    assert fact["gaps"] == []
    sec = fact["sector_temperature"]
    assert sec["available"] is True
    assert sec["stale"] is False
    assert sec["data_source"] == "sector_flow_tick"
    assert sec["kind_board_count"] == 3
    assert sec["strength"] == {
        "change_pct": 0.04,
        "share": 0.1,
        "crowd": 1.2,
        "main_net": 1000.0,
        "up_count": 30,
        "down_count": 10,
        "up_ratio": 0.75,
        "zt_count": 2,
        "rank": 1,
        "rank_pct": 1.0,
    }
    assert sec["breadth"] == {
        "limit_up_count": 2,
        "member_count": 3,
        "zt_ratio": 0.6667,
        "up_count": 30,
        "down_count": 10,
        "up_ratio": 0.75,
    }
    assert sec["relative"] == {
        "kind_mean_change_pct": 0.005,
        "vs_kind_mean_change_pct": 0.035,
        "peer_count": 2,
        "peer_ratio": 1.0,
    }
    leader = sec["leader"]
    assert leader["code"] == "600519"
    assert leader["name"] == "贵州茅台"
    assert leader["board_count"] == 3
    assert [item["code"] for item in sec["followers"]["top"]] == ["000002", "600000"]
    assert sec["followers"]["count"] == 2

    summary = fact["summary"]
    assert isinstance(summary, str)
    assert 0 < len(summary) <= 400
    assert "酿酒行业（industry）+4.00%" in summary
    assert "涨停 2/成分 3" in summary
    assert "同 kind 名次 1/3" in summary
    assert "主力净额 1000" in summary
    assert "相对同 kind 均值 +3.50%" in summary
    assert "龙头 贵州茅台（3板）" in summary
    assert board_fake.calls == [{"kind": "industry", "sort": "change", "now": moment}]
    assert emotion.calls == [moment]


async def test_sector_temperature_unknown_and_kind_validation() -> None:
    moment = _dt(10, 6, 0)
    service, _, _ = _sector_service(repo=_FakeRepo(meta=None))
    result = await service.execute("BK0000", now=moment)
    assert result.ok is False
    assert result.fact is None
    assert result.gap is not None
    assert result.gap.startswith("sector_temperature.unknown_sector: BK0000")

    service2, _, _ = _sector_service()
    with pytest.raises(InvalidArgument):
        await service2.execute("BK0475", kind="concept", now=moment)
    with pytest.raises(InvalidArgument):
        await service2.execute("BK0475", kind="other", now=moment)
    with pytest.raises(InvalidArgument):
        await service2.execute("   ", now=moment)


async def test_sector_temperature_board_row_missing_reports_not_available() -> None:
    moment = _dt(10, 6, 0)
    boards = ToolResult.ok_result(
        {
            "kind": "industry",
            "trade_date": "2026-12-24",
            "stale": False,
            "boards": _sector_boards(with_target=False),
            "flow_missing_count": 0,
        },
        evidence="sector board",
        as_of=CAPTURED,
    )
    service, _, _ = _sector_service(boards_result=boards)
    result = await service.execute("BK0475", now=moment)
    assert result.ok is True
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "not_available"
    sec = fact["sector_temperature"]
    assert sec["available"] is False
    assert "sector_temperature.board_row_missing" in fact["gaps"]
    assert "板块特征不可用" in fact["summary"]


async def test_sector_temperature_leader_date_mismatch_and_stale() -> None:
    moment = _dt(10, 6, 0)
    boards = ToolResult.ok_result(
        {
            "kind": "industry",
            "trade_date": "2026-12-24",
            "stale": True,
            "boards": _sector_boards(),
            "flow_missing_count": 0,
        },
        evidence="sector board",
        as_of=CAPTURED,
    )
    service, _, _ = _sector_service(
        emotion_fact=_emotion_sector_fact(trade_date="2026-12-23"),
        boards_result=boards,
    )
    result = await service.execute("BK0475", now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    assert fact["status"] == "stale"
    sec = fact["sector_temperature"]
    assert sec["stale"] is True
    assert sec["leader"] is None
    assert sec["followers"] == {"count": 0, "top": []}
    assert "sector_temperature.leader_date_mismatch" in fact["gaps"]
    assert "sector_linkage.stale" in fact["gaps"]
    # 当日梯队日期不一致时，不把昨日梯队当今日龙头；涨停数仍来自板块行
    assert sec["breadth"]["limit_up_count"] == 2
    assert "数据非盘中新鲜" in fact["summary"]


async def test_sector_temperature_no_members_reports_gaps() -> None:
    moment = _dt(10, 6, 0)
    repo = _FakeRepo(
        meta={"board_code": "BK0475", "board_name": "酿酒行业", "kind": "industry"},
        members=[],
        limit_counts={},
    )
    service, _, _ = _sector_service(repo=repo)
    result = await service.execute("BK0475", now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    sec = fact["sector_temperature"]
    assert sec["breadth"]["member_count"] is None
    assert sec["breadth"]["zt_ratio"] is None
    assert sec["leader"] is None
    assert "sector_temperature.members_unavailable" in fact["gaps"]
    assert "涨停 2/成分 —" in fact["summary"]


async def test_sector_temperature_limit_count_fallback_to_emotion_members() -> None:
    moment = _dt(10, 6, 0)
    boards = ToolResult.ok_result(
        {
            "kind": "industry",
            "trade_date": "2026-12-24",
            "stale": False,
            "boards": [
                {
                    "board_code": "BK0475",
                    "board_name": "酿酒行业",
                    "change_pct": "0.04",
                    "zt_count": None,
                    "share": "0.1",
                    "crowd": "1.2",
                    "rank": 1,
                    "rank_pct": 1.0,
                    "up_count": 30,
                    "down_count": 10,
                    "main_net": "1000",
                }
            ],
            "flow_missing_count": 0,
        },
        evidence="sector board",
        as_of=CAPTURED,
    )
    repo = _FakeRepo(
        meta={"board_code": "BK0475", "board_name": "酿酒行业", "kind": "industry"},
        members=["600519", "000002", "600000"],
        limit_counts={},
    )
    service, _, _ = _sector_service(repo=repo, boards_result=boards)
    result = await service.execute("BK0475", now=moment)
    fact = result.fact
    assert isinstance(fact, dict)
    sec = fact["sector_temperature"]
    # 匹配到成分股的梯队：600519(3板)、000002(2板)、600000(1板) 共 3 只
    assert sec["breadth"]["limit_up_count"] == 3
    assert sec["breadth"]["zt_ratio"] == 1.0
    assert sec["leader"]["code"] == "600519"
    # 只有 1 个板块 → 无同 kind 同行，相对均值为 None（不编造 0）
    assert sec["relative"]["kind_mean_change_pct"] is None
    assert sec["relative"]["vs_kind_mean_change_pct"] is None
    assert sec["relative"]["peer_count"] == 0
    assert sec["relative"]["peer_ratio"] is None
    assert sec["kind_board_count"] == 1
