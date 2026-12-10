"""S8 指标层：窗口口径、空值安全、截面排名、字段解析（需求文档 §5/§9）。"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.analysis.domain.indicators import (
    INDICATOR_BY_NAME,
    Bar,
    build_indicator_rows,
    compute_cross_ranks,
    compute_indicators,
    data_version_for,
)
from app.analysis.domain.screen_dsl import parse
from app.analysis.domain.screen_fields import (
    FIELD_BY_NAME,
    INDICATOR_FIELD_SPECS,
    resolve_field,
)
from app.shared.kernel.errors import InvalidArgument

BASE = date(2026, 12, 1)


def _bars(values: list[tuple[float, float, float, float]]) -> list[Bar]:
    """(high, low, close, volume) 从 BASE 起逐日排。"""
    return [
        Bar(
            trade_date=BASE + timedelta(days=index),
            high=high,
            low=low,
            close=close,
            volume=volume,
        )
        for index, (high, low, close, volume) in enumerate(values)
    ]


def _flat(count: int, *, price: float = 10.0, volume: float = 1000.0) -> list[Bar]:
    return _bars([(price, price, price, volume) for _ in range(count)])


def _error_code(call) -> str:
    with pytest.raises(InvalidArgument) as excinfo:
        call()
    return str(excinfo.value.code)


# ---------------------------------------------------------------------------
# 窗口口径（§5.1）
# ---------------------------------------------------------------------------


def test_vol_mult_excludes_scan_day() -> None:
    bars = _flat(21)
    bars = [
        Bar(b.trade_date, b.high, b.low, b.close, 1000.0 if i < 20 else 5000.0)
        for i, b in enumerate(bars)
    ]
    values = compute_indicators(bars)
    # 前 20 日均量 = 1000，当日 5000 → 5 倍
    assert values["vol_mult_20"] == pytest.approx(5.0)
    assert values["vol_mult_5"] == pytest.approx(5.0)


def test_box_stats_exclude_scan_day() -> None:
    bars = _flat(21)
    bars = [Bar(b.trade_date, 11.0, 9.0, 10.0, b.volume) for b in bars[:20]]
    # 扫描日拉一根巨大的 high，箱体（不含当日）不应被它撑开
    bars.append(Bar(BASE + timedelta(days=20), 99.0, 9.0, 50.0, 1000.0))
    values = compute_indicators(bars)
    assert values["box_high_20"] == pytest.approx(11.0)
    assert values["box_low_20"] == pytest.approx(9.0)
    assert values["box_amp_20"] == pytest.approx(11.0 / 9.0 - 1)


def test_change_pct_nd_uses_close_t_minus_n() -> None:
    bars = _flat(21, price=10.0)
    bars = [Bar(b.trade_date, b.high, b.low, 10.0 if i < 20 else 11.0, b.volume)
            for i, b in enumerate(bars)]
    values = compute_indicators(bars)
    assert values["change_pct_2d"] == pytest.approx(0.1)
    assert values["change_pct_20d"] == pytest.approx(0.1)


def test_box_days_counts_consecutive_calm_window() -> None:
    candles = [(11.0, 9.5, 10.0, 1000.0)] * 10  # 振幅 15.8% > 15%
    candles += [(10.2, 10.0, 10.1, 1000.0)] * 10  # 振幅 2% < 15%
    candles.append((10.2, 10.0, 10.1, 1000.0))
    values = compute_indicators(_bars(candles))
    assert values["box_days_20"] == 10


def test_box_days_custom_amp_cap_uses_same_rule() -> None:
    # 振幅 5.8% 的段：默认 15% 上限算满 20 天；收紧到 3% 只认最后 10 根（2%）。
    candles = [(10.5, 9.9, 10.0, 1000.0)] * 10 + [(10.2, 10.0, 10.1, 1000.0)] * 11
    bars = _bars(candles)
    assert compute_indicators(bars)["box_days_20"] == 20
    tight = replace(
        INDICATOR_BY_NAME["box_days_20"],
        params={"amp_cap": 0.03},
    )
    assert compute_indicators(bars, specs=[tight])["box_days_20"] == 10


# ---------------------------------------------------------------------------
# 空值安全：不够历史就 null，绝不填 0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["ma20", "vol_ma20", "vol_mult_20", "box_amp_20", "change_pct_20d"])
def test_insufficient_history_is_none_not_zero(field: str) -> None:
    values = compute_indicators(_flat(10))
    assert values[field] is None, f"{field} 在 10 根 bar 下必须是 null（次新样本）"


def test_box_days_is_zero_only_when_rule_undefined() -> None:
    # 箱体天数是计数指标：窗口内没有满足条件的连续段 → 0（不是 null）
    wild = _bars([(12.0, 9.0, 10.0, 1000.0)] * 5)  # 振幅 33% > amp_cap
    assert compute_indicators(wild)["box_days_20"] == 0
    # 历史不足但不是「没满足」：按已有个数往回数（不能拿 0 冒充）
    flat = compute_indicators(_flat(5))
    assert flat["box_days_20"] == 4


def test_stopped_stock_has_no_row() -> None:
    bars = _flat(25)
    rows = build_indicator_rows({"000001": bars}, [BASE + timedelta(days=24)])
    assert len(rows[BASE + timedelta(days=24)]) == 1
    # 当日无 bar 的票不写行，查询侧拿到的是 null 而不是 0
    empty = build_indicator_rows({"000002": bars[:-1]}, [BASE + timedelta(days=24)])
    assert empty[BASE + timedelta(days=24)] == []


# ---------------------------------------------------------------------------
# 截面排名（§5.4）
# ---------------------------------------------------------------------------


def test_cross_rank_ties_share_position_and_pct() -> None:
    rows = [
        {"code": "A", "vol_mult_20": 3.0, "change_pct_1d": 0.02},
        {"code": "B", "vol_mult_20": 3.0, "change_pct_1d": 0.01},
        {"code": "C", "vol_mult_20": 1.0, "change_pct_1d": 0.0},
    ]
    compute_cross_ranks(rows)
    assert [row["rank_vol_mult_20"] for row in rows] == [1, 1, 3]
    assert rows[0]["pct_rank_vol_mult_20"] == pytest.approx(1.0)
    assert rows[1]["pct_rank_vol_mult_20"] == pytest.approx(1.0)
    assert rows[2]["pct_rank_vol_mult_20"] == pytest.approx(0.0)
    assert [row["rank_change_pct_1d"] for row in rows] == [1, 2, 3]


def test_cross_rank_ignores_null_values() -> None:
    rows = [{"code": "A", "vol_mult_20": None}, {"code": "B", "vol_mult_20": 2.0}]
    compute_cross_ranks(rows)
    assert rows[0]["rank_vol_mult_20"] is None
    assert rows[1]["rank_vol_mult_20"] == 1


# ---------------------------------------------------------------------------
# 字段解析与 DSL 集成（§7.1 / §7.2）
# ---------------------------------------------------------------------------


def test_registry_fields_are_queryable() -> None:
    assert INDICATOR_FIELD_SPECS
    for spec in INDICATOR_FIELD_SPECS:
        assert spec.phase == "P1" and spec.queryable and spec.sortable
        assert FIELD_BY_NAME[spec.name] is spec


def test_resolve_field_bounds() -> None:
    assert resolve_field("vol_mult_20") is FIELD_BY_NAME["vol_mult_20"]
    assert _error_code(lambda: resolve_field("ma251")) == "indicator.window_out_of_range"
    assert _error_code(lambda: resolve_field("ma0")) == "indicator.window_out_of_range"
    assert _error_code(lambda: resolve_field("ma7")) == "indicator.window_not_registered"
    assert resolve_field("no_such_field") is None


def test_dsl_accepts_p1_fields_in_where_and_order_by() -> None:
    parsed = parse(
        {
            "trade_date": "2026-12-09",
            "where": {
                "and": [
                    {"field": "vol_mult_20", "op": "between", "value": [2.0, 5.0]},
                    {"field": "box_amp_20", "op": "<", "value": 0.15},
                    {"field": "rank_vol_mult_20", "op": "<=", "value": 100},
                ]
            },
            "order_by": [{"field": "vol_mult_20", "dir": "desc"}],
            "include": ["vol_mult_20", "box_days_20"],
        }
    )
    assert parsed.used_fields >= {"vol_mult_20", "box_amp_20", "rank_vol_mult_20"}


def test_dsl_reports_window_out_of_range() -> None:
    assert (
        _error_code(
            lambda: parse(
                {
                    "trade_date": "2026-12-09",
                    "where": {"field": "ma300", "op": ">", "value": 1},
                }
            )
        )
        == "indicator.window_out_of_range"
    )


def test_data_version_is_stable_and_date_scoped() -> None:
    rows = [{"code": code} for code in ("000001", "600000", "300001")]
    first = data_version_for(BASE, rows)
    assert first == data_version_for(BASE, list(reversed(rows)))
    assert first != data_version_for(BASE + timedelta(days=1), rows)


# ---------------------------------------------------------------------------
# 物化用例：首启回填 vs 当天缺数据不白跑（materialize_indicators）
# ---------------------------------------------------------------------------


class _FakeStore:
    """MaterializeIndicators 的假端口：只记调用、查表返回固定日线。"""

    def __init__(self, trading_days: list[date], bars: dict[str, list[Bar]]) -> None:
        self.days = sorted(trading_days, reverse=True)
        self.bars = bars
        self.rows: dict[date, list[dict[str, object]]] = {}
        self.loads: list[tuple[date, date]] = []

    async def trade_dates(self, end: date, *, limit: int) -> list[date]:
        return [day for day in self.days if day <= end][:limit]

    async def load_bars(self, start: date, end: date) -> dict[str, list[Bar]]:
        self.loads.append((start, end))
        return {code: [bar for bar in series if start <= bar.trade_date <= end]
                for code, series in self.bars.items()}

    async def count_rows(self, day: date) -> int:
        return len(self.rows.get(day, []))

    async def upsert(self, day: date, rows: list[dict[str, object]]) -> int:
        self.rows[day] = list(rows)
        return len(rows)


def _materialize_store(*, previous_day_materialized: bool) -> _FakeStore:
    days = [BASE + timedelta(days=offset) for offset in range(5)]
    bars = {"600001": _flat(5 if not previous_day_materialized else 4)}
    store = _FakeStore(days, bars)
    if previous_day_materialized:
        store.rows[days[-2]] = [{"code": "600001"}]
    return store


async def test_first_run_backfills_history() -> None:
    from app.analysis.application.materialize_indicators import MaterializeIndicators

    store = _materialize_store(previous_day_materialized=False)
    result = await MaterializeIndicators(store).execute(days=1, backfill_days=3)

    assert result.ok
    assert result.fact["backfilled"] is True
    assert result.fact["days"] == 3
    assert result.fact["rows_written"] == 3
    assert len(store.rows) == 3


async def test_missing_today_rows_does_not_trigger_backfill() -> None:
    from app.analysis.application.materialize_indicators import MaterializeIndicators

    store = _materialize_store(previous_day_materialized=True)
    result = await MaterializeIndicators(store).execute(days=1, backfill_days=3)

    # 上一交易日有物化行 → 不是首启；目标日无 bar 就如实报 gap，不回填 60 天。
    assert not result.ok
    assert result.fact is None
    assert store.rows.get(BASE + timedelta(days=4)) is None
