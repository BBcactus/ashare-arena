"""item 177 选股形态筛选：谓词口径 + 组合/排序/分页 + 真库读路径。

每个条件都有正例/反例；边界覆盖「窗口不足（新股/停牌）」与「等号命中」。
真库用例通过 `api_client` 夹具自动 skip（CI 无库），本机必须真跑。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.analysis.application.pattern_screen import (
    PatternUniverse,
    ScreenPatterns,
    ScreenRequest,
    StockMeta,
    resolve_conditions,
)
from app.analysis.domain.patterns import (
    CONDITION_SPECS,
    Bar,
    PatternContext,
    PatternOptions,
    normalize_volume,
)
from app.shared.kernel.errors import InvalidArgument

DAY = date(2026, 11, 24)
PREV = DAY - timedelta(days=1)


def _bar(
    offset: int,
    *,
    open_: float = 10.0,
    high: float = 10.2,
    low: float = 9.8,
    close: float = 10.0,
    volume: int = 1_000_000,
    amount: float | None = None,
    change_pct: float | None = 0.0,
) -> Bar:
    return Bar(
        trade_date=DAY - timedelta(days=offset),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        amount=amount,
        change_pct=change_pct,
    )


def _bars(closes: list[float], volumes: list[int] | None = None) -> tuple[Bar, ...]:
    volumes = volumes or [1_000_000] * len(closes)
    return tuple(
        _bar(i, open_=close, high=close, low=close, close=close, volume=volume)
        for i, (close, volume) in enumerate(zip(closes, volumes, strict=True))
    )


def _ctx(
    bars: tuple[Bar, ...],
    *,
    limit_up: dict[date, int] | None = None,
    prev_trade_date: date | None = None,
    recent_trade_dates: tuple[date, ...] | None = None,
) -> PatternContext:
    recent = recent_trade_dates or tuple(DAY - timedelta(days=i) for i in range(30))
    return PatternContext(
        code="600000",
        bars=bars,
        as_of_trade_date=DAY,
        prev_trade_date=prev_trade_date or (bars[1].trade_date if len(bars) > 1 else None),
        recent_trade_dates=recent,
        limit_up=limit_up or {},
    )


# ---------------------------------------------------------------- 站上均线


def test_above_ma_hits_when_close_at_or_above_average() -> None:
    spec = CONDITION_SPECS["above_ma5"]
    hit = spec.evaluate(_ctx(_bars([11.0, 10.0, 10.0, 10.0, 10.0])), PatternOptions())
    assert hit.hit and "MA5" in hit.reason

    boundary = spec.evaluate(_ctx(_bars([10.0, 10.0, 10.0, 10.0, 10.0])), PatternOptions())
    assert boundary.hit, "收盘等于均线算站上"


def test_above_ma_misses_when_close_below_average() -> None:
    result = CONDITION_SPECS["above_ma5"].evaluate(
        _ctx(_bars([9.0, 10.0, 10.0, 10.0, 10.0])), PatternOptions()
    )
    assert not result.hit and not result.insufficient


def test_above_ma_insufficient_for_new_listing() -> None:
    result = CONDITION_SPECS["above_ma20"].evaluate(_ctx(_bars([10.0] * 19)), PatternOptions())
    assert result.insufficient and not result.hit


@pytest.mark.parametrize(
    ("name", "period"), [("above_ma5", 5), ("above_ma10", 10), ("above_ma20", 20)]
)
def test_above_ma_each_window_has_hit_and_miss(name: str, period: int) -> None:
    spec = CONDITION_SPECS[name]
    hit = spec.evaluate(_ctx(_bars([11.0] + [10.0] * (period - 1))), PatternOptions())
    miss = spec.evaluate(_ctx(_bars([9.5] + [10.0] * (period - 1))), PatternOptions())
    short = spec.evaluate(_ctx(_bars([10.0] * (period - 1))), PatternOptions())
    assert hit.hit and f"MA{period}" in hit.reason
    assert not miss.hit and not miss.insufficient
    assert short.insufficient and not short.hit


# ---------------------------------------------------------------- 放量新高


def test_volume_breakout_hits() -> None:
    bars = _bars([12.0] + [10.5] * 20, [3_000_000] + [1_000_000] * 20)
    result = CONDITION_SPECS["volume_breakout"].evaluate(_ctx(bars), PatternOptions())
    assert result.hit
    assert "3.00 倍" in result.reason and "20 日新高" in result.reason


def test_volume_breakout_boundary_ratio_is_inclusive() -> None:
    bars = _bars([12.0] + [10.5] * 20, [2_000_000] + [1_000_000] * 20)
    options = PatternOptions(vol_ratio=2.0)
    assert CONDITION_SPECS["volume_breakout"].evaluate(_ctx(bars), options).hit


def test_volume_breakout_miss_when_volume_not_enough() -> None:
    bars = _bars([12.0] + [10.5] * 20, [1_500_000] + [1_000_000] * 20)
    result = CONDITION_SPECS["volume_breakout"].evaluate(_ctx(bars), PatternOptions())
    assert not result.hit and not result.insufficient


def test_volume_breakout_miss_when_close_not_new_high() -> None:
    bars = _bars([10.5] + [10.5] * 20, [3_000_000] + [1_000_000] * 20)
    result = CONDITION_SPECS["volume_breakout"].evaluate(_ctx(bars), PatternOptions())
    assert not result.hit, "收盘持平前高不算创新高"


def test_volume_breakout_insufficient_when_window_short() -> None:
    bars = _bars([12.0] + [10.5] * 19, [3_000_000] + [1_000_000] * 19)
    result = CONDITION_SPECS["volume_breakout"].evaluate(_ctx(bars), PatternOptions())
    assert result.insufficient and not result.hit


# ---------------------------------------------------------------- 首阴


def test_first_yin_hits_after_limit_up() -> None:
    bars = (_bar(0, open_=10.0, close=9.5), _bar(1, close=11.0))
    result = CONDITION_SPECS["first_yin"].evaluate(
        _ctx(bars, limit_up={PREV: 2}, prev_trade_date=PREV), PatternOptions()
    )
    assert result.hit and "2 板" in result.reason


def test_first_yin_miss_when_today_is_yang() -> None:
    bars = (_bar(0, open_=9.5, close=10.0), _bar(1, close=11.0))
    result = CONDITION_SPECS["first_yin"].evaluate(
        _ctx(bars, limit_up={PREV: 1}, prev_trade_date=PREV), PatternOptions()
    )
    assert not result.hit


def test_first_yin_miss_when_prev_day_not_limit_up() -> None:
    bars = (_bar(0, open_=10.0, close=9.5), _bar(1, close=11.0))
    result = CONDITION_SPECS["first_yin"].evaluate(_ctx(bars), PatternOptions())
    assert not result.hit


def test_first_yin_respects_min_limit_days() -> None:
    bars = (_bar(0, open_=10.0, close=9.5), _bar(1, close=11.0))
    result = CONDITION_SPECS["first_yin"].evaluate(
        _ctx(bars, limit_up={PREV: 1}, prev_trade_date=PREV),
        PatternOptions(min_limit_days=2),
    )
    assert not result.hit and not result.insufficient


def test_first_yin_insufficient_when_prev_bar_missing() -> None:
    """停牌/退市导致上一根不是上一交易日：不能拿更早的涨停冒充「昨日涨停」。"""
    bars = (_bar(0, open_=10.0, close=9.5), _bar(3, close=11.0))
    result = CONDITION_SPECS["first_yin"].evaluate(
        _ctx(bars, limit_up={DAY - timedelta(days=3): 1}, prev_trade_date=PREV),
        PatternOptions(),
    )
    assert result.insufficient and not result.hit


# ---------------------------------------------------------------- 回踩


def test_pullback_hits_touch_and_hold_ma() -> None:
    bars = tuple(_bar(i, open_=10.0, high=10.1, low=9.9, close=10.05) for i in range(6))
    result = CONDITION_SPECS["pullback_to_ma"].evaluate(
        _ctx(bars, limit_up={DAY - timedelta(days=3): 1}), PatternOptions()
    )
    assert result.hit and "MA5" in result.reason


def test_pullback_miss_when_close_breaks_ma() -> None:
    bars = (_bar(0, open_=10.0, high=10.1, low=9.5, close=9.6),) + tuple(
        _bar(i, open_=10.0, high=10.1, low=9.9, close=10.0) for i in range(1, 6)
    )
    result = CONDITION_SPECS["pullback_to_ma"].evaluate(
        _ctx(bars, limit_up={DAY - timedelta(days=3): 1}), PatternOptions()
    )
    assert not result.hit, "收盘跌破均线即破位"


def test_pullback_miss_without_recent_limit_up() -> None:
    bars = tuple(_bar(i, open_=10.0, high=10.1, low=9.9, close=10.05) for i in range(6))
    result = CONDITION_SPECS["pullback_to_ma"].evaluate(
        _ctx(bars, limit_up={DAY - timedelta(days=15): 1}), PatternOptions()
    )
    assert not result.hit


def test_pullback_miss_without_touching_ma() -> None:
    bars = (_bar(0, open_=10.9, high=11.1, low=10.8, close=11.0),) + tuple(
        _bar(i, open_=10.0, high=10.1, low=9.9, close=10.0) for i in range(1, 6)
    )
    result = CONDITION_SPECS["pullback_to_ma"].evaluate(
        _ctx(bars, limit_up={DAY - timedelta(days=3): 1}), PatternOptions()
    )
    assert not result.hit, "最低价没碰到均线不算回踩"


def test_pullback_insufficient_when_window_short() -> None:
    bars = tuple(_bar(i, low=9.9, close=10.05) for i in range(4))
    result = CONDITION_SPECS["pullback_to_ma"].evaluate(
        _ctx(bars, limit_up={DAY - timedelta(days=1): 1}), PatternOptions()
    )
    assert result.insufficient and not result.hit


# ---------------------------------------------------------------- 成交量归一


def test_normalize_volume_repairs_lots_and_leaves_clean_rows_alone() -> None:
    assert normalize_volume(1_008_667, 10.87, 1_080_161_854.0) == (100_866_700, True)
    assert normalize_volume(72_450_400, 10.69, 771_751_341.0) == (72_450_400, False)
    assert normalize_volume(1_008_667, 10.87, None) == (1_008_667, False), "没有 amount 不猜"


# ---------------------------------------------------------------- 组合与排序


class _FakeMarket:
    def __init__(self, universe: PatternUniverse | None) -> None:
        self.universe = universe
        self.calls: list[tuple[date, int, int]] = []

    async def latest_trade_date(self) -> date | None:
        return self.universe.trade_date if self.universe else None

    async def load(
        self, trade_date: date, *, lookback: int, limit_up_lookback: int
    ) -> PatternUniverse | None:
        self.calls.append((trade_date, lookback, limit_up_lookback))
        if self.universe is None or self.universe.trade_date != trade_date:
            return None
        return self.universe


def _universe() -> PatternUniverse:
    stocks = {
        code: StockMeta(code=code, name=f"股票{code}", market="主板", board="银行Ⅱ")
        for code in ("600000", "600001", "600002", "600003")
    }
    bars = {
        # A：站上 MA5 + 放量新高
        "600000": _bars([12.0] + [10.5] * 20, [3_000_000] + [1_000_000] * 20),
        # B：站上 MA5（等号），无放量
        "600001": _bars([10.0] * 21),
        # C：跌破 MA5
        "600002": _bars([4.0] + [5.0] * 20),
        # D：新股，历史不足
        "600003": _bars([10.0] * 4),
    }
    return PatternUniverse(
        trade_date=DAY,
        prev_trade_date=PREV,
        recent_trade_dates=tuple(DAY - timedelta(days=i) for i in range(30)),
        stocks=stocks,
        bars=bars,
        limit_up={},
        volume_unit_fixed_bars=7,
    )


def _request(*conditions: str, **kwargs: object) -> ScreenRequest:
    return ScreenRequest(trade_date=DAY, conditions=conditions, **kwargs)  # type: ignore[arg-type]


async def test_screen_all_requires_every_condition_and_reports_reasons() -> None:
    result = await ScreenPatterns(_FakeMarket(_universe())).execute(
        _request("above_ma5", "volume_breakout")
    )
    assert result.gap is None
    fact = result.fact
    assert [item["code"] for item in fact["items"]] == ["600000"]
    assert [hit["condition"] for hit in fact["items"][0]["hits"]] == [
        "above_ma5",
        "volume_breakout",
    ]
    assert all(hit["reason"] for hit in fact["items"][0]["hits"])
    assert fact["items"][0]["board"] == "银行Ⅱ"
    assert fact["volume_unit_fixed_bars"] == 7
    assert fact["insufficient_history_count"] == 1


async def test_screen_any_is_union() -> None:
    result = await ScreenPatterns(_FakeMarket(_universe())).execute(
        _request("above_ma5", "volume_breakout", match="any")
    )
    codes = [item["code"] for item in result.fact["items"]]
    assert set(codes) == {"600000", "600001"}


async def test_screen_sorts_nulls_last() -> None:
    universe = _universe()
    a_bars = list(universe.bars["600000"])
    a_bars[0] = Bar(
        trade_date=a_bars[0].trade_date,
        open=a_bars[0].open,
        high=a_bars[0].high,
        low=a_bars[0].low,
        close=a_bars[0].close,
        volume=a_bars[0].volume,
        amount=1_000_000_000.0,
        change_pct=0.1,
    )
    universe.bars["600000"] = tuple(a_bars)
    result = await ScreenPatterns(_FakeMarket(universe)).execute(
        _request("above_ma5", sort="amount", direction="desc")
    )
    assert [item["code"] for item in result.fact["items"]] == ["600000", "600001"]

    by_ratio = await ScreenPatterns(_FakeMarket(universe)).execute(
        _request("above_ma5", sort="volume_ratio")
    )
    assert [item["code"] for item in by_ratio.fact["items"]] == ["600000", "600001"]


async def test_screen_missing_trade_date_is_gap() -> None:
    result = await ScreenPatterns(_FakeMarket(None)).execute(_request("above_ma5"))
    assert result.gap is not None and "没有日线数据" in result.gap

    no_latest = await ScreenPatterns(_FakeMarket(None)).execute(
        ScreenRequest(trade_date=None, conditions=("above_ma5",))
    )
    assert no_latest.gap is not None and "没有任何日线数据" in no_latest.gap

    universe = _universe()
    result = await ScreenPatterns(_FakeMarket(universe)).execute(
        ScreenRequest(trade_date=DAY - timedelta(days=1), conditions=("above_ma5",))
    )
    assert result.gap is not None and "没有日线数据" in result.gap


@pytest.mark.parametrize("raw", [("",), (" , ",), ("nope",)])
def test_resolve_conditions_rejects_unknown_or_empty(raw: tuple[str, ...]) -> None:
    with pytest.raises(InvalidArgument):
        resolve_conditions(raw)


def test_resolve_conditions_accepts_trailing_comma() -> None:
    assert [spec.name for spec in resolve_conditions(("above_ma5,",))] == ["above_ma5"]


async def test_screen_rejects_unknown_condition_and_bad_options() -> None:
    with pytest.raises(InvalidArgument):
        await ScreenPatterns(_FakeMarket(_universe())).execute(_request("nope"))
    with pytest.raises(InvalidArgument):
        await ScreenPatterns(_FakeMarket(_universe())).execute(
            _request("volume_breakout", options=PatternOptions(vol_window=0))
        )


# ---------------------------------------------------------------- 真库：读路径与 API


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.env_data
async def test_repository_normalizes_lots_and_matches_amount(api_client) -> None:
    """真库不变量：归一后每根有成交额的日线都满足 volume≈amount/close。

    2026-11-20 的 volume 按「手」入库，原始值差 100 倍；读路径必须修复。
    """
    from app.analysis.infrastructure.pattern_repository import SqlPatternMarket
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        market = SqlPatternMarket(session)
        latest = await market.latest_trade_date()
        assert latest is not None
        universe = await market.load(latest, lookback=30, limit_up_lookback=10)
    assert universe is not None
    checked = 0
    for bars in universe.bars.values():
        for bar in bars:
            if bar.amount and bar.amount > 0 and bar.volume > 0:
                implied = bar.amount / bar.close
                assert 0.5 <= bar.volume / implied <= 2.0, (
                    f"{bar.trade_date} volume={bar.volume} 与成交额不一致"
                )
                checked += 1
    assert checked > 100_000
    if universe.volume_unit_fixed_bars == 0:
        # 2026-11-20 的「手」单位数据已被 `scripts/fix_volume_unit.py --apply` 回补成
        # 「股」，窗口内没有需要归一的行——这是数据已修好，不是读路径坏了。归一逻辑本身
        # 由 `test_normalize_volume_repairs_lots_and_leaves_clean_rows_alone` 覆盖；
        # 这里只在真有异常样本时验证「读路径确实修了」。
        pytest.skip(
            "真库 2026-11-20 的 volume 已回补为「股」：窗口内 volume_unit_fixed_bars == 0，"
            "读路径归一没有可观测样本（归一逻辑见 test_normalize_volume_*）"
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.env_data
async def test_patterns_api_contract(api_client) -> None:
    resp = await api_client.get(
        "/api/v1/analysis/patterns",
        params={"conditions": "above_ma5", "page_size": 3, "sort": "volume_ratio"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    fact = body["data"]["fact"]
    assert fact["conditions"] == ["above_ma5"]
    assert len(fact["items"]) <= 3
    assert fact["pagination"]["page_size"] == 3
    assert fact["pagination"]["total"] >= len(fact["items"])
    assert fact["universe_count"] > 1000
    for item in fact["items"]:
        assert item["code"] and item["name"]
        assert item["board"]
        assert item["hits"] and item["hits"][0]["reason"]

    bad = await api_client.get(
        "/api/v1/analysis/patterns", params={"conditions": "above_ma5,nope"}
    )
    assert bad.status_code == 422

    conflict = await api_client.get(
        "/api/v1/analysis/patterns",
        params={
            "conditions": "above_ma5",
            "trade_date": "2026-11-24",
            "date": "2026-11-20",
        },
    )
    assert conflict.status_code == 422

    missing = await api_client.get(
        "/api/v1/analysis/patterns",
        params={"conditions": "first_yin", "trade_date": "2026-01-01"},
    )
    assert missing.status_code == 200
    assert missing.json()["data"]["gap"]

    # 契约最后一条：窗口含 2026-11-20（volume 按「手」入库）时读路径必须归一。
    # 该日数据已被 `scripts/fix_volume_unit.py --apply` 回补成「股」，此时
    # volume_unit_fixed_bars == 0 是「数据已修好」，不是契约被破坏。
    if not fact["volume_unit_fixed_bars"]:
        pytest.skip(
            "真库 2026-11-20 的 volume 已回补为「股」：volume_unit_fixed_bars == 0，"
            "读路径归一没有可观测样本（归一逻辑见 test_normalize_volume_*）"
        )
