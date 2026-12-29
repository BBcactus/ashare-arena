"""选股回测（item 581）：领域口径 + 用例（固定合成 fixture，不连真库）。

覆盖：
- 请求校验：未知键、日期区间、自然日/交易日上限、limit/offset/sample_limit、
  forward_days、codes 归一化、amp_cap / 不支持字段；
- 情绪分桶：固定阈值与边界（含未覆盖 → unknown）；
- 前向收益：T+1 开盘 → T+N 收盘、周末/节假日对齐、停牌/无日线/涨跌停/缺价、
  复权两端一致与降级、pending、新股无涨跌幅；
- 用例：逐日命中、无未来函数（T 日只看到 ≤T 的行）、汇总胜率/均值/中位、
  按情绪分层、分页与样本截断、空结果分类、字段/指标不可用、样本上限、超时、
  只读（只调读端口，不写表）。
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.sql import Select

from app.analysis.application.run_screen_backtest import (
    BacktestChunkRequest,
    RunScreenBacktest,
    ScreenBacktestDay,
)
from app.analysis.application.screen_query import ScreenUniverse
from app.analysis.domain.indicators import compute_cross_ranks
from app.analysis.domain.screen_backtest import (
    DEFAULT_FORWARD_DAYS,
    EXCLUDED_REASONS,
    MAX_BACKTEST_CODES,
    MAX_CALENDAR_SPAN_DAYS,
    MAX_FORWARD_DAYS,
    MAX_SIGNAL_DAYS,
    SENTIMENT_BUCKETS,
    SUPPORTED_FIELD_NAMES,
    UNSUPPORTED_FIELD_NAMES,
    ForwardBar,
    ForwardOutcome,
    PoolCounts,
    ScreenBacktestTimeout,
    classify_sentiment,
    forward_outcome,
    indicator_columns,
    needed_tables,
    needs_cross_ranks,
    needs_indicators,
    parse_backtest_request,
    summarize_returns,
)
from app.analysis.infrastructure.screen_backtest_repository import (
    SqlScreenBacktestMarket,
    _ChunkPriceSource,
    _SparseIndicator,
)
from app.shared.kernel.errors import InvalidArgument

# ---------------------------------------------------------------------------
# 固定合成数据集
# ---------------------------------------------------------------------------

#: 交易日历：含周末（11-07/08）与一个非周末节假日（11-05 休市）。
CALENDAR: tuple[date, ...] = (
    date(2026, 10, 30),
    date(2026, 11, 2),  # d0
    date(2026, 11, 3),  # d1
    date(2026, 11, 4),  # d2
    # 11-05 节假日
    date(2026, 11, 6),  # d3
    # 11-07/11-08 周末
    date(2026, 11, 9),  # d4
    date(2026, 11, 10),  # d5
    date(2026, 11, 11),  # d6
)
D0, D1, D2, D3, D4 = CALENDAR[1], CALENDAR[2], CALENDAR[3], CALENDAR[4], CALENDAR[5]
START, END = D0, D1

_CODES = ("600001", "600002", "600003", "600004", "600005")
_NAMES = {
    "600001": "示例一",
    "600002": "一字板",
    "600003": "停牌股",
    "600004": "缺出场",
    "600005": "跌停股",
}


def _b(
    day: date,
    open_: float | None,
    close: float | None,
    adj: tuple[float, float] | None = None,
) -> ForwardBar:
    if adj is None:
        return ForwardBar(day, open_, close, None, None)
    return ForwardBar(day, open_, close, adj[0], adj[1])


# 600001：全程有价、前复权列齐全（复权收益 = adj 口径）
# 600002：T+1（11-03）一字涨停开盘（entry_limit_up）
# 600003：T+1（11-03）停牌无 bar（entry_no_bar）；11-03 当日也停牌（字段 null 不命中）
# 600004：T+3（11-06）无 bar（exit_no_bar）
# 600005：T+2（11-04）跌停收盘（exit_limit_down）
BARS: dict[str, dict[date, ForwardBar]] = {
    "600001": {
        date(2026, 10, 30): _b(date(2026, 10, 30), 9.8, 10.0, (4.9, 5.0)),
        D0: _b(D0, 10.0, 10.5, (5.0, 5.25)),
        D1: _b(D1, 10.6, 11.0, (5.3, 5.5)),
        D2: _b(D2, 11.1, 11.5, (5.55, 5.75)),
        D3: _b(D3, 11.6, 12.0, (5.8, 6.0)),
        D4: _b(D4, 12.1, 12.5, (6.05, 6.25)),
        date(2026, 11, 10): _b(date(2026, 11, 10), 12.6, 13.0, (6.3, 6.5)),
        date(2026, 11, 11): _b(date(2026, 11, 11), 13.1, 13.5, (6.55, 6.75)),
    },
    "600002": {
        date(2026, 10, 30): _b(date(2026, 10, 30), 10.0, 10.0),
        D0: _b(D0, 10.1, 10.3),
        D1: _b(D1, 11.33, 11.33),
        D2: _b(D2, 11.5, 11.8),
        D3: _b(D3, 11.9, 12.0),
        D4: _b(D4, 12.1, 12.2),
        date(2026, 11, 10): _b(date(2026, 11, 10), 12.3, 12.4),
        date(2026, 11, 11): _b(date(2026, 11, 11), 12.5, 12.6),
    },
    "600003": {
        date(2026, 10, 30): _b(date(2026, 10, 30), 9.9, 10.0),
        D0: _b(D0, 10.1, 10.25),
        # D1 停牌
        D2: _b(D2, 10.3, 10.4),
        D3: _b(D3, 10.4, 10.5),
        D4: _b(D4, 10.5, 10.6),
        date(2026, 11, 10): _b(date(2026, 11, 10), 10.6, 10.7),
        date(2026, 11, 11): _b(date(2026, 11, 11), 10.7, 10.8),
    },
    "600004": {
        date(2026, 10, 30): _b(date(2026, 10, 30), 8.9, 9.0),
        D0: _b(D0, 9.0, 9.2),
        D1: _b(D1, 9.3, 9.4),
        D2: _b(D2, 9.5, 9.6),
        # D3 无 bar
        D4: _b(D4, 9.7, 9.8),
        date(2026, 11, 10): _b(date(2026, 11, 10), 9.8, 9.9),
        date(2026, 11, 11): _b(date(2026, 11, 11), 9.9, 10.0),
    },
    "600005": {
        date(2026, 10, 30): _b(date(2026, 10, 30), 9.9, 10.0),
        D0: _b(D0, 10.2, 10.3),
        D1: _b(D1, 9.8, 10.0),
        D2: _b(D2, 9.5, 9.0),
        D3: _b(D3, 9.1, 9.5),
        D4: _b(D4, 9.6, 9.7),
        date(2026, 11, 10): _b(date(2026, 11, 10), 9.7, 9.8),
        date(2026, 11, 11): _b(date(2026, 11, 11), 9.8, 9.9),
    },
}
POOL_COUNTS: dict[date, PoolCounts] = {
    # zt=100 >= 90 → 高潮
    D0: PoolCounts(zt_count=100, zb_count=10, dt_count=5),
    # 40 <= zt=50 < 90，zb_rate=10/60 < 0.30 → 修复；dt 未覆盖 -> None
    D1: PoolCounts(zt_count=50, zb_count=10, dt_count=None),
}

ALL_AVAILABLE: dict[str, bool] = {
    "securities": True,
    "kline_daily": True,
    "fact_valuation": True,
    "stock_flow": True,
    "zt_pool": True,
    "zb_pool": True,
    "dt_pool": True,
    "sector_member": True,
    "sector_daily": True,
    "sector_flow_daily": True,
    "fact_indicator_daily": True,
    "lhb_record": True,
    "lhb_seat": True,
}


class _Prices:
    """前向价格源 fixture：只读合成日线。"""

    def __init__(
        self,
        bars: dict[str, dict[date, ForwardBar]],
        *,
        listed: dict[str, date | None] | None = None,
        names: dict[str, str] | None = None,
    ) -> None:
        self.bars = bars
        self.listed = listed or {}
        self.names = names or {}

    def bar(self, code: str, trade_date: date) -> ForwardBar | None:
        return self.bars.get(code, {}).get(trade_date)

    def previous_close(self, code: str, before: date) -> float | None:
        series = self.bars.get(code, {})
        earlier = [day for day in series if day < before]
        if not earlier:
            return None
        return series[max(earlier)].close

    def listed_date(self, code: str) -> date | None:
        return self.listed.get(code)


class FakeMarket:
    """可编程读端口：固定 fixture 逐日建横截面，不碰数据库。"""

    def __init__(
        self,
        *,
        bars: dict[str, dict[date, ForwardBar]] | None = None,
        calendar: tuple[date, ...] | None = None,
        availability: dict[str, bool] | None = None,
        indicators_ready: bool = True,
        rows_builder: Any = None,
        ma20: float | None = None,
        pool_counts: dict[date, PoolCounts] | None = None,
        none_days: frozenset[date] = frozenset(),
        sleep_calendar: float = 0.0,
    ) -> None:
        self.bars = BARS if bars is None else bars
        self._calendar = CALENDAR if calendar is None else calendar
        self.availability = {**ALL_AVAILABLE, **(availability or {})}
        self.indicators_ready = indicators_ready
        self.rows_builder = rows_builder
        self.ma20 = ma20
        self.pool_counts = POOL_COUNTS if pool_counts is None else pool_counts
        self.none_days = none_days
        self.sleep_calendar = sleep_calendar
        self.calendar_calls: list[tuple[date, date]] = []
        self.requests: list[BacktestChunkRequest] = []

    async def calendar(self, start_date: date, end_date: date) -> tuple[date, ...]:
        self.calendar_calls.append((start_date, end_date))
        if self.sleep_calendar:
            await asyncio.sleep(self.sleep_calendar)
        return tuple(self._calendar)

    def _rows_for_day(self, day: date) -> list[dict[str, Any]]:
        if self.rows_builder is not None:
            return list(self.rows_builder(day))
        rows: list[dict[str, Any]] = []
        for code in _CODES:
            series = self.bars.get(code, {})
            prior = sorted(day_ for day_ in series if day_ <= day)
            today = series.get(day)
            change: float | None = None
            if today is not None and len(prior) >= 2:
                prev_close = series[prior[-2]].close
                if prev_close:
                    change = today.close / prev_close - 1
            row: dict[str, Any] = {
                "code": code,
                "name": _NAMES[code],
                "board": "main",
                "is_st": False,
                "close": series[prior[-1]].close if prior else None,
                "open": today.open if today else None,
                "change_pct_1d": change,
                "is_suspended": today is None,
                "turnover_rate": 0.03,
                "volume_ratio": 2.0 if today is not None else None,
                "industry": "测试行业",
                "concept": [],
                "float_cap": 1.0e10,
                "list_days": 3000,
            }
            if self.ma20 is not None:
                row["ma20"] = self.ma20
            rows.append(row)
        return rows

    async def load_chunk(self, request: BacktestChunkRequest) -> list[ScreenBacktestDay | None]:
        self.requests.append(request)
        result: list[ScreenBacktestDay | None] = []
        for day in request.signal_dates:
            if day in self.none_days:
                result.append(None)
                continue
            rows = self._rows_for_day(day)
            if request.needs_cross_ranks:
                compute_cross_ranks(rows)
            result.append(
                ScreenBacktestDay(
                    universe=ScreenUniverse(
                        trade_date=day,
                        is_exact_date=True,
                        rows=rows,
                        availability=dict(self.availability),
                        data_version="fixture",
                        indicators_ready=self.indicators_ready,
                    ),
                    prices=_Prices(self.bars),
                    pool_counts=self.pool_counts.get(day),
                )
            )
        return result


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "start_date": START.isoformat(),
        "end_date": END.isoformat(),
        "forward_days": [2, 3],
    }
    payload.update(overrides)
    return payload


async def _execute(market: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    result = await RunScreenBacktest(market, **kwargs).execute(payload)
    body = result.to_dict()
    return body


# ---------------------------------------------------------------------------
# 领域：请求校验
# ---------------------------------------------------------------------------


def test_parse_defaults_and_normalization() -> None:
    request = parse_backtest_request(
        {
            "start_date": START.isoformat(),
            "end_date": END.isoformat(),
            "codes": ["sh600519", "000001.sz", "830001"],
        }
    )
    assert request.forward_days == DEFAULT_FORWARD_DAYS
    assert request.codes == ("000001", "600519", "830001")
    assert request.limit == 20 and request.offset == 0 and request.sample_limit == 10
    assert request.where.op == "and" and request.conditions == ()

    trimmed = parse_backtest_request(
        _payload(forward_days=[5, 3, 3], limit=5, offset=2, sample_limit=0)
    )
    assert trimmed.forward_days == (3, 5)
    assert (trimmed.limit, trimmed.offset, trimmed.sample_limit) == (5, 2, 0)


def test_field_scope_lists_are_consistent() -> None:
    assert len(SUPPORTED_FIELD_NAMES) == 107
    assert "code" in SUPPORTED_FIELD_NAMES
    assert len(UNSUPPORTED_FIELD_NAMES) == 0
    assert set(SUPPORTED_FIELD_NAMES).isdisjoint(UNSUPPORTED_FIELD_NAMES)
    assert "sector_zt_count" in SUPPORTED_FIELD_NAMES
    assert "lhb_net_amt_5d" in SUPPORTED_FIELD_NAMES
    assert "limit_up_seal_60d" in SUPPORTED_FIELD_NAMES


def test_parse_accepts_lhb_sector_limit_up_and_amp_cap() -> None:
    parsed = parse_backtest_request(
        _payload(
            where={
                "and": [
                    {"field": "lhb_net_amt_5d", "op": ">", "value": 1},
                    {"field": "sector_zt_count", "op": ">", "value": 1},
                    {"field": "limit_up_seal_60d", "op": "=", "value": "hit"},
                    {"field": "box_days_20", "op": ">=", "value": 5, "amp_cap": 0.02},
                ]
            },
            sector_kind="industry",
            sector_name="银行",
        )
    )
    assert parsed.box_days_caps == {"box_days_20": 0.02}
    assert parsed.sector_kind == "industry"
    assert parsed.sector_name == "银行"
    assert parsed.query.sector_kind == "industry"
    assert parsed.query.sector_name == "银行"


def test_parse_rejects_planned_p2_field() -> None:
    with pytest.raises(InvalidArgument) as exc_info:
        parse_backtest_request(_payload(where={"field": "macd_dif", "op": ">", "value": 0}))
    assert exc_info.value.code == "screen.field_unavailable"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"bogus": 1}, "screen.backtest.unknown_key"),
        ({"start_date": "2026/11/02"}, "screen.backtest.date_range_invalid"),
        ({"start_date": "2026-11-10"}, "screen.backtest.date_range_invalid"),
        ({"start_date": "2025-01-01"}, "screen.backtest.range_too_wide"),
        ({"forward_days": []}, "screen.backtest.invalid_forward_days"),
        ({"forward_days": [0]}, "screen.backtest.invalid_forward_days"),
        ({"forward_days": [1]}, "screen.backtest.invalid_forward_days"),  # N=1 当日买卖，违反 T+1
        ({"forward_days": [MAX_FORWARD_DAYS + 1]}, "screen.backtest.invalid_forward_days"),
        ({"forward_days": [True, 3]}, "screen.backtest.invalid_forward_days"),
        ({"forward_days": [1, 2, 3, 4, 5, 6]}, "screen.backtest.invalid_forward_days"),
        ({"codes": ["bad"]}, "screen.backtest.invalid_codes"),
        ({"codes": [123]}, "screen.backtest.invalid_codes"),
        ({"limit": 0}, "screen.backtest.limit_out_of_range"),
        ({"limit": 121}, "screen.backtest.limit_out_of_range"),
        ({"offset": -1}, "screen.backtest.offset_out_of_range"),
        ({"offset": 5900, "limit": 120}, "screen.backtest.offset_out_of_range"),
        ({"sample_limit": 51}, "screen.backtest.sample_limit_out_of_range"),
        ({"sample_limit": -1}, "screen.backtest.sample_limit_out_of_range"),
    ],
)
def test_parse_rejects_out_of_range_inputs(overrides: dict[str, Any], code: str) -> None:
    with pytest.raises(InvalidArgument) as exc_info:
        parse_backtest_request(_payload(**overrides))
    assert exc_info.value.code == code


def test_parse_codes_limit_and_empty_list() -> None:
    with pytest.raises(InvalidArgument) as exc_info:
        parse_backtest_request(
            _payload(codes=[f"{600000 + index:06d}" for index in range(MAX_BACKTEST_CODES + 1)])
        )
    assert exc_info.value.code == "screen.backtest.invalid_codes"
    # 空数组等价于不设股票池
    assert parse_backtest_request(_payload(codes=[])).codes is None


def test_parse_natural_span_limit() -> None:
    start = date(2026, 1, 1)
    end = start + timedelta(days=MAX_CALENDAR_SPAN_DAYS)
    request = parse_backtest_request({"start_date": start.isoformat(), "end_date": end.isoformat()})
    assert request.start_date == start and request.end_date == end
    with pytest.raises(InvalidArgument) as exc_info:
        parse_backtest_request(
            {
                "start_date": start.isoformat(),
                "end_date": (end + timedelta(days=1)).isoformat(),
            }
        )
    assert exc_info.value.code == "screen.backtest.range_too_wide"


def test_field_table_needs_and_indicator_columns() -> None:
    assert needed_tables({"close"}) == frozenset({"kline_daily"})
    assert needed_tables({"pct_rank_volume_ratio"}) == frozenset({"fact_valuation"})
    assert needed_tables({"rank_vol_mult_20"}) == frozenset({"fact_indicator_daily"})
    assert needed_tables({"industry"}) == frozenset({"sector_member"})
    assert needs_indicators({"ma20"}) is True
    assert needs_indicators({"rank_box_amp_20"}) is True
    assert needs_indicators({"pct_rank_volume_ratio"}) is False
    assert indicator_columns({"ma20", "close"}) == frozenset({"ma20"})
    assert indicator_columns({"rank_box_amp_20"}) == frozenset({"box_amp_20"})
    assert indicator_columns({"close"}) == frozenset()
    assert needs_cross_ranks({"rank_change_pct_1d"}) is True
    assert needs_cross_ranks({"close"}) is False


# ---------------------------------------------------------------------------
# 领域：情绪分桶
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "bucket"),
    [
        (None, "unknown"),
        (PoolCounts(zt_count=10, zb_count=5, dt_count=0, covered=False), "unknown"),
        (PoolCounts(zt_count=39, zb_count=500, dt_count=0), "冰点"),
        (PoolCounts(zt_count=0, zb_count=0, dt_count=0), "冰点"),
        (PoolCounts(zt_count=40, zb_count=0, dt_count=0), "修复"),
        (PoolCounts(zt_count=50, zb_count=15, dt_count=2), "修复"),  # ratio=0.2308 < 0.30
        (PoolCounts(zt_count=70, zb_count=30, dt_count=2), "震荡"),  # ratio=0.30 边界
        (PoolCounts(zt_count=60, zb_count=40, dt_count=2), "退潮"),  # ratio=0.40 边界
        (PoolCounts(zt_count=89, zb_count=80, dt_count=2), "退潮"),
        (PoolCounts(zt_count=89, zb_count=10, dt_count=2), "修复"),  # ratio=0.101
        (PoolCounts(zt_count=90, zb_count=0, dt_count=2), "高潮"),  # zt>=90 优先于炸板率
        (PoolCounts(zt_count=420, zb_count=10, dt_count=82), "高潮"),
    ],
)
def test_classify_sentiment_boundaries(counts: PoolCounts | None, bucket: str) -> None:
    got, metrics = classify_sentiment(counts)
    assert got == bucket
    assert bucket in SENTIMENT_BUCKETS
    if counts is None or not counts.covered:
        assert metrics == {"zt_count": None, "zb_count": None, "dt_count": None, "zb_rate": None}
    else:
        assert metrics["zt_count"] == counts.zt_count
        assert metrics["zb_count"] == counts.zb_count
        assert metrics["dt_count"] == counts.dt_count
        total = counts.zt_count + counts.zb_count
        assert metrics["zb_rate"] == (round(counts.zb_count / total, 4) if total else None)


# ---------------------------------------------------------------------------
# 领域：前向收益
# ---------------------------------------------------------------------------


_CAL = tuple(date(2026, 11, 2) + timedelta(days=offset) for offset in range(10))
# 2026-11-02 起连续 10 天（只为域函数对齐；日期本身不必是真实交易日）
_SIG = _CAL[0]
_ENTRY = _CAL[1]
_EXIT3 = _CAL[3]


def _bars(**overrides: Any) -> dict[str, dict[date, ForwardBar]]:
    base = {
        _SIG: _b(_SIG, 10.0, 10.0),
        _CAL[1]: _b(_CAL[1], 10.5, 11.0, (5.25, 5.5)),
        _CAL[2]: _b(_CAL[2], 11.5, 11.8, (5.75, 5.9)),
        _CAL[3]: _b(_CAL[3], 11.9, 12.0, (5.95, 7.2)),
    }
    base.update(overrides)
    return {"600001": base}


def test_forward_outcome_adj_basis() -> None:
    source = _Prices(_bars())
    outcome = forward_outcome(
        source, code="600001", name="示例一", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome.status == "ok" and outcome.basis == "adj"
    assert outcome.entry_date == _CAL[1] and outcome.exit_date == _CAL[3]
    assert outcome.ret == pytest.approx(7.2 / 5.25 - 1)


def test_forward_outcome_falls_back_to_raw_without_mixing() -> None:
    bars = _bars()
    # 入场缺复权价 → 两端统一用不复权价（不复权 open 10.5 / close 12.0）
    bars["600001"][_CAL[1]] = _b(_CAL[1], 10.5, 11.0, None)
    source = _Prices(bars)
    outcome = forward_outcome(
        source, code="600001", name="示例一", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome.status == "ok" and outcome.basis == "raw"
    assert outcome.ret == pytest.approx(12.0 / 10.5 - 1)

    # 出场缺复权价 → 同样降级为 raw（不能混用入场 adj_open 与出场 raw close）
    bars2 = _bars()
    bars2["600001"][_CAL[3]] = _b(_CAL[3], 11.9, 12.0, None)
    outcome2 = forward_outcome(
        _Prices(bars2), code="600001", name="示例一", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome2.status == "ok" and outcome2.basis == "raw"
    assert outcome2.ret == pytest.approx(12.0 / 10.5 - 1)


def test_forward_outcome_trading_day_alignment_skips_weekend_and_holiday() -> None:
    source = _Prices(BARS)
    # 2026-11-02（周一）→ T+3 = 2026-11-06（跳过 11-03/04 是交易日、11-05 节假日）
    outcome = forward_outcome(
        source, code="600001", name="示例一", signal_date=D0, calendar=CALENDAR, period=3
    )
    assert outcome.status == "ok"
    assert outcome.entry_date == D1 and outcome.exit_date == D3
    # 2026-11-03（周二）→ T+3 = 2026-11-09（跳过 11-05 节假日、11-07/08 周末）
    outcome2 = forward_outcome(
        source, code="600001", name="示例一", signal_date=D1, calendar=CALENDAR, period=3
    )
    assert outcome2.status == "ok"
    assert outcome2.entry_date == D2 and outcome2.exit_date == D4


def test_forward_outcome_unexecutable_statuses() -> None:
    source = _Prices(BARS)
    cases = [
        ("600003", D0, 2, "entry_no_bar"),  # T+1 停牌
        ("600002", D0, 2, "entry_limit_up"),  # T+1 一字涨停开盘 11.33 = round(10.3*1.1,2)
        ("600004", D0, 3, "exit_no_bar"),  # T+3 无日线
        ("600005", D0, 2, "exit_limit_down"),  # T+2 收盘 9.0 = 跌停价
    ]
    for code, signal, period, status in cases:
        outcome = forward_outcome(
            source,
            code=code,
            name=_NAMES[code],
            signal_date=signal,
            calendar=CALENDAR,
            period=period,
        )
        assert outcome.status == status, (code, period, outcome)
        assert outcome.ret is None
    assert "entry_limit_up" in EXCLUDED_REASONS
    assert set(EXCLUDED_REASONS) == {
        "entry_no_bar",
        "entry_limit_up",
        "exit_no_bar",
        "exit_limit_down",
        "price_missing",
    }


def test_forward_outcome_limit_rates_by_board() -> None:
    bars_gem = {
        "300001": {
            _SIG: _b(_SIG, 10.0, 10.0),
            _CAL[1]: _b(_CAL[1], 12.0, 12.0),  # 创业板 20% 涨停价 12.00
            _CAL[2]: _b(_CAL[2], 12.0, 12.0),
            _CAL[3]: _b(_CAL[3], 12.0, 12.5),
        }
    }
    outcome = forward_outcome(
        _Prices(bars_gem), code="300001", name="创业股", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome.status == "entry_limit_up"

    bars_bse = {
        "830001": {
            _SIG: _b(_SIG, 10.0, 10.0),
            _CAL[1]: _b(_CAL[1], 11.5, 11.5),  # 北交 30% 涨停 13.00，未涨停
            _CAL[2]: _b(_CAL[2], 11.6, 11.8),
            _CAL[3]: _b(_CAL[3], 11.9, 12.0),
        }
    }
    outcome_bse = forward_outcome(
        _Prices(bars_bse), code="830001", name="北交股", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome_bse.status == "ok" and outcome_bse.ret == pytest.approx(12.0 / 11.5 - 1)


def test_forward_outcome_new_listing_no_limit_band() -> None:
    # 上市首 5 个交易日无涨跌幅：即使开盘 +20% 也不算涨停无法买入
    bars = {
        "688001": {
            _SIG: _b(_SIG, 10.0, 10.0),
            _CAL[1]: _b(_CAL[1], 12.0, 12.5),
            _CAL[2]: _b(_CAL[2], 12.6, 12.8),
            _CAL[3]: _b(_CAL[3], 12.9, 13.0),
        }
    }
    source = _Prices(bars, listed={"688001": _SIG})
    outcome = forward_outcome(
        source, code="688001", name="新股", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome.status == "ok"
    assert outcome.ret == pytest.approx(13.0 / 12.0 - 1)


def test_forward_outcome_pending_and_price_missing() -> None:
    bars = _bars()
    source = _Prices(bars)
    # 日历不足到 T+5 → pending，不算 0
    pending = forward_outcome(
        source, code="600001", name="示例一", signal_date=_SIG, calendar=_CAL[:5], period=5
    )
    assert pending.status == "pending" and pending.ret is None
    assert pending.entry_date == _CAL[1] and pending.exit_date is None
    # 信号日不在日历 → pending
    assert (
        forward_outcome(
            source,
            code="600001",
            name="示例一",
            signal_date=date(2026, 10, 1),
            calendar=_CAL,
            period=1,
        ).status
        == "pending"
    )
    # 入场缺开盘价 → price_missing
    bars_open_none = _bars()
    bars_open_none["600001"][_CAL[1]] = _b(_CAL[1], None, 11.0)
    assert (
        forward_outcome(
            _Prices(bars_open_none),
            code="600001",
            name="示例一",
            signal_date=_SIG,
            calendar=_CAL,
            period=3,
        ).status
        == "price_missing"
    )
    # 没有信号日之前的收盘价（无法判涨停）→ price_missing
    bars_no_prev = {"600001": {d: bars["600001"][d] for d in bars["600001"] if d > _SIG}}
    assert (
        forward_outcome(
            _Prices(bars_no_prev),
            code="600001",
            name="示例一",
            signal_date=_SIG,
            calendar=_CAL,
            period=3,
        ).status
        == "price_missing"
    )
    # 出场缺收盘价 → price_missing
    bars_close_none = _bars()
    bars_close_none["600001"][_CAL[3]] = _b(_CAL[3], 11.9, None)
    assert (
        forward_outcome(
            _Prices(bars_close_none),
            code="600001",
            name="示例一",
            signal_date=_SIG,
            calendar=_CAL,
            period=3,
        ).status
        == "price_missing"
    )


def test_summarize_returns_empty_and_median() -> None:
    assert summarize_returns([]) == {
        "valid": 0,
        "win_rate": None,
        "avg_return": None,
        "median_return": None,
    }
    summary = summarize_returns([0.0, 0.1, -0.05, 0.02])
    assert summary["valid"] == 4
    assert summary["win_rate"] == 0.5  # 0.0 不算胜
    assert summary["avg_return"] == pytest.approx(0.0175)
    assert summary["median_return"] == pytest.approx(0.01)


# ---------------------------------------------------------------------------
# 用例：固定 fixture 全链路
# ---------------------------------------------------------------------------


async def test_backtest_days_forward_returns_sentiment_and_read_only() -> None:
    market = FakeMarket()
    payload = _payload(
        where={
            "and": [
                {"field": "change_pct_1d", "op": ">", "value": 0.02},
                {"field": "is_st", "op": "=", "value": False},
            ]
        },
        include=["turnover_rate"],
        order_by=[{"field": "change_pct_1d", "dir": "desc"}],
    )
    body = await _execute(market, payload)
    fact = body["fact"]

    assert body["gap"] is None
    assert "T+1" in body["evidence"] and "T+N" in body["evidence"]
    # as_of 取最后一个用到的数据日（11-03 后第 3 个交易日 11-09）15:30，不用 now()
    assert body["as_of"].startswith("2026-11-09T15:30:00")

    # 只读：只调日历 + 分块装载，各一次
    assert market.calendar_calls == [(START, END)]
    assert len(market.requests) == 1
    sent = market.requests[0]
    assert sent.signal_dates == (D0, D1)
    assert sent.forward_days == (2, 3)
    assert sent.needed_tables == frozenset({"kline_daily", "securities"})
    assert sent.needs_indicators is False and sent.needs_cross_ranks is False

    assert fact["range"] == {
        "start_date": D0.isoformat(),
        "end_date": D1.isoformat(),
        "first_signal_date": D0.isoformat(),
        "last_signal_date": D1.isoformat(),
        "signal_days": 2,
        "universe_evaluated_rows": 10,
        "code_filter": None,
    }
    assert fact["forward"]["periods"] == [2, 3]
    assert fact["pagination"] == {"page": 1, "page_size": 20, "total": 2, "total_pages": 1}

    days = fact["days"]
    assert [day["trade_date"] for day in days] == [D0.isoformat(), D1.isoformat()]

    day0, day1 = days
    # 情绪分桶来自固定 fixture 池计数（不用 emotion_daily.sentiment）
    assert day0["sentiment"] == "高潮"
    assert day0["sentiment_metrics"]["zt_count"] == 100
    assert day0["sentiment_metrics"]["zb_rate"] == pytest.approx(0.0909)
    assert day1["sentiment"] == "修复"
    assert day1["sentiment_metrics"]["dt_count"] is None

    # 无未来函数：11-02 行用 11-02 当天收盘（不是之后日期），停牌票不命中
    assert day0["universe_count"] == 5 and day0["matched_count"] == 5
    assert day0["sample_codes"] == ["600001", "600002", "600005", "600003", "600004"]
    assert day0["samples_truncated"] is False
    first_sample = day0["samples"][0]
    assert first_sample["code"] == "600001" and first_sample["close"] == 10.5
    assert first_sample["turnover_rate"] == 0.03
    fwd = first_sample["forward"]
    assert fwd["2"] == {
        "status": "ok",
        "return": pytest.approx(5.75 / 5.3 - 1, abs=1e-6),
        "basis": "adj",
        "entry_date": D1.isoformat(),
        "exit_date": D2.isoformat(),
    }
    assert fwd["3"]["status"] == "ok" and fwd["3"]["basis"] == "adj"
    assert fwd["3"]["exit_date"] == D3.isoformat()
    assert fwd["3"]["return"] == pytest.approx(6.0 / 5.3 - 1, abs=1e-6)

    # 各样本的不可成交/缺数据状态（绝不当 0）
    by_code0 = {sample["code"]: sample for sample in day0["samples"]}
    assert by_code0["600002"]["forward"]["2"]["status"] == "entry_limit_up"
    assert by_code0["600002"]["forward"]["2"]["return"] is None
    assert by_code0["600003"]["forward"]["2"]["status"] == "entry_no_bar"
    assert by_code0["600004"]["forward"]["3"]["status"] == "exit_no_bar"
    assert by_code0["600005"]["forward"]["2"]["status"] == "exit_limit_down"
    # 600005 T+3 有效但收跌（raw 口径 -2%）
    assert by_code0["600005"]["forward"]["3"]["status"] == "ok"
    assert by_code0["600005"]["forward"]["3"]["basis"] == "raw"
    assert by_code0["600005"]["forward"]["3"]["return"] == pytest.approx(9.5 / 9.8 - 1, abs=1e-6)
    # 600004 T+2 有效（raw 口径）
    assert by_code0["600004"]["forward"]["2"]["status"] == "ok"
    assert by_code0["600004"]["forward"]["2"]["basis"] == "raw"

    # 11-03：停牌票 600003 不命中（change_pct_1d 为 null，不按 0 算）
    assert day1["universe_count"] == 5 and day1["matched_count"] == 3
    assert day1["sample_codes"] == ["600002", "600001", "600004"]
    assert day1["samples"][0]["close"] == 11.33

    summary = fact["summary"]
    assert summary["signal_days_total"] == 2
    assert summary["signal_days_with_hits"] == 2
    assert summary["matched_total"] == 8
    assert summary["empty_reason"] is None
    assert summary["missing_by_field"] == {"change_pct_1d": 1, "is_st": 0}

    p2 = summary["by_forward"]["2"]
    assert p2["samples"] == 8
    assert p2["valid"] == 4 and p2["pending"] == 0 and p2["excluded"] == 4
    assert p2["samples"] == p2["valid"] + p2["pending"] + p2["excluded"]
    assert p2["excluded_by_reason"] == {
        "entry_no_bar": 1,
        "entry_limit_up": 1,
        "exit_no_bar": 1,
        "exit_limit_down": 1,
        "price_missing": 0,
    }
    assert p2["win_rate"] == pytest.approx(1.0)
    assert p2["avg_return"] == pytest.approx(0.060431, abs=1e-6)
    assert p2["median_return"] == pytest.approx(0.06228, abs=1e-6)
    assert p2["price_basis"] == {"adj": 2, "raw": 2}

    gao2 = p2["by_sentiment"]["高潮"]
    assert gao2["samples"] == 5 and gao2["valid"] == 2 and gao2["excluded"] == 3
    assert gao2["win_rate"] == pytest.approx(1.0)
    assert gao2["avg_return"] == pytest.approx(0.058582, abs=1e-6)
    assert gao2["median_return"] == pytest.approx(0.058582, abs=1e-6)
    xiu2 = p2["by_sentiment"]["修复"]
    assert xiu2["samples"] == 3 and xiu2["valid"] == 2 and xiu2["excluded"] == 1
    assert xiu2["avg_return"] == pytest.approx(0.06228, abs=1e-6)
    for bucket in ("冰点", "退潮", "震荡", "unknown"):
        empty = p2["by_sentiment"][bucket]
        assert empty["samples"] == 0 and empty["valid"] == 0
        assert empty["win_rate"] is None and empty["avg_return"] is None
        assert empty["median_return"] is None
        assert empty["excluded_by_reason"] == {reason: 0 for reason in EXCLUDED_REASONS}

    p3 = summary["by_forward"]["3"]
    assert p3["samples"] == 8 and p3["valid"] == 5 and p3["excluded"] == 3
    assert p3["excluded_by_reason"] == {
        "entry_no_bar": 1,
        "entry_limit_up": 1,
        "exit_no_bar": 1,
        "exit_limit_down": 0,
        "price_missing": 0,
    }
    assert p3["win_rate"] == pytest.approx(0.8)
    assert p3["avg_return"] == pytest.approx(0.064008, abs=1e-6)
    assert p3["median_return"] == pytest.approx(0.06087, abs=1e-6)
    assert p3["price_basis"] == {"adj": 2, "raw": 3}
    gao3 = p3["by_sentiment"]["高潮"]
    assert gao3["win_rate"] == pytest.approx(0.5)
    assert gao3["avg_return"] == pytest.approx(0.050732, abs=1e-6)
    xiu3 = p3["by_sentiment"]["修复"]
    assert xiu3["valid"] == 3 and xiu3["win_rate"] == pytest.approx(1.0)
    assert xiu3["avg_return"] == pytest.approx(0.072858, abs=1e-6)
    assert xiu3["median_return"] == pytest.approx(0.06087, abs=1e-6)

    assert fact["sentiment"]["day_counts"]["高潮"] == 1
    assert fact["sentiment"]["day_counts"]["修复"] == 1
    assert fact["sentiment"]["days_with_hits"]["修复"] == 1
    assert fact["query"]["used_fields"] == ["change_pct_1d", "is_st"]
    assert fact["query"]["conditions"][0]["field"] == "change_pct_1d"
    assert fact["fields_scope"]["supported_count"] == 107
    assert fact["fields_scope"]["unsupported_count"] == 0


async def test_backtest_pagination_and_sample_limit() -> None:
    market = FakeMarket()
    payload = _payload(
        where={"field": "change_pct_1d", "op": ">", "value": 0.02},
        order_by=[{"field": "change_pct_1d", "dir": "desc"}],
        limit=1,
        offset=1,
        sample_limit=1,
    )
    fact = (await _execute(market, payload))["fact"]
    assert fact["pagination"] == {"page": 2, "page_size": 1, "total": 2, "total_pages": 2}
    assert [day["trade_date"] for day in fact["days"]] == [D1.isoformat()]
    day = fact["days"][0]
    assert day["matched_count"] == 3
    assert day["sample_codes"] == ["600002"]
    assert len(day["samples"]) == 1
    assert day["samples_truncated"] is True
    # 截断的只是明细/分页的只是 days；统计仍覆盖整段区间的全部命中（8 条）
    p2 = fact["summary"]["by_forward"]["2"]
    assert p2["samples"] == 8 and p2["valid"] == 4 and p2["excluded"] == 4

    fact0 = (
        await _execute(
            FakeMarket(),
            _payload(
                where={"field": "change_pct_1d", "op": ">", "value": 0.02},
                sample_limit=0,
            ),
        )
    )["fact"]
    day0 = fact0["days"][0]
    assert day0["sample_codes"] == [] and day0["samples"] == []
    assert day0["samples_truncated"] is True
    assert fact0["summary"]["by_forward"]["2"]["samples"] == 8


async def test_backtest_empty_filters_and_universe() -> None:
    # 条件过严：有横截面、叶值可观测，但无人命中
    market = FakeMarket()
    fact = (await _execute(market, _payload(where={"field": "close", "op": ">", "value": 1000})))[
        "fact"
    ]
    assert fact["summary"]["matched_total"] == 0
    assert fact["summary"]["empty_reason"] == "filter.too_strict"
    assert fact["summary"]["missing_by_field"] == {"close": 0}
    p2 = fact["summary"]["by_forward"]["2"]
    assert p2["samples"] == 0 and p2["valid"] == 0
    assert p2["win_rate"] is None and p2["avg_return"] is None and p2["median_return"] is None
    assert all(day["matched_count"] == 0 for day in fact["days"])

    # 空横截面（没有 active 证券）
    fact_empty = (await _execute(FakeMarket(rows_builder=lambda _day: []), _payload()))["fact"]
    assert fact_empty["summary"]["empty_reason"] == "universe.empty"
    assert fact_empty["range"]["universe_evaluated_rows"] == 0
    assert fact_empty["days"][0]["universe_count"] == 0

    # 条件字段全为 null（数据未就绪，不把 null 当 0 命中）
    def _null_change(_day: date) -> list[dict[str, Any]]:
        return [{"code": "600001", "name": "示例一", "change_pct_1d": None, "is_st": False}]

    fact_null = (
        await _execute(
            FakeMarket(rows_builder=_null_change),
            _payload(where={"field": "change_pct_1d", "op": ">", "value": 0.02}),
        )
    )["fact"]
    assert fact_null["summary"]["empty_reason"] == "data.not_ready"
    assert fact_null["summary"]["missing_by_field"] == {"change_pct_1d": 2}


async def test_backtest_field_and_indicator_unavailable() -> None:
    with pytest.raises(InvalidArgument) as exc_info:
        await RunScreenBacktest(FakeMarket(availability={"kline_daily": False})).execute(
            _payload(where={"field": "change_pct_1d", "op": ">", "value": 0.0})
        )
    assert exc_info.value.code == "screen.field_unavailable"
    assert exc_info.value.detail["table"] == "kline_daily"

    # 用到物化指标但当日未物化 → indicator.not_ready（不静默当空）
    with pytest.raises(InvalidArgument) as exc_ind:
        await RunScreenBacktest(FakeMarket(indicators_ready=False, ma20=9.5)).execute(
            _payload(where={"field": "close", "op": ">", "expr": "ma20", "value": 1.0})
        )
    assert exc_ind.value.code == "indicator.not_ready"
    assert "ma20" in exc_ind.value.detail["fields"]

    # 物化指标可用：按需读 indicator 列，命中条件版本
    market = FakeMarket(ma20=9.5)
    fact = (
        await _execute(
            market,
            _payload(where={"field": "close", "op": ">", "expr": "ma20", "value": 1.0}),
        )
    )["fact"]
    assert market.requests[0].needs_indicators is True
    assert market.requests[0].indicator_columns == frozenset({"ma20"})
    # 11-02 四只；11-03 四只（600003 停牌但仍带最后收盘 10.25，与 screen_query 口径一致）
    assert fact["summary"]["matched_total"] == 8

    # 截面排名字段：要求 needs_cross_ranks，并在当日截面内计算
    market_rank = FakeMarket()
    fact_rank = (
        await _execute(
            market_rank,
            _payload(where={"field": "rank_change_pct_1d", "op": ">=", "value": 1}),
        )
    )["fact"]
    assert market_rank.requests[0].needs_cross_ranks is True
    # 11-02 五只都有值；11-03 停牌票 change 为 null → 排名 null 不命中
    assert fact_rank["summary"]["matched_total"] == 9
    assert fact_rank["summary"]["missing_by_field"] == {"rank_change_pct_1d": 1}


async def test_backtest_codes_pool_is_passed_to_market() -> None:
    market = FakeMarket()
    fact = (await _execute(market, _payload(codes=["sh600001", "600002.sz"])))["fact"]
    assert market.requests[0].codes == ("600001", "600002")
    assert fact["range"]["code_filter"] == ["600001", "600002"]


async def test_backtest_errors_and_timeout() -> None:
    # 空日历
    with pytest.raises(InvalidArgument) as exc_info:
        await RunScreenBacktest(FakeMarket(calendar=())).execute(_payload())
    assert exc_info.value.code == "screen.backtest.no_trading_days"

    # 区间内无交易日（周末）
    with pytest.raises(InvalidArgument) as exc_week:
        await RunScreenBacktest(FakeMarket()).execute(
            {"start_date": "2026-11-07", "end_date": "2026-11-08"}
        )
    assert exc_week.value.code == "screen.backtest.no_trading_days"

    # 交易日数超上限
    many = tuple(date(2026, 1, 5) + timedelta(days=offset) for offset in range(MAX_SIGNAL_DAYS + 5))
    with pytest.raises(InvalidArgument) as exc_many:
        await RunScreenBacktest(FakeMarket(calendar=many)).execute(
            {"start_date": many[0].isoformat(), "end_date": many[-1].isoformat()}
        )
    assert exc_many.value.code == "screen.backtest.range_too_wide"
    assert exc_many.value.detail["max_signal_days"] == MAX_SIGNAL_DAYS

    # 某信号日没有横截面
    with pytest.raises(InvalidArgument) as exc_none:
        await RunScreenBacktest(FakeMarket(none_days=frozenset({D0}))).execute(_payload())
    assert exc_none.value.code == "screen.backtest.day_unavailable"

    # 命中总数超保护上限
    with pytest.raises(InvalidArgument) as exc_many_samples:
        await RunScreenBacktest(FakeMarket(), max_matched_samples=3).execute(_payload())
    assert exc_many_samples.value.code == "screen.backtest.too_many_samples"

    # 超时保护：抛 503 领域错误，不返回半截结果
    with pytest.raises(ScreenBacktestTimeout) as exc_timeout:
        await RunScreenBacktest(FakeMarket(sleep_calendar=0.05), timeout_seconds=0.01).execute(
            _payload()
        )
    assert exc_timeout.value.code == "screen.backtest.timeout"
    assert exc_timeout.value.http_status == 503

    # 构造参数校验
    with pytest.raises(InvalidArgument):
        RunScreenBacktest(FakeMarket(), timeout_seconds=0)
    with pytest.raises(InvalidArgument):
        RunScreenBacktest(FakeMarket(), max_matched_samples=0)


async def test_backtest_missing_sentiment_pool_is_unknown() -> None:
    market = FakeMarket(pool_counts={})
    fact = (await _execute(market, _payload()))["fact"]
    for day in fact["days"]:
        assert day["sentiment"] == "unknown"
        assert day["sentiment_metrics"] == {
            "zt_count": None,
            "zb_count": None,
            "dt_count": None,
            "zb_rate": None,
        }
    summary = fact["summary"]["by_forward"]["2"]
    assert summary["by_sentiment"]["unknown"]["samples"] == 10
    assert summary["by_sentiment"]["高潮"]["samples"] == 0
    assert fact["sentiment"]["day_counts"]["unknown"] == 2


# ---------------------------------------------------------------------------
# 基础设施纯部件（不连库）
# ---------------------------------------------------------------------------


def test_chunk_price_source_reads_exact_days_and_previous_close() -> None:
    rows = [
        SimpleNamespace(open=10.0, close=10.2, adj_open=5.0, adj_close=5.1),
        # 中间停牌一天（D1 无日线）
        SimpleNamespace(open=10.5, close=10.8, adj_open=None, adj_close=None),
    ]
    dates = [D0, D2]
    source = _ChunkPriceSource(
        bars={"600001": rows},
        dates={"600001": dates},
        listed={"600001": date(2020, 1, 1)},
    )
    bar = source.bar("600001", D0)
    assert bar is not None and bar.open == 10.0 and bar.adj_open == 5.0
    assert source.bar("600001", D1) is None  # 停牌日无 bar
    assert source.bar("600001", D3) is None
    assert source.bar("000000", D0) is None
    # 严格早于 before 的最近收盘（T+1 停牌后复牌用停牌前收盘）
    assert source.previous_close("600001", D2) == pytest.approx(10.2)
    assert source.previous_close("600001", D1) == pytest.approx(10.2)
    assert source.previous_close("600001", D0) is None
    assert source.listed_date("600001") == date(2020, 1, 1)
    assert source.listed_date("000000") is None


def test_sparse_indicator_returns_none_for_unselected_columns() -> None:
    raw = SimpleNamespace(trade_date=D0, code="600001", ma20=9.5)
    sparse = _SparseIndicator(raw)
    assert sparse.ma20 == 9.5
    assert sparse.trade_date == D0
    assert getattr(sparse, "vol_mult_20", None) is None


async def test_repository_calendar_is_read_only_select_and_cached() -> None:
    class _Result:
        def scalars(self) -> _Result:
            return self

        def all(self) -> list[date]:
            return [D0, D1, D2]

    class _Session:
        def __init__(self) -> None:
            self.statements: list[Any] = []

        async def execute(self, statement: Any) -> _Result:
            self.statements.append(statement)
            return _Result()

    session = _Session()
    market = SqlScreenBacktestMarket(session)
    got = await market.calendar(START, END)
    assert got == (D0, D1, D2)
    assert len(session.statements) == 1
    statement = session.statements[0]
    assert isinstance(statement, Select)  # 只读：只发 SELECT
    params = statement.compile().params
    # 日历查询带两侧 90 自然日缓冲
    assert (START - timedelta(days=90)) in params.values()
    assert (END + timedelta(days=90)) in params.values()
    # 第二次调用走缓存，不重查
    assert await market.calendar(START, END) == (D0, D1, D2)
    assert len(session.statements) == 1


def test_forward_outcome_is_pure_and_does_not_mutate_inputs() -> None:
    bars = _bars()
    before = {code: dict(series) for code, series in bars.items()}
    outcome: ForwardOutcome = forward_outcome(
        _Prices(bars), code="600001", name="示例一", signal_date=_SIG, calendar=_CAL, period=3
    )
    assert outcome.status == "ok"
    assert bars == before
