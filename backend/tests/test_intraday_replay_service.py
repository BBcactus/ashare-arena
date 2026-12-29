"""盘中回放与同链路日内回测（item 636）——用例、端口契约与 MCP 透传边界。

领域引擎的确定性/撮合/拒单/T+1/费用/贴板/未来函数在 `test_intraday_replay.py`；
这里只验证应用层（`RunIntradayReplay`）：
- 端口调用与 `as_of` / 证据 / 摘要裁剪（不返回巨量逐笔）；
- 策略三输入（declarative / playbook 模板 / screen 选股）的适配与告警；
- 参数上限、超时、无交易日等错误码；
- 选股信号日 T → 下一交易日 action day 的映射（无未来函数）；
- 只读：端口只被调用读方法，不触达任何写路径。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.analysis.application.run_intraday_replay import (
    MAX_REPLAY_SYMBOL_DAYS,
    IntradayReplayTimeout,
    RunIntradayReplay,
)
from app.analysis.application.run_screen_backtest import (
    BacktestChunkRequest,
    ScreenBacktestDay,
)
from app.analysis.application.screen_query import ScreenUniverse
from app.analysis.domain.intraday_replay import (
    ReplayDay,
    ReplayFrame,
    ReplayInstrument,
)
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ, combine_cn, to_cn
from app.trading.domain.models import BookLevel, BookView

D0 = date(2026, 11, 2)
D1 = date(2026, 11, 3)
D2 = date(2026, 11, 4)
MAIN = "600000"
OTHER = "600519"
INGESTED = datetime(2026, 11, 3, 9, 30, 5, tzinfo=CN_TZ)


def _book(
    code: str,
    ts: datetime,
    *,
    bid: str = "9.99",
    ask: str = "10.00",
    qty: int = 20_000,
    source: str = "quote_book",
) -> BookView:
    return BookView(
        code=code,
        bids=(BookLevel(price=Decimal(bid), qty=qty),),
        asks=(BookLevel(price=Decimal(ask), qty=qty),),
        ts=ts,
        ingested_at=INGESTED,
        trade_date=to_cn(ts).date(),
        source=source,
    )


def _frame(
    code: str,
    day: date,
    hhmmss: str,
    price: str = "10.00",
    *,
    volume: int | None = 100_000,
    book: bool = True,
    ingested_at: datetime | None = INGESTED,
) -> ReplayFrame:
    hh, mm, ss = (int(x) for x in hhmmss.split(":"))
    ts = combine_cn(day, time(hh, mm, ss))
    return ReplayFrame(
        code=code,
        ts=ts,
        price=Decimal(price),
        volume=volume,
        book=_book(code, ts) if book else None,
        source="quote_tick+quote_book" if book else "quote_tick",
        ingested_at=ingested_at,
        trade_date=day,
    )


def _day(
    day: date,
    frames: list[ReplayFrame],
    *,
    prev_close: str = "10.00",
    codes: tuple[str, ...] | None = None,
) -> ReplayDay:
    universe = codes or tuple(dict.fromkeys(f.code for f in frames)) or (MAIN,)
    return ReplayDay(
        trade_date=day,
        prev_closes={c: Decimal(prev_close) for c in universe},
        frames=tuple(frames),
        instruments={c: ReplayInstrument(code=c, name="测试股份") for c in universe},
        regime=None,
    )


class _FakeReplayMarket:
    """读端口假实现：只暴露端口协议方法，记录调用参数。"""

    def __init__(
        self,
        days: dict[date, ReplayDay],
        *,
        templates: dict[str, dict[str, Any]] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.days = days
        self.templates = templates or {}
        self.delay = delay
        self.day_calls: list[tuple[date, tuple[str, ...], bool]] = []
        self.template_calls: list[str] = []

    async def list_trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        if self.delay:
            await asyncio.sleep(self.delay)
        return tuple(sorted(d for d in self.days if start_date <= d <= end_date))

    async def load_day(
        self, trade_date: date, codes: Any, *, minute_fallback: bool = True
    ) -> ReplayDay:
        self.day_calls.append((trade_date, tuple(codes), minute_fallback))
        return self.days[trade_date]

    async def load_playbook_template(self, key: str) -> dict[str, Any] | None:
        self.template_calls.append(key)
        return self.templates.get(key)


class _Prices:
    """选股回测块里的前向价格源（本用例不需要前向收益，给最小实现）。"""

    def bar(self, code: str, trade_date: date) -> Any:
        return None

    def previous_close(self, code: str, before: date) -> float | None:
        return None

    def listed_date(self, code: str) -> date | None:
        return None


class _FakeScreenMarket:
    """选股回测读端口假实现：按信号日给横截面行。"""

    def __init__(self, calendar: list[date], rows_by_day: dict[date, list[dict[str, Any]]]) -> None:
        self._calendar = calendar
        self._rows = rows_by_day
        self.calendar_calls: list[tuple[date, date]] = []
        self.requests: list[BacktestChunkRequest] = []

    async def calendar(self, start_date: date, end_date: date) -> tuple[date, ...]:
        self.calendar_calls.append((start_date, end_date))
        return tuple(d for d in self._calendar if start_date <= d <= end_date)

    async def load_chunk(self, request: BacktestChunkRequest) -> list[ScreenBacktestDay | None]:
        self.requests.append(request)
        return [
            ScreenBacktestDay(
                universe=ScreenUniverse(
                    trade_date=day,
                    is_exact_date=True,
                    rows=list(self._rows.get(day, [])),
                    availability={},
                    data_version="fixture",
                    indicators_ready=True,
                ),
                prices=_Prices(),
                pool_counts=None,
            )
            for day in request.signal_dates
        ]


def _row(code: str, change_pct_1d: float) -> dict[str, Any]:
    return {
        "code": code,
        "name": f"测试{code[-2:]}",
        "board": "main",
        "is_st": False,
        "close": 10.0,
        "open": 9.9,
        "change_pct_1d": change_pct_1d,
        "is_suspended": False,
        "turnover_rate": 0.03,
        "volume_ratio": 2.0,
        "industry": "测试行业",
        "concept": [],
        "float_cap": 1.0e10,
        "list_days": 3000,
    }


def _declarative_payload(
    *,
    start: date,
    end: date,
    codes: list[str],
    params: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "codes": codes,
        "strategy": {"kind": "declarative", "params": params or {"sizing_pct": 10}},
        "config": config if config is not None else {"initial_capital": "100000"},
    }
    if snapshot_id is not None:
        payload["snapshot_id"] = snapshot_id
    return payload


async def _run(market: Any, payload: dict[str, Any], **kwargs: Any):
    return await RunIntradayReplay(market, **kwargs).execute(payload)


# ---------------------------------------------------------------------------
# declarative 端到端 + 摘要裁剪 + 可追溯
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declarative_replay_end_to_end() -> None:
    day1 = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00"),
            _frame(MAIN, D1, "09:30:03"),
        ],
        codes=(MAIN,),
    )
    market = _FakeReplayMarket({D1: day1})
    result = await _run(
        market,
        _declarative_payload(
            start=D1, end=D1, codes=[MAIN], params={"sizing_pct": 10}, snapshot_id="snap-1"
        ),
    )

    assert result.ok and result.gap is None
    assert "盘中回放" in (result.evidence or "")
    # as_of 来自数据 ingested_at（不是 now()）
    assert result.as_of is not None
    assert result.as_of.astimezone(CN_TZ).isoformat() == INGESTED.isoformat()

    fact = result.fact
    assert fact["schema_version"] == 1
    assert fact["engine_version"] == "intraday-replay/1"
    assert fact["input"]["snapshot_id"] == "snap-1"
    assert fact["input"]["granularity"] == "event_time_frames(quote_tick+5level_book)"
    assert "quote_tick+quote_book" in fact["input"]["sources"]
    assert fact["input"]["start_date"] == D1.isoformat()
    assert fact["strategy"]["kind"] == "declarative"
    assert fact["strategy"]["synthetic"] is False

    summary = fact["summary"]
    assert summary["orders_submitted"] == 1
    assert summary["orders_filled"] == 1
    assert summary["closed_trades"] == 0
    assert summary["conclusion_allowed"] is False
    warning_codes = {w["code"] for w in summary["warnings"]}
    # 无平仓 → no_trades（sample_insufficient 只在有平仓但 <30 笔时给）
    assert "no_trades" in warning_codes

    # 摘要：总数 + 截断标记，不返回巨量对象
    assert fact["orders_total"] == 1
    assert fact["fills_total"] == 1
    assert fact["closed_trades_total"] == 0
    assert fact["truncated"]["orders"] is False
    assert fact["truncated"]["lists_truncated_to"] == 20
    assert fact["limits"]["max_orders"] == 200
    assert len(fact["daily"]) == 1
    assert fact["daily"][0]["fills"] == 1

    # 只读端口：逐日装载、显式允许分钟回退
    assert market.day_calls == [(D1, (MAIN,), True)]


@pytest.mark.asyncio
async def test_signals_mark_synthetic_and_block_conclusion() -> None:
    day1 = _day(D1, [_frame(MAIN, D1, "09:30:00"), _frame(MAIN, D1, "09:30:03")], codes=(MAIN,))
    market = _FakeReplayMarket({D1: day1})
    payload = {
        "start_date": D1.isoformat(),
        "end_date": D1.isoformat(),
        "strategy": {
            "kind": "declarative",
            "signals": [
                {
                    "code": MAIN,
                    "side": "BUY",
                    "at": "09:30:00",
                    "date": D1.isoformat(),
                    "limit_price": "10.00",
                    "sizing_pct": 10,
                }
            ],
        },
        "config": {"initial_capital": "100000"},
    }
    result = await _run(market, payload)
    fact = result.fact
    assert fact["strategy"]["synthetic"] is True
    codes = {w["code"] for w in fact["summary"]["warnings"]}
    assert "synthetic_input" in codes
    assert fact["summary"]["conclusion_allowed"] is False
    assert "合成" in fact["summary"]["conclusion_note"]
    assert fact["summary"]["orders_filled"] == 1
    assert market.day_calls == [(D1, (MAIN,), True)]


@pytest.mark.asyncio
async def test_as_of_falls_back_to_last_day_close_and_gaps_are_reported() -> None:
    # 两日都没有 ingested_at；买单限价 9.00 低于卖一 10.00 → 不成交，记 book.no_fill_in_limit
    day1 = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", ingested_at=None),
            _frame(MAIN, D1, "09:30:03", ingested_at=None),
        ],
        codes=(MAIN,),
    )
    day2 = _day(D2, [_frame(MAIN, D2, "09:30:00", ingested_at=None)], codes=(MAIN,), prev_close="10.00")
    market = _FakeReplayMarket({D1: day1, D2: day2})
    payload = {
        "start_date": D1.isoformat(),
        "end_date": D2.isoformat(),
        "strategy": {
            "kind": "declarative",
            "signals": [
                {
                    "code": MAIN,
                    "side": "BUY",
                    "at": "09:30:00",
                    "date": D1.isoformat(),
                    "limit_price": "9.00",
                    "qty": 100,
                }
            ],
        },
    }
    result = await _run(market, payload)
    fact = result.fact
    # 帧缺 ingested_at 时按事件时间兜底 → as_of = 最后一帧事件时间（不会用 now()）
    expected = combine_cn(D2, time(9, 30)).astimezone(CN_TZ).isoformat()
    assert result.as_of is not None
    assert result.as_of.astimezone(CN_TZ).isoformat() == expected
    assert fact["summary"]["orders_submitted"] == 1
    assert fact["summary"]["orders_filled"] == 0
    assert fact["gaps"]["counts"].get("book.no_fill_in_limit", 0) >= 1
    assert fact["gaps"]["events_total"] >= 1
    assert fact["gaps"]["events"][0]["gap"] == "book.no_fill_in_limit"


@pytest.mark.asyncio
async def test_compact_truncates_lists_and_keeps_totals() -> None:
    codes = [f"6000{i:02d}" for i in range(25)]
    signals: list[dict[str, Any]] = []
    frames: list[ReplayFrame] = []
    for code in codes:
        frames.append(_frame(code, D1, "09:30:00"))
        frames.append(_frame(code, D1, "09:30:03"))
        signals.append(
            {
                "code": code,
                "side": "BUY",
                "at": "09:30:00",
                "limit_price": "10.00",
                "qty": 100,
            }
        )
    day1 = _day(D1, frames, codes=tuple(codes))
    market = _FakeReplayMarket({D1: day1})
    payload = {
        "start_date": D1.isoformat(),
        "end_date": D1.isoformat(),
        "strategy": {"kind": "declarative", "signals": signals},
        "config": {
            "initial_capital": "100000",
            "account_rules": {"mandate": {"max_trades_per_day": 100}},
        },
    }
    result = await _run(market, payload)
    fact = result.fact
    assert fact["summary"]["orders_submitted"] == 25
    assert fact["summary"]["orders_filled"] == 25
    assert fact["orders_total"] == 25
    assert len(fact["orders"]) == 20
    assert fact["fills_total"] == 25
    assert len(fact["fills"]) == 20
    assert fact["truncated"]["orders"] is True
    assert fact["truncated"]["fills"] is True
    assert fact["truncated"]["closed_trades"] is False
    assert fact["truncated"]["rejections"] is False
    assert fact["gaps"]["events_total"] >= 0


# ---------------------------------------------------------------------------
# 错误码与上限
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_raises_replay_timeout() -> None:
    market = _FakeReplayMarket({D1: _day(D1, [_frame(MAIN, D1, "09:30:00")])}, delay=0.2)
    with pytest.raises(IntradayReplayTimeout) as excinfo:
        await RunIntradayReplay(market, timeout_seconds=0.01).execute(
            _declarative_payload(start=D1, end=D1, codes=[MAIN])
        )
    assert excinfo.value.code == "replay.timeout"
    assert excinfo.value.http_status == 503


@pytest.mark.asyncio
async def test_too_large_is_rejected_before_loading_days() -> None:
    days = {D1 + timedelta(days=i): _day(D1 + timedelta(days=i), [], codes=(MAIN,)) for i in range(21)}
    market = _FakeReplayMarket(days)
    codes = [f"6000{i:02d}" for i in range(10)]
    assert len(codes) * len(days) == 210 > MAX_REPLAY_SYMBOL_DAYS
    with pytest.raises(InvalidArgument) as excinfo:
        await _run(market, _declarative_payload(start=D1, end=D1 + timedelta(days=20), codes=codes))
    assert excinfo.value.code == "replay.too_large"
    assert excinfo.value.detail["symbol_days"] == 210
    assert market.day_calls == []


@pytest.mark.asyncio
async def test_no_trading_days_raises_clear_error() -> None:
    market = _FakeReplayMarket({})
    with pytest.raises(InvalidArgument) as excinfo:
        await _run(market, _declarative_payload(start=D1, end=D1, codes=[MAIN]))
    assert excinfo.value.code == "replay.no_trading_days"
    assert market.day_calls == []


# ---------------------------------------------------------------------------
# playbook 模板适配（不硬耦合未合入的 item 634 字段）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_playbook_template_is_loaded_mapped_and_unmapped_keys_warn() -> None:
    day1 = _day(D1, [_frame(MAIN, D1, "09:30:00"), _frame(MAIN, D1, "09:30:03")], codes=(MAIN,))
    template = {
        "mode": "低吸",
        "sizing_pct": 10,
        "stop_loss_pct": -5,
        "take_profit_pct": 8,
        "entry_window": ["09:30", "14:30"],
        "exit": {"time": "14:55"},
        "custom_flag": True,
    }
    market = _FakeReplayMarket({D1: day1}, templates={"shouyin": template})
    payload = {
        "start_date": D1.isoformat(),
        "end_date": D1.isoformat(),
        "codes": [MAIN],
        "strategy": {"kind": "playbook", "playbook_key": "shouyin"},
        "config": {"initial_capital": "100000"},
    }
    result = await _run(market, payload)
    fact = result.fact
    assert market.template_calls == ["shouyin"]
    assert fact["strategy"]["playbook_key"] == "shouyin"
    params = fact["strategy"]["params"]
    assert params["sizing_pct"] == 10.0
    assert params["stop_loss_pct"] == 5.0
    assert params["take_profit_pct"] == 8.0
    assert params["entry_start"] == "09:30:00"
    assert params["entry_end"] == "14:30:00"
    assert params["exit_time"] == "14:55:00"
    assert fact["strategy"]["unsupported_template_keys"] == ["custom_flag"]
    warning_codes = {w["code"] for w in fact["summary"]["warnings"]}
    assert "playbook.unsupported_template_keys" in warning_codes
    assert fact["summary"]["conclusion_allowed"] is False
    assert "打法模板" in fact["summary"]["conclusion_note"]
    # 模板 sizing 10% 生效：100000 × 10% / 10.00 = 1000 股
    assert fact["orders"][0]["qty"] == 1000


@pytest.mark.asyncio
async def test_inline_playbook_template_skips_lookup_and_params_override() -> None:
    day1 = _day(D1, [_frame(MAIN, D1, "09:30:00"), _frame(MAIN, D1, "09:30:03")], codes=(MAIN,))
    market = _FakeReplayMarket({D1: day1})
    payload = {
        "start_date": D1.isoformat(),
        "end_date": D1.isoformat(),
        "codes": [MAIN],
        "strategy": {
            "kind": "playbook",
            "template": {"mode": "低吸", "sizing_pct": 10, "stop_loss_pct": -5},
            "params": {"sizing_pct": 20},
        },
        "config": {"initial_capital": "100000"},
    }
    result = await _run(market, payload)
    fact = result.fact
    assert market.template_calls == []
    params = fact["strategy"]["params"]
    assert params["sizing_pct"] == 20.0  # 显式 params 覆盖模板
    assert params["stop_loss_pct"] == 5.0
    assert fact["strategy"]["unsupported_template_keys"] == []
    warning_codes = {w["code"] for w in fact["summary"]["warnings"]}
    assert "playbook.unsupported_template_keys" not in warning_codes
    assert fact["orders"][0]["qty"] == 2000


@pytest.mark.asyncio
async def test_missing_playbook_raises_not_found() -> None:
    market = _FakeReplayMarket({D1: _day(D1, [_frame(MAIN, D1, "09:30:00")])}, templates={})
    payload = {
        "start_date": D1.isoformat(),
        "end_date": D1.isoformat(),
        "codes": [MAIN],
        "strategy": {"kind": "playbook", "playbook_key": "ghost"},
    }
    with pytest.raises(NotFound) as excinfo:
        await _run(market, payload)
    assert excinfo.value.code == "replay.playbook_not_found"
    assert excinfo.value.detail == {"playbook_key": "ghost"}
    assert market.day_calls == []


# ---------------------------------------------------------------------------
# screen 选股：信号日 T → 下一交易日盘中交易
# ---------------------------------------------------------------------------


def _screen_payload(**strategy_overrides: Any) -> dict[str, Any]:
    strategy: dict[str, Any] = {
        "kind": "screen",
        "screen": {
            "where": {"field": "change_pct_1d", "op": ">", "value": 0.03},
            "order_by": [{"field": "change_pct_1d", "dir": "desc"}],
            "limit": 1,
        },
        "params": {"sizing_pct": 10},
    }
    strategy.update(strategy_overrides)
    return {
        "start_date": D1.isoformat(),
        "end_date": D2.isoformat(),
        "strategy": strategy,
        "config": {"initial_capital": "100000"},
    }


@pytest.mark.asyncio
async def test_screen_signal_day_maps_to_next_action_day() -> None:
    # D0 收盘后选出 OTHER（+9%）→ D1 买 OTHER；D1 收盘后选出 MAIN（+4%）→ D2 买 MAIN
    screen = _FakeScreenMarket(
        [D0, D1, D2],
        {
            D0: [_row(MAIN, 0.05), _row(OTHER, 0.09)],
            D1: [_row(MAIN, 0.04), _row(OTHER, 0.01)],
        },
    )
    replay = _FakeReplayMarket(
        {
            D1: _day(
                D1,
                [_frame(OTHER, D1, "09:30:00"), _frame(OTHER, D1, "09:30:03")],
                codes=(MAIN, OTHER),
            ),
            D2: _day(
                D2,
                [
                    _frame(MAIN, D2, "09:30:00"),
                    _frame(MAIN, D2, "09:30:03"),
                    _frame(OTHER, D2, "09:30:00"),
                    _frame(OTHER, D2, "09:30:03"),
                ],
                codes=(MAIN, OTHER),
            ),
        }
    )
    result = await _run(replay, _screen_payload(), screen_market=screen)
    fact = result.fact

    assert fact["strategy"]["kind"] == "screen"
    # 两个 action day 的候选并集作为 universe（两日都传给端口）
    assert replay.day_calls == [
        (D1, (MAIN, OTHER), True),
        (D2, (MAIN, OTHER), True),
    ]
    # 选股块只请求信号日 D0、D1，且前向窗口取最小 2 日（仅用于口径对齐，不用于交易）
    assert len(screen.requests) == 1
    assert screen.requests[0].signal_dates == (D0, D1)
    assert screen.requests[0].forward_days == (2,)
    # 日历向前后各扩 30 自然日
    assert screen.calendar_calls == [(D1 - timedelta(days=30), D2 + timedelta(days=30))]

    # D1 只买 OTHER（D0 的命中），D2 只买 MAIN（D1 的命中）
    buys = [(o["code"], o["submitted_at"][:10]) for o in fact["orders"] if o["side"] == "buy"]
    assert buys == [(OTHER, D1.isoformat()), (MAIN, D2.isoformat())]
    assert fact["summary"]["orders_filled"] == 2


@pytest.mark.asyncio
async def test_screen_no_candidates_warns_and_blocks_conclusion() -> None:
    screen = _FakeScreenMarket(
        [D0, D1, D2],
        {
            D0: [_row(MAIN, 0.01), _row(OTHER, 0.02)],
            D1: [_row(MAIN, 0.0)],
        },
    )
    replay = _FakeReplayMarket(
        {
            D1: _day(D1, [_frame(MAIN, D1, "09:30:00")], codes=(MAIN, OTHER)),
            D2: _day(D2, [_frame(MAIN, D2, "09:30:00")], codes=(MAIN, OTHER)),
        }
    )
    result = await _run(replay, _screen_payload(), screen_market=screen)
    fact = result.fact
    warning_codes = {w["code"] for w in fact["summary"]["warnings"]}
    assert "screen.no_candidates" in warning_codes
    assert fact["summary"]["conclusion_allowed"] is False
    assert "选股无候选" in fact["summary"]["conclusion_note"]
    assert fact["summary"]["orders_submitted"] == 0
    assert replay.day_calls == [(D1, (), True), (D2, (), True)]
    assert fact["data_quality"]["symbol_days_total"] == 0
