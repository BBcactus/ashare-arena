"""盘中实时选股（screen_query `live=true`）：纯覆盖计算、时段闸门、DSL code 过滤与快照缓存。

离线部分覆盖：
- `live_screen_overlay.apply_live_overlay` 的 P1 计算（量比、箱体、box_days、截面排名、
  缺值/次新/停牌不伪造、板块字段保留、custom amp_cap）；
- `screen_dsl` 的 `live` 校验与 `code` 过滤（归一化 + ops）；
- `ScreenQuery` live 分支的端口/时段/交易日/stale/不支持字段/展示标记与 `fact.live`；
- 东财快照解析开高低 + `GetLiveScreenQuotes` TTL/single-flight；
- 真库只读探针：`SqlScreenMarket.load_live_base` 仅 SELECT，不写日线事实表。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, event, func, select, text

from app.analysis.application.limit_up_history_query import LimitUpHistoryFacts
from app.analysis.application.live_screen_overlay import (
    apply_live_overlay,
    ensure_live_fields_supported,
    live_field_supported,
    quote_as_of,
    quotes_stale,
)
from app.analysis.application.screen_query import (
    LimitUpConstraint,
    ScreenMarketPort,
    ScreenQuery,
    ScreenUniverse,
    SectorScope,
)
from app.analysis.domain.indicators import Bar
from app.analysis.domain.screen_dsl import evaluate, override_key, parse
from app.analysis.domain.screen_fields import P0_FIELD_NAMES
from app.analysis.infrastructure.screen_repository import SqlScreenMarket
from app.marketdata.application.get_live_screen_quotes import GetLiveScreenQuotes
from app.marketdata.domain.models import LiveScreenQuote, LiveScreenQuoteBatch
from app.marketdata.infrastructure import models as md
from app.marketdata.infrastructure.eastmoney import parse_live_screen_row
from app.shared.infra.calendar import NoTradingDayError
from app.shared.infra.db import get_engine, session_scope
from app.shared.kernel.errors import DataUnavailable, InvalidArgument

CN = timezone(timedelta(hours=8))
PREV_DAY = date(2026, 12, 18)  # 周五
LIVE_DAY = date(2026, 12, 21)  # 周一
MOMENT = datetime(2026, 12, 21, 10, 0, tzinfo=CN)
QUOTE_AS_OF = MOMENT - timedelta(seconds=30)
SECTOR_AS_OF = MOMENT - timedelta(seconds=60)


# ---------------------------------------------------------------------------
# 测试数据与假端口
# ---------------------------------------------------------------------------


def _history(count: int = 20) -> tuple[Bar, ...]:
    """T-1 及之前的日线：pos0 起 amp 0.05/0.06/0.08 后 pos3 振幅 0.5625 断开。"""
    days = [PREV_DAY - timedelta(days=offset) for offset in range(count)][::-1]
    bars: list[Bar] = []
    for day in days:
        pos = (PREV_DAY - day).days  # 0 = T-1, 1 = T-2, ...
        if pos == 0:
            high, low = 10.5, 10.0
        elif pos == 1:
            high, low = 10.6, 10.0
        elif pos == 2:
            high, low = 10.8, 10.0
        elif pos == 3:
            high, low = 12.5, 8.0
        else:
            high, low = 10.1, 9.9
        bars.append(Bar(day, high, low, 10.0, 1000.0))
    return tuple(bars)


def _base_row(code: str = "600001", **extra: Any) -> dict[str, Any]:
    return {
        "code": code,
        "name": "示例股份",
        "board": "main",
        "industry": "银行",
        "concept": [],
        "concept_count": 0,
        "in_dynamic_sector": False,
        "is_st": False,
        "is_limit_up": False,
        "is_limit_down": False,
        "is_suspended": False,
        "float_share": 1000.0,
        "list_days": 100,
        "close": 10.0,
        "open": 10.0,
        "high": 10.2,
        "low": 9.8,
        "prev_close": 10.0,
        "change_pct_1d": 0.0,
        "volume": 900.0,
        "amount": 9000.0,
        "turnover_rate": 0.9,
        "volume_ratio": 1.1,
        "pe_ttm": 8.5,
        "main_net": 123.0,
        "sector_change_pct": 0.02,
        "sector_zt_count": 5,
        # 底行（T-1）残留的 P1 物化值：live 必须清掉重算，不能冒充今日。
        "vol_mult_20": 9.9,
        "box_high_20": 1.0,
        "box_low_20": 0.5,
        "box_amp_20": 0.9,
        "box_days_20": 99,
        **extra,
    }


def _quote(
    code: str = "600001",
    *,
    price: str = "11.00",
    change_pct: str = "0.1000",
    volume: int | None = 1500,
    amount: str = "16500",
    volume_ratio: str = "1.5",
    open_price: str | None = "10.50",
    high: str | None = "11.20",
    low: str | None = "10.40",
    as_of: datetime | None = QUOTE_AS_OF,
) -> LiveScreenQuote:
    return LiveScreenQuote(
        code=code,
        name="示例股份",
        price=Decimal(price),
        change_pct=Decimal(change_pct),
        prev_close=Decimal("10.00"),
        volume=volume,
        amount=Decimal(amount),
        volume_ratio=Decimal(volume_ratio) if volume_ratio is not None else None,
        as_of=as_of,
        open=Decimal(open_price) if open_price is not None else None,
        high=Decimal(high) if high is not None else None,
        low=Decimal(low) if low is not None else None,
    )


class FakeLiveMarket(ScreenMarketPort):
    """live 只用 `load_live_base`；记录参数，返回 T-1 行 + 历史 Bar。"""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        history: dict[str, tuple[Bar, ...]] | None = None,
        sector_status: str | None = None,
        sector_as_of: datetime | None = None,
        availability: dict[str, bool] | None = None,
    ) -> None:
        self.rows = rows
        self.history = (
            history if history is not None else {r["code"]: _history() for r in rows}
        )
        self.sector_status = sector_status
        self.sector_as_of = sector_as_of
        self.availability = availability or {
            "securities": True,
            "kline_daily": True,
            "fact_indicator_daily": False,
            "sector_member": True,
            "sector_flow_daily": True,
            "sector_daily": True,
        }
        self.live_calls: list[dict[str, Any]] = []
        self.load_calls: list[Any] = []

    async def resolve_trade_date(self, requested: date | None) -> date | None:
        raise AssertionError("live 不应走盘后 resolve_trade_date")

    async def load(self, *args: Any, **kwargs: Any) -> ScreenUniverse | None:
        self.load_calls.append((args, kwargs))
        raise AssertionError("live 不应走盘后 load")

    async def load_live_base(
        self,
        live_day: date,
        prev_trade_date: date,
        *,
        sector: SectorScope | None = None,
        box_days_caps: dict[str, float] | None = None,
        now: datetime | None = None,
    ) -> ScreenUniverse | None:
        self.live_calls.append(
            {
                "live_day": live_day,
                "prev_trade_date": prev_trade_date,
                "sector": sector,
                "box_days_caps": box_days_caps,
                "now": now,
            }
        )
        return ScreenUniverse(
            trade_date=live_day,
            is_exact_date=True,
            rows=[dict(row) for row in self.rows],
            availability=dict(self.availability),
            data_version="livebase",
            indicators_ready=False,
            history_bars=self.history,
            live_sector_status=self.sector_status,
            live_sector_as_of=self.sector_as_of,
        )


class FakeQuotes:
    def __init__(self, rows: list[LiveScreenQuote]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, ...]] = []

    async def execute(self, codes: Any) -> LiveScreenQuoteBatch:
        requested = tuple(str(code) for code in codes)
        self.calls.append(requested)
        present = {q.code for q in self.rows}
        return LiveScreenQuoteBatch(
            rows=list(self.rows),
            requested=len(requested),
            failed_batches=0,
            empty_codes=tuple(c for c in requested if c not in present),
            as_of_stats=(self.rows[0].as_of,) if self.rows else (),
        )


class FakeCalendar:
    def __init__(
        self,
        *,
        trading: bool = True,
        prev_day: date = PREV_DAY,
        error: Exception | None = None,
        prev_error: Exception | None = None,
    ) -> None:
        self.trading = trading
        self.prev_day = prev_day
        self.error = error
        self.prev_error = prev_error

    async def get_calendar(self) -> FakeCalendar:
        if self.error is not None:
            raise self.error
        return self

    def is_trading_day(self, day: date, *, today: date | None = None) -> bool:
        return self.trading

    def prev_trading_day(self, day: date) -> date:
        if self.prev_error is not None:
            raise self.prev_error
        return self.prev_day


# ---------------------------------------------------------------------------
# 纯内存覆盖：P1 计算
# ---------------------------------------------------------------------------


async def test_overlay_computes_live_p1_from_history_and_quote() -> None:
    row = _base_row()
    result = apply_live_overlay(
        [row],
        {"600001": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[_quote()],
        box_days_caps={"box_days_20": 0.08},
    )
    live = result.rows[0]
    # 实时价量覆盖
    assert live["close"] == 11.0
    assert live["open"] == 10.5
    assert live["high"] == 11.2
    assert live["low"] == 10.4
    assert live["prev_close"] == 10.0
    assert live["change_pct_1d"] == pytest.approx(0.10)
    assert live["volume"] == 1500
    assert live["amount"] == pytest.approx(16500.0)
    assert live["turnover_rate"] == pytest.approx(1.5)
    assert live["amplitude"] == pytest.approx(0.08)
    assert live["gap_pct"] == pytest.approx(0.05)
    assert live["float_cap"] == pytest.approx(11000.0)
    assert live["is_limit_up"] is True
    assert live["is_limit_down"] is False
    assert live["is_suspended"] is False
    assert live["list_days"] == 103  # 100 + (live_day - prev_day).days
    # P1：同一份 compute_indicators（历史 Bar + 今日合成 Bar）
    assert live["vol_mult_20"] == pytest.approx(1.5)
    assert live["box_high_20"] == pytest.approx(12.5)
    assert live["box_low_20"] == pytest.approx(8.0)
    assert live["box_amp_20"] == pytest.approx(0.5625)
    assert live["box_days_20"] == 3  # pos0/1/2 连续三根 < 0.15
    assert live[override_key("box_days_20", 0.08)] == 2
    assert live["ma5"] == pytest.approx(10.2)
    assert live["vol_ma20"] == pytest.approx(1025.0)
    assert live["up_from_low_20"] == pytest.approx(0.10)
    # drawdown_from_high 的 series 是 high：今日 high 11.2 / 20 日最高 12.5 - 1
    assert live["drawdown_from_high_20"] == pytest.approx(-0.104)
    assert live["change_pct_20d"] == pytest.approx(0.10)
    # 不支持字段被清空；板块聚合字段（由 T-1 底/板块装载）保留
    assert live["pe_ttm"] is None
    assert live["main_net"] is None
    assert live["sector_zt_count"] is None
    assert live["sector_change_pct"] == pytest.approx(0.02)
    # 截面排名（单票也给出名次）
    assert live["rank_vol_mult_20"] == 1
    assert live["pct_rank_vol_mult_20"] == pytest.approx(1.0)
    # 覆盖元数据
    assert result.quote_as_of == QUOTE_AS_OF
    assert result.gaps == ()
    assert result.coverage["requested"] == 1
    assert result.coverage["quotes"] == 1
    assert result.coverage["missing_quotes"] == 0
    assert result.coverage["stale_quotes"] == 0
    assert result.coverage["ratio"] == 1.0


async def test_overlay_box_days_and_insufficient_history() -> None:
    # 只有 2 根历史：box 需 20 根 → null；量比需 21 根 → null；
    # box_days 仍按可得连续窗口真实计数（不伪造 20）
    short = _history(2)
    short_live = apply_live_overlay(
        [_base_row()],
        {"600001": short},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[_quote()],
    ).rows[0]
    assert short_live["box_high_20"] is None
    assert short_live["box_low_20"] is None
    assert short_live["box_amp_20"] is None
    assert short_live["vol_mult_20"] is None
    assert short_live["box_days_20"] == 2  # pos0 0.05、pos1 0.06 均 < 0.15
    # 无历史（新股）：全部 null/0 且不伪造
    fresh = apply_live_overlay(
        [_base_row("600002")],
        {},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[_quote("600002")],
    ).rows[0]
    assert fresh["box_high_20"] is None
    assert fresh["box_low_20"] is None
    assert fresh["box_amp_20"] is None
    assert fresh["vol_mult_20"] is None
    assert fresh["box_days_20"] == 0


async def test_overlay_missing_quote_clears_values_and_marks_missing() -> None:
    result = apply_live_overlay(
        [_base_row(), _base_row("600002")],
        {"600001": _history(), "600002": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[_quote("600001")],
    )
    missing = result.rows[1]
    assert missing["_live_quote_missing"] is True
    assert missing["is_suspended"] is True
    assert missing["close"] is None
    assert missing["volume"] is None
    assert missing["vol_mult_20"] is None
    assert missing["box_high_20"] is None
    assert missing["box_days_20"] is None
    assert missing["pe_ttm"] is None
    assert result.coverage["missing_quotes"] == 1
    assert result.coverage["quotes"] == 1

    failed = apply_live_overlay(
        [_base_row("600001")],
        {"600001": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[],
        failed_batches=1,
    )
    assert failed.rows[0]["_live_quote_missing"] is True
    assert failed.rows[0]["is_suspended"] is None  # 批次失败 ≠ 停牌
    assert "screen.live.quotes_partial" in failed.gaps


async def test_overlay_missing_volume_and_high_does_not_fake_values() -> None:
    no_volume = apply_live_overlay(
        [_base_row()],
        {"600001": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[_quote(volume=None)],
    ).rows[0]
    assert no_volume["volume"] is None
    assert no_volume["turnover_rate"] is None
    assert no_volume["vol_mult_20"] is None
    assert no_volume["vol_ma20"] is None
    assert no_volume["ma5"] is not None  # 价格类仍可算
    assert no_volume["up_from_low_20"] == pytest.approx(0.10)

    no_high = apply_live_overlay(
        [_base_row()],
        {"600001": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=[_quote(high=None)],
    ).rows[0]
    assert no_high["high"] is None
    assert no_high["amplitude"] is None
    assert no_high["drawdown_from_high_20"] is None
    assert no_high["box_high_20"] == pytest.approx(12.5)
    assert no_high["gap_pct"] == pytest.approx(0.05)


async def test_overlay_flags_stale_quotes_and_cross_rank() -> None:
    stale_as_of = MOMENT - timedelta(seconds=300)
    stale_quotes = [_quote("600001", as_of=stale_as_of)]
    n_asof, n_stale = quotes_stale(stale_quotes, now=MOMENT)
    assert (n_asof, n_stale) == (1, 1)
    assert quote_as_of(stale_quotes) == stale_as_of
    result = apply_live_overlay(
        [_base_row("600001")],
        {"600001": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=stale_quotes,
    )
    assert result.rows[0]["_live_quote_stale"] is True
    assert "screen.live.quote_stale_partial" in result.gaps
    assert result.coverage["stale_quotes"] == 1

    # 两票截面排名：量比/量能倍数按全市场实时值降序
    rows = [_base_row("600001"), _base_row("600011")]
    quotes = [_quote("600001"), _quote("600011", volume=500, volume_ratio="1.2")]
    ranked = apply_live_overlay(
        rows,
        {"600001": _history(), "600011": _history()},
        live_day=LIVE_DAY,
        prev_trade_date=PREV_DAY,
        now=MOMENT,
        quotes=quotes,
    ).rows
    by_code = {row["code"]: row for row in ranked}
    assert by_code["600001"]["rank_vol_mult_20"] == 1
    assert by_code["600011"]["rank_vol_mult_20"] == 2
    assert by_code["600001"]["vol_mult_20"] == pytest.approx(1.5)
    assert by_code["600011"]["vol_mult_20"] == pytest.approx(0.5)


def test_live_field_support_guard() -> None:
    assert "code" in P0_FIELD_NAMES
    assert live_field_supported("box_high_20") is True
    assert live_field_supported("sector_change_pct") is True
    assert live_field_supported("main_net") is False
    assert live_field_supported("lhb_net_amt_20d") is True
    assert live_field_supported("limit_up_seal_60d") is True
    with pytest.raises(InvalidArgument) as exc:
        ensure_live_fields_supported(["close", "main_net", "lhb_net_amt_20d"])
    assert exc.value.code == "screen.live.unsupported_field"
    assert set(exc.value.detail["fields"]) == {"main_net"}


# ---------------------------------------------------------------------------
# DSL：live 校验 + code 过滤
# ---------------------------------------------------------------------------


def test_dsl_live_and_code_filter() -> None:
    parsed = parse(
        {
            "live": True,
            "where": {"field": "code", "op": "in", "value": ["sh600001", "600011"]},
        }
    )
    assert parsed.live is True
    assert parsed.conditions[0].value == ("600001", "600011")
    assert evaluate(parsed.where, {"code": "600001"}) is True
    assert evaluate(parsed.where, {"code": "600519"}) is False
    assert evaluate(parsed.where, {"code": None}) is None

    eq = parse({"where": {"field": "code", "op": "=", "value": "sz000001"}})
    assert eq.conditions[0].value == "000001"
    assert evaluate(eq.where, {"code": "000001"}) is True

    with pytest.raises(InvalidArgument) as exc:
        parse({"live": "yes"})
    assert exc.value.code == "screen.type_mismatch"
    with pytest.raises(InvalidArgument) as exc:
        parse({"live": True, "trade_date": "2026-12-21"})
    assert exc.value.code == "screen.live.trade_date_forbidden"
    with pytest.raises(InvalidArgument) as exc:
        parse({"where": {"field": "code", "op": "=", "value": "abcdef"}})
    assert exc.value.code == "screen.type_mismatch"
    with pytest.raises(InvalidArgument) as exc:
        parse({"where": {"field": "code", "op": "contains", "value": "600"}})
    assert exc.value.code == "screen.invalid_op"
    with pytest.raises(InvalidArgument) as exc:
        parse({"where": {"field": "code", "op": "in", "value": []}})
    assert exc.value.code == "screen.type_mismatch"


# ---------------------------------------------------------------------------
# ScreenQuery live 分支：闸门、错误码、字段标记、成功输出
# ---------------------------------------------------------------------------


class _FakeLimitUpHistory:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], tuple[date, ...]]] = []

    async def load(self, codes: Any, dates: Any) -> LimitUpHistoryFacts:
        code_tuple = tuple(codes)
        self.calls.append((code_tuple, tuple(dates)))
        return LimitUpHistoryFacts(
            facts={code: {} for code in code_tuple},
            listed_dates={code: None for code in code_tuple},
        )


def _query(
    market: ScreenMarketPort,
    *,
    quotes: FakeQuotes | None = None,
    calendar: FakeCalendar | None = None,
    now: datetime = MOMENT,
    constraints: tuple[LimitUpConstraint, ...] = (),
    limit_up_history: Any = None,
) -> ScreenQuery:
    return ScreenQuery(
        market,
        limit_up_history=limit_up_history,
        now=lambda: now,
        live_quotes=quotes,
        calendar=calendar,
        constraints=constraints,
    )


async def _live_error(query: ScreenQuery, payload: dict[str, Any]) -> str:
    with pytest.raises((InvalidArgument, DataUnavailable)) as exc:
        await query.execute({"live": True, **payload})
    return exc.value.code or ""


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 21, 9, 29, tzinfo=CN),  # 盘前
        datetime(2026, 12, 21, 12, 0, tzinfo=CN),  # 午休
        datetime(2026, 12, 21, 15, 0, tzinfo=CN),  # 盘后
        datetime(2026, 12, 21, 14, 58, tzinfo=CN),  # 尾盘集合竞价
    ],
)
async def test_live_query_rejects_outside_continuous_session(moment: datetime) -> None:
    market = FakeLiveMarket([_base_row()])
    quotes = FakeQuotes([_quote()])
    calendar = FakeCalendar()
    query = _query(market, quotes=quotes, calendar=calendar, now=moment)
    assert await _live_error(query, {}) == "screen.live.outside_session"
    assert market.live_calls == []
    assert quotes.calls == []


async def test_live_query_gates_calendar_ports_and_constraints() -> None:
    market = FakeLiveMarket([_base_row()])
    quotes = FakeQuotes([_quote()])
    # 端口未注入
    assert await _live_error(_query(market, quotes=None, calendar=FakeCalendar()), {}) == (
        "screen.live.unavailable"
    )
    assert await _live_error(_query(market, quotes=quotes, calendar=None), {}) == (
        "screen.live.unavailable"
    )
    # 账户约束（复用已结束交易日涨停事实，live 不再直接拒绝）
    constraint = LimitUpConstraint(rule_id=1, days=20, min_times=1)
    history = _FakeLimitUpHistory()
    result = await _query(
        market,
        quotes=quotes,
        calendar=FakeCalendar(),
        constraints=(constraint,),
        limit_up_history=history,
    ).execute({"live": True})
    assert result.gap is None
    assert history.calls
    market.live_calls.clear()
    # 非交易日（周六：时间在连续竞价，但日历说不是交易日）
    weekend = datetime(2026, 12, 19, 10, 0, tzinfo=CN)
    assert await _live_error(
        _query(market, quotes=quotes, calendar=FakeCalendar(trading=False), now=weekend),
        {},
    ) == "screen.live.not_trading"
    # 日历端口失败
    assert await _live_error(
        _query(
            market,
            quotes=quotes,
            calendar=FakeCalendar(error=DataUnavailable("calendar down")),
        ),
        {},
    ) == "screen.live.calendar_unavailable"
    # 上一交易日缺失
    assert await _live_error(
        _query(
            market,
            quotes=quotes,
            calendar=FakeCalendar(prev_error=NoTradingDayError("no prev")),
        ),
        {},
    ) == "screen.live.history_missing"
    assert market.live_calls == []


async def test_live_query_gates_quotes_stale_and_unsupported_fields() -> None:
    market = FakeLiveMarket([_base_row(), _base_row("600011")])
    calendar = FakeCalendar()

    # 空快照
    assert await _live_error(
        _query(market, quotes=FakeQuotes([]), calendar=calendar),
        {},
    ) == "screen.live.no_quotes"
    # 多数过期
    stale = MOMENT - timedelta(seconds=400)
    assert await _live_error(
        _query(
            market,
            quotes=FakeQuotes([_quote("600001", as_of=stale), _quote("600011", as_of=stale)]),
            calendar=calendar,
        ),
        {},
    ) == "screen.live.quote_stale"
    # 条件用到实时不可用字段
    assert await _live_error(
        _query(
            market,
            quotes=FakeQuotes([_quote("600001"), _quote("600011")]),
            calendar=calendar,
        ),
        {"where": {"field": "main_net", "op": ">", "value": 0}},
    ) == "screen.live.unsupported_field"
    # 龙虎榜字段在 live 下按 T-1 口径可用（排序不再报 unsupported）
    rows = [_base_row("600001"), _base_row("600011")]
    for row in rows:
        row["lhb_net_amt_20d"] = 100.0
    result = await _query(
        FakeLiveMarket(rows),
        quotes=FakeQuotes([_quote("600001"), _quote("600011")]),
        calendar=calendar,
    ).execute({"live": True, "order_by": [{"field": "lhb_net_amt_20d", "dir": "desc"}]})
    assert result.gap is None


async def test_live_query_success_outputs_realtime_p1_and_meta() -> None:
    rows = [_base_row("600001"), _base_row("600011")]
    market = FakeLiveMarket(
        rows,
        sector_status="tick",
        sector_as_of=SECTOR_AS_OF,
    )
    quotes = FakeQuotes(
        [_quote("600001"), _quote("600011", volume=500, volume_ratio="1.2")]
    )
    calendar = FakeCalendar()
    query = _query(market, quotes=quotes, calendar=calendar)
    result = await query.execute(
        {
            "live": True,
            "where": {
                "and": [
                    {"field": "code", "op": "in", "value": ["sh600001", "600011"]},
                    {"field": "vol_mult_20", "op": ">=", "value": 1.5},
                ]
            },
            "include": [
                "vol_mult_20",
                "box_high_20",
                "box_low_20",
                "box_amp_20",
                "box_days_20",
                "sector_change_pct",
            ],
            "order_by": [{"field": "vol_mult_20", "dir": "desc"}],
        }
    )
    payload = result.to_dict()
    fact = payload["fact"]
    assert result.gap is None
    assert fact["trade_date"] == LIVE_DAY.isoformat()
    assert fact["is_exact_date"] is True
    assert fact["universe_count"] == 2
    assert fact["matched_count"] == 1
    item = fact["items"][0]
    assert item["code"] == "600001"
    assert item["close"] == pytest.approx(11.0)
    assert item["vol_mult_20"] == pytest.approx(1.5)
    assert item["box_high_20"] == pytest.approx(12.5)
    assert item["box_low_20"] == pytest.approx(8.0)
    assert item["box_amp_20"] == pytest.approx(0.5625)
    assert item["box_days_20"] == 3
    assert item["sector_change_pct"] == pytest.approx(0.02)
    assert "vol_mult_20.null" not in item["missing"]
    # 默认展示里的估值字段：live 置空 + live_unavailable 标记（不是 T-1 旧值）
    assert item["pe_ttm"] is None
    assert "pe_ttm.live_unavailable" in item["missing"]
    assert item["indicators"]["vol_mult_20"]["as_of"] == QUOTE_AS_OF.isoformat()
    assert item["indicators"]["sector_change_pct"]["as_of"] == SECTOR_AS_OF.isoformat()
    live = fact["live"]
    assert live["enabled"] is True
    assert live["trade_date"] == LIVE_DAY.isoformat()
    assert live["prev_trade_date"] == PREV_DAY.isoformat()
    assert live["quote_as_of"] == QUOTE_AS_OF.isoformat()
    assert live["coverage"]["requested"] == 2
    assert live["coverage"]["quotes"] == 2
    assert live["sector"]["status"] == "tick"
    assert live["sector"]["as_of"] == SECTOR_AS_OF.isoformat()
    assert live["gaps"] == []
    assert live["semantics"]["box_days_20"]
    assert payload["as_of"] == QUOTE_AS_OF.isoformat()
    assert "live=true" in payload["evidence"]
    # load_live_base 用 live_day/prev_day，sector 字段触发板块装载
    call = market.live_calls[0]
    assert call["live_day"] == LIVE_DAY
    assert call["prev_trade_date"] == PREV_DAY
    assert call["sector"] is not None
    assert call["now"] == MOMENT
    assert quotes.calls == [("600001", "600011")]
    # live 未写盘后 load 路径
    assert market.load_calls == []


async def test_live_query_include_unsupported_is_null_and_marked() -> None:
    market = FakeLiveMarket([_base_row("600001")])
    quotes = FakeQuotes([_quote("600001")])
    result = await _query(market, quotes=quotes, calendar=FakeCalendar()).execute(
        {"live": True, "include": ["main_net", "pe_ttm"]}
    )
    item = result.to_dict()["fact"]["items"][0]
    assert item["main_net"] is None
    assert item["pe_ttm"] is None
    assert "main_net.live_unavailable" in item["missing"]
    assert "pe_ttm.live_unavailable" in item["missing"]


async def test_live_query_sector_stale_and_missing_status() -> None:
    rows = [_base_row("600001")]
    quotes = [_quote("600001")]
    stale_market = FakeLiveMarket(rows, sector_status="stale", sector_as_of=SECTOR_AS_OF)
    stale_result = await _query(
        stale_market, quotes=FakeQuotes(quotes), calendar=FakeCalendar()
    ).execute(
        {"live": True, "where": {"field": "sector_change_pct", "op": ">", "value": 0}}
    )
    stale_fact = stale_result.to_dict()["fact"]
    assert stale_fact["live"]["sector"]["status"] == "stale"
    assert "screen.live.sector_tick_stale" in stale_fact["live"]["gaps"]
    assert "sector.live_tick_stale" in stale_fact["items"][0]["missing"]

    missing_market = FakeLiveMarket(rows, sector_status=None)
    missing_result = await _query(
        missing_market, quotes=FakeQuotes(quotes), calendar=FakeCalendar()
    ).execute(
        {"live": True, "where": {"field": "sector_change_pct", "op": ">", "value": 0}}
    )
    missing_fact = missing_result.to_dict()["fact"]
    assert missing_fact["live"]["sector"]["status"] == "missing"
    assert "screen.live.sector_tick_missing" in missing_fact["live"]["gaps"]
    assert "sector.live_tick_missing" in missing_fact["items"][0]["missing"]


async def test_live_query_explain_includes_live_meta() -> None:
    market = FakeLiveMarket([_base_row("600001")])
    result = await _query(
        market, quotes=FakeQuotes([_quote("600001")]), calendar=FakeCalendar()
    ).explain(
        {"live": True, "where": {"field": "vol_mult_20", "op": ">=", "value": 1.5}}
    )
    fact = result.to_dict()["fact"]
    assert fact["live"]["enabled"] is True
    assert fact["matched_count"] == 1
    assert result.to_dict()["as_of"] == QUOTE_AS_OF.isoformat()


# ---------------------------------------------------------------------------
# 东财快照解析（开高低）+ 进程内缓存
# ---------------------------------------------------------------------------


def _raw_quote(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "f2": 10.5,
        "f3": 3.5,
        "f5": 1234,
        "f6": 1_300_000.0,
        "f10": 1.8,
        "f12": "600000",
        "f14": "浦发银行",
        "f15": 10.7,
        "f16": 10.2,
        "f17": 10.3,
        "f18": 10.15,
        "f124": 1767225600,
    }
    payload.update(overrides)
    return payload


def test_parse_live_screen_row_open_high_low() -> None:
    ingested = datetime(2026, 12, 21, 10, 0, tzinfo=CN)
    row = parse_live_screen_row(_raw_quote(), ingested_at=ingested)
    assert row is not None
    assert row.open == Decimal("10.3")
    assert row.high == Decimal("10.7")
    assert row.low == Decimal("10.2")
    missing = parse_live_screen_row(
        _raw_quote(f15="-", f16=0, f17=None), ingested_at=ingested
    )
    assert missing is not None
    assert missing.open is None
    assert missing.high is None
    assert missing.low is None


class _CountingQuotesPort:
    def __init__(self, *, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.delay = delay
        self.gate: asyncio.Event | None = None

    async def get_live_screen_quotes(self, codes: Any) -> LiveScreenQuoteBatch:
        requested = tuple(str(code) for code in codes)
        self.calls.append(requested)
        if self.gate is not None:
            await self.gate.wait()
        elif self.delay:
            await asyncio.sleep(self.delay)
        return LiveScreenQuoteBatch(
            rows=[_quote(requested[0])] if requested else [],
            requested=len(requested),
            failed_batches=0,
            empty_codes=(),
            as_of_stats=(),
        )


class _BoomQuotesPort:
    def __init__(self) -> None:
        self.calls = 0

    async def get_live_screen_quotes(self, codes: Any) -> LiveScreenQuoteBatch:
        self.calls += 1
        raise DataUnavailable("upstream down")


async def test_live_quotes_cache_ttl_key_and_failure_not_cached() -> None:
    clock = [100.0]
    port = _CountingQuotesPort()
    cached = GetLiveScreenQuotes(port, cache_ttl=10.0, monotonic=lambda: clock[0])
    first = await cached.execute(["600002", "600001"])
    second = await cached.execute(["600001", "600002", "600001"])
    assert second is first
    assert port.calls == [("600002", "600001")]
    # 不同代码集合不串数据
    await cached.execute(["600001"])
    assert len(port.calls) == 2
    # 回到第一组 key：单条缓存已被上一组替换 → 重取
    await cached.execute(["600001", "600002"])
    assert len(port.calls) == 3
    clock[0] += 11.0
    await cached.execute(["600001", "600002"])
    assert len(port.calls) == 4  # 过期后重取

    boom = _BoomQuotesPort()
    failing = GetLiveScreenQuotes(boom, cache_ttl=10.0, monotonic=lambda: clock[0])
    for _ in range(2):
        with pytest.raises(DataUnavailable):
            await failing.execute(["600001"])
    assert boom.calls == 2  # 失败不缓存

    # 空请求直通，不触缓存
    passthrough = GetLiveScreenQuotes(port, cache_ttl=10.0, monotonic=lambda: clock[0])
    calls_before = len(port.calls)
    await passthrough.execute([])
    assert len(port.calls) == calls_before + 1


async def test_live_quotes_single_flight_concurrent() -> None:
    port = _CountingQuotesPort()
    port.gate = asyncio.Event()
    cached = GetLiveScreenQuotes(port, cache_ttl=10.0, monotonic=lambda: 1.0)
    first = asyncio.create_task(cached.execute(["600001"]))
    second = asyncio.create_task(cached.execute(["600001"]))
    await asyncio.sleep(0)
    port.gate.set()
    batch1, batch2 = await asyncio.gather(first, second)
    assert batch1 is batch2
    assert len(port.calls) == 1


# ---------------------------------------------------------------------------
# 真库只读探针：load_live_base 仅 SELECT，不写日线事实表
# ---------------------------------------------------------------------------

PROBE_CODE = "999903"
PROBE_D0 = date(1997, 1, 1)
PROBE_DATES = [PROBE_D0 + timedelta(days=i) for i in range(22)]
PROBE_PREV = PROBE_DATES[-2]
PROBE_LIVE = PROBE_DATES[-1]


async def _seed_probe() -> None:
    async with session_scope() as session:
        await session.execute(delete(md.KlineDaily).where(md.KlineDaily.code == PROBE_CODE))
        await session.execute(delete(md.Security).where(md.Security.code == PROBE_CODE))
        session.add(
            md.Security(
                code=PROBE_CODE,
                name="探针实时",
                market="主板",
                is_st=False,
                status="active",
                listed_date=date(1990, 1, 1),
                float_shares=100_000_000,
            )
        )
        for index, day in enumerate(PROBE_DATES[:-1]):
            value = Decimal(10) + Decimal(index) / Decimal(10)
            session.add(
                md.KlineDaily(
                    code=PROBE_CODE,
                    trade_date=day,
                    open=value,
                    high=value + Decimal("0.30"),
                    low=value - Decimal("0.30"),
                    close=value,
                    volume=1000,
                    amount=Decimal(10000),
                    change_pct=Decimal("0.0100"),
                )
            )


async def _cleanup_probe() -> None:
    async with session_scope() as session:
        await session.execute(delete(md.KlineDaily).where(md.KlineDaily.code == PROBE_CODE))
        await session.execute(delete(md.Security).where(md.Security.code == PROBE_CODE))


async def test_load_live_base_is_read_only_and_carries_history() -> None:
    await _seed_probe()
    statements: list[str] = []

    def _capture(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement.lstrip())

    engine = get_engine()
    event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with session_scope() as session:
            universe = await SqlScreenMarket(session).load_live_base(
                PROBE_LIVE, PROBE_PREV, sector=None, box_days_caps=None, now=MOMENT
            )
        async with session_scope() as session:
            live_kline = await session.scalar(
                select(func.count())
                .select_from(md.KlineDaily)
                .where(
                    md.KlineDaily.code == PROBE_CODE,
                    md.KlineDaily.trade_date == PROBE_LIVE,
                )
            )
            live_indicators = await session.scalar(
                text(
                    "select count(*) from fact_indicator_daily "
                    "where code = :code and trade_date = :day"
                ),
                {"code": PROBE_CODE, "day": PROBE_LIVE},
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture)
        await _cleanup_probe()

    assert universe is not None
    assert universe.trade_date == PROBE_LIVE
    assert universe.is_exact_date is True
    row = next(r for r in universe.rows if r["code"] == PROBE_CODE)
    # 底行是 T-1 口径，live 覆盖留给 apply_live_overlay
    assert row["close"] == pytest.approx(12.0)
    history = universe.history_bars[PROBE_CODE]
    assert len(history) == len(PROBE_DATES) - 1
    assert history[-1].trade_date == PROBE_PREV
    assert not any(
        stmt.split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}
        for stmt in statements
    ), "load_live_base 不能有任何写语句"
    assert live_kline == 0
    assert int(live_indicators or 0) == 0
