"""盘中回放与同链路日内回测引擎（item 636）——领域纯逻辑单测。

固定 fixture / 合成场景，不连数据库、不碰真实交易链路。覆盖：
- 确定性（重复运行一致）与数据指纹；
- 无未来函数（未来数据变异不影响过去决策；决策上下文只见 ≤ 决策时点的帧）；
- 撮合口径（五档吃单/分档费用防重复最低佣金/滑点/贴板队列不成交/涨跌停）；
- 拒单闸门（缺行情/行情过期/盘口缺失/盘口过期/涨跌停越界/板块/mandate 仓位与笔数）；
- T+1（当日买入不可卖、次日可卖并计价平仓）；
- 缺数据显式 gap 不填 0（无盘口 `book.missing`、空帧 `frame.empty`、覆盖度告警）；
- 指标与拆分（费用/滑点/回撤/样本不足告警/市场阶段不可用）；
- 请求与配置解析（参数上限、打法模板映射与未解释键告警、未知键拒绝）。
"""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from typing import Any

import pytest

from app.analysis.domain.intraday_replay import (
    MAX_REPLAY_SIGNALS,
    DeclarativeStrategy,
    ExecutionParams,
    ExplicitSignal,
    ReplayConfig,
    ReplayDay,
    ReplayFrame,
    ReplayInstrument,
    ReplayOrder,
    parse_intraday_replay_request,
    parse_replay_config,
    run_intraday_replay,
)
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import combine_cn
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import BookLevel, BookView, OrderStatus

D1 = date(2026, 11, 2)
D2 = date(2026, 11, 3)
D3 = date(2026, 11, 4)

MAIN = "600000"
GEM = "300750"


def _at(d: date, hms: str):
    return combine_cn(d, time.fromisoformat(hms))


def _book(
    code: str,
    d: date,
    ts,
    *,
    bids: tuple[tuple[str, int], ...] = (("9.99", 2000),),
    asks: tuple[tuple[str, int], ...] = (("10.00", 2000),),
    source: str = "quote_book",
) -> BookView:
    return BookView(
        code=code,
        bids=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in bids),
        asks=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in asks),
        ts=ts,
        ingested_at=ts,
        trade_date=d,
        source=source,
    )


def _frame(
    code: str,
    d: date,
    hms: str,
    price: str | None,
    *,
    bids: tuple[tuple[str, int], ...] | None = (("9.99", 2000),),
    asks: tuple[tuple[str, int], ...] | None = (("10.00", 2000),),
    volume: int | None = None,
    source: str = "quote_tick+quote_book",
) -> ReplayFrame:
    ts = _at(d, hms)
    book = _book(code, d, ts, bids=bids, asks=asks) if bids is not None and asks is not None else None
    return ReplayFrame(
        code=code,
        ts=ts,
        price=Decimal(price) if price is not None else None,
        volume=volume,
        book=book,
        source=source,
        ingested_at=ts,
        trade_date=d,
    )


def _day(
    d: date,
    frames: list[ReplayFrame],
    *,
    codes: tuple[str, ...] = (MAIN,),
    prev_close: str = "10.00",
    regime: str | None = None,
) -> ReplayDay:
    return ReplayDay(
        trade_date=d,
        prev_closes={c: Decimal(prev_close) for c in codes},
        frames=tuple(frames),
        instruments={c: ReplayInstrument(code=c, name=f"测试{c}", is_st=False) for c in codes},
        regime=regime,
    )


def _signal(
    code: str,
    side: Side,
    d: date,
    hms: str,
    *,
    qty: int | None = None,
    limit_price: str | None = None,
    sizing_pct: float | None = None,
    reason: str = "signal",
) -> ExplicitSignal:
    return ExplicitSignal(
        code=code,
        side=side,
        at=time.fromisoformat(hms),
        date=d,
        qty=qty,
        limit_price=Decimal(limit_price) if limit_price is not None else None,
        sizing_pct=sizing_pct,
        reason=reason,
    )


def _signals_strategy(*signals: ExplicitSignal, name: str = "fixture_signals") -> DeclarativeStrategy:
    return DeclarativeStrategy(name=name, signals=tuple(signals), synthetic=True)


def _run(days, strategy, config=None, **kwargs) -> dict[str, Any]:
    return run_intraday_replay(
        days,
        strategy,
        config or ReplayConfig(initial_capital=Decimal(100000)),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 确定性 / 无未来函数
# ---------------------------------------------------------------------------


def test_repeated_runs_identical_and_fingerprint():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
            _frame(MAIN, D1, "09:31:00", "10.10"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r1 = _run([day], strategy, snapshot_id="snap-1")
    r2 = _run([day], _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00")), snapshot_id="snap-1")

    assert r1 == r2
    assert r1["input"]["snapshot_id"] == "snap-1"
    assert len(r1["input"]["data_fingerprint"]) == 16
    assert r1["input"]["data_fingerprint"] == r2["input"]["data_fingerprint"]
    assert r1["schema_version"] == 1
    assert r1["engine_version"].startswith("intraday-replay/")


def test_no_lookahead_mutating_future_frames_does_not_change_past_orders():
    def _build(future_price: str, future_ask: str) -> dict[str, Any]:
        day = _day(
            D1,
            [
                _frame(MAIN, D1, "09:30:00", "10.00"),
                _frame(MAIN, D1, "09:30:03", "10.00"),
                _frame(
                    MAIN,
                    D1,
                    "09:31:00",
                    future_price,
                    bids=(("9.98", 2000),),
                    asks=((future_ask, 5000),),
                ),
                _frame(MAIN, D1, "14:00:00", future_price),
            ],
        )
        strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
        return _run([day], strategy)

    base = _build("10.50", "10.50")
    mutated = _build("1.00", "1.00")

    # 过去的委托/成交/拒单完全一致（09:30 的决策与 09:30:03 的撮合只看 09:30:00 的盘口）。
    assert base["orders"] == mutated["orders"]
    assert base["fills"] == mutated["fills"]
    assert base["rejections"] == mutated["rejections"]
    assert base["fills"][0]["price"] == "10.00"
    # 未来数据确实改变了日终估值，证明变异生效、不是空操作。
    assert base["daily"][0]["end_equity"] != mutated["daily"][0]["end_equity"]


def test_decision_context_only_sees_frames_up_to_decision_time():
    seen: list[dict[str, tuple[Decimal | None, Any]]] = []

    class RecordingStrategy:
        kind = "custom"
        name = "recording"
        synthetic = True

        def decision_times(self, day):
            return [time(9, 30, 0)]

        def on_time(self, ctx, day):
            seen.append({c: (f.price, f.ts) for c, f in ctx.latest.items()})
            return ()

    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:29:57", "9.90"),
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.10"),
        ],
    )
    _run([day], RecordingStrategy())

    # on_time 在每个决策时点（帧时间 ∪ 策略时间）被调用；09:30:00 那次只能看到 ≤09:30:00 的帧。
    at_0930 = [entry for entry in seen if entry[MAIN][1] == _at(D1, "09:30:00")]
    assert len(at_0930) == 1
    assert at_0930[0][MAIN][0] == Decimal("10.00")
    assert all(ts <= _at(D1, "09:30:00") for _price, ts in at_0930[0].values())


# ---------------------------------------------------------------------------
# 撮合 / 费用 / 滑点 / 账务
# ---------------------------------------------------------------------------


def test_buy_fill_fee_cash_and_slippage_match_manual_accounting():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", limit_price="10.00", sizing_pct=10))
    r = _run([day], strategy)

    assert r["summary"]["orders_submitted"] == 1
    assert r["summary"]["orders_filled"] == 1
    assert r["summary"]["orders_expired"] == 0
    assert r["summary"]["fills"] == 1
    assert r["summary"]["rejections"] == 0

    order = r["orders"][0]
    assert order["qty"] == 1000  # 100000 * 10% / 10.00
    assert order["status"] == "filled"
    assert order["completed_at"] == "2026-11-02T09:30:03+08:00"
    assert order["avg_fill_price"] == "10.00"

    fill = r["fills"][0]
    assert fill["price"] == "10.00"
    assert fill["qty"] == 1000
    assert fill["amount"] == "10000.00"
    # 佣金万 2.5 最低 5 元 + 过户费 0.001%
    assert fill["fee_commission"] == "5.00"
    assert fill["fee_transfer_fee"] == "0.10"
    assert fill["fee_total"] == "5.10"
    # 基准 = 盘口中间价 (10.00 + 9.99)/2 = 9.995
    assert fill["benchmark"] == "9.995"
    assert fill["slippage_bps"] == pytest.approx(5.0025, abs=1e-4)

    daily = r["daily"][0]
    assert daily["cash"] == "89994.90"
    assert daily["position_value"] == "10000.00"
    assert daily["end_equity"] == "99994.90"
    assert daily["fills"] == 1 and daily["buys"] == 1 and daily["sells"] == 0

    s = r["summary"]
    assert s["fees_total"] == "5.10"
    assert s["slippage_cost"] == "5.00"
    assert s["slippage_bps_avg"] == pytest.approx(5.0025, abs=1e-4)
    assert s["unrealized_pnl"] == "-5.10"
    assert s["final_equity"] == "99994.90"
    assert s["realized_pnl"] == "0.00"
    assert s["closed_trades"] == 0
    assert s["win_rate"] is None
    assert s["profit_loss_ratio"] is None


def test_partial_levels_slippage_and_fee_delta_no_double_min_commission():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00", bids=(("9.99", 2000),), asks=(("10.00", 500), ("10.02", 500))),
            _frame(MAIN, D1, "09:30:03", "10.00", bids=(("9.99", 2000),), asks=(("10.00", 500), ("10.02", 500))),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.02"))
    r = _run([day], strategy)

    fills = r["fills"]
    assert len(fills) == 2
    assert [f["price"] for f in fills] == ["10.00", "10.02"]
    assert [f["qty"] for f in fills] == [500, 500]
    # 最低佣金 5 元只在第一档收一次；第二档只补过户费增量 0.05。
    assert fills[0]["fee_total"] == "5.05"
    assert fills[1]["fee_total"] == "0.05"
    assert fills[1]["fee_commission"] == "0.00"

    order = r["orders"][0]
    assert order["status"] == "filled"
    assert order["filled_qty"] == 1000
    assert order["filled_amount"] == "10010.00"
    assert order["avg_fill_price"] == "10.01"

    s = r["summary"]
    assert s["fees_total"] == "5.10"
    assert s["slippage_cost"] == "15.00"
    assert r["daily"][0]["cash"] == "89984.90"
    # 日终盯市用最后一帧可见价 10.00（09:30:03），不是成交价 10.02
    assert r["daily"][0]["end_equity"] == "99984.90"
    assert s["unrealized_pnl"] == "-15.10"


def test_buy_qty_shrinks_to_available_cash_and_cost_price_rounding():
    # 权益 100000、sizing 100% → 预算 100000；按 10.00 最多 10000 股，但含费 10005 超现金，应逐手下调。
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00", bids=(("9.99", 50000),), asks=(("10.00", 50000),)),
            _frame(MAIN, D1, "09:30:03", "10.00", bids=(("9.99", 50000),), asks=(("10.00", 50000),)),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", limit_price="10.00", sizing_pct=100))
    # 默认 mandate 单票上限 20% 会先拒掉 100% 仓位；这里放开单票/总仓上限，只测现金缩手
    cfg = parse_replay_config(
        {
            "initial_capital": 100000,
            "account_rules": {"mandate": {"max_position_pct": 1.0, "max_gross_pct": 1.0}},
        }
    )
    r = _run([day], strategy, config=cfg)

    # 100000 / 10.00 = 10000 股 → 100000 元 + 26.00 费 > 100000，减一手 → 9900 股 = 99000 + 25.74
    assert r["orders"][0]["qty"] == 9900
    assert r["orders"][0]["filled_qty"] == 9900
    fill = r["fills"][0]
    assert fill["amount"] == "99000.00"
    assert fill["fee_total"] == "25.74"  # 佣金 24.75 + 过户费 0.99
    assert r["daily"][0]["cash"] == "974.26"
    # cost_price = (99000 + 25.74) / 9900 = 10.0026（4 位）
    assert r["closed_trades"] == []
    assert r["orders"][0]["avg_fill_price"] == "10.00"
    assert r["daily"][0]["end_equity"] == "99974.26"  # 974.26 + 9900×10.00


# ---------------------------------------------------------------------------
# T+1 / 平仓
# ---------------------------------------------------------------------------


def test_two_day_t_plus_one_stop_loss_and_closed_trade():
    d1 = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
        ],
    )
    d2 = _day(
        D2,
        [
            _frame(MAIN, D2, "09:30:00", "9.40", bids=(("9.39", 2000),), asks=(("9.40", 2000),)),
            _frame(MAIN, D2, "09:30:03", "9.40", bids=(("9.39", 2000),), asks=(("9.40", 2000),)),
        ],
        prev_close="10.00",
    )
    strategy = DeclarativeStrategy(
        name="auto_stop",
        # 卖出价默认=最新价 9.40，而 bid1=9.39 不交叉；下浮 30bp 吃买一
        params=ExecutionParams(sizing_pct=10, stop_loss_pct=5, price_offset_bps=30),
        universe_codes=(MAIN,),
    )
    r = _run([d1, d2], strategy)

    assert r["summary"]["orders_submitted"] == 2
    assert r["summary"]["closed_trades"] == 1
    # 买入：预算 10% = 10000，委托价 10.03（上浮 30bp 防滑点）→ 10000/10.03 取整 900 股；成交在卖一 10.00
    buy_order = r["orders"][0]
    assert buy_order["qty"] == 900
    assert buy_order["price"] == "10.03"
    assert buy_order["filled_amount"] == "9000.00"
    assert buy_order["fees_total"] == "5.09"
    trade = r["closed_trades"][0]
    assert trade["code"] == MAIN
    assert trade["qty"] == 900
    assert trade["entry_price"] == "10.0057"  # (9000 + 5.09) / 900
    assert trade["exit_price"] == "9.39"
    assert trade["exit_reason"] == "stop_loss"
    assert trade["entry_reason"] == "entry:none"
    assert trade["entry_session"] == "open_0930_1000"
    # 卖出：900×9.39=8451，佣金 5.00 + 印花税 4.23 + 过户费 0.08 = 9.31
    assert trade["exit_amount"] == "8451.00"
    assert trade["fees"] == "14.40"
    assert trade["pnl"] == "-563.44"
    assert trade["return_pct"] == pytest.approx(-563.44 / 9005.13, abs=1e-5)

    s = r["summary"]
    assert s["final_equity"] == "99436.60"
    assert s["realized_pnl"] == "-563.44"
    assert s["unrealized_pnl"] == "0.00"
    assert s["fees_total"] == "14.40"
    assert s["slippage_cost"] == "9.00"
    assert s["wins"] == 0 and s["losses"] == 1
    assert s["win_rate"] == 0.0
    assert s["profit_loss_ratio"] is None
    assert s["expectancy"] == pytest.approx(-563.44, abs=0.01)
    # 回撤按日终权益 100000 → 99436.60（成本价 4 位小数舍入与净额口径差 0.04）
    assert s["max_drawdown"] == pytest.approx(563.40 / 100000.0, abs=1e-6)
    assert s["trading_days"] == 2
    assert r["daily"][0]["end_equity"] == "99994.91"
    assert r["daily"][1]["end_equity"] == "99436.60"


def test_same_day_sell_rejected_then_next_day_sell_allowed():
    d1 = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
            _frame(MAIN, D1, "10:00:00", "10.00"),
            _frame(MAIN, D1, "10:00:03", "10.00"),
        ],
    )
    d2 = _day(
        D2,
        [
            _frame(MAIN, D2, "09:30:00", "10.00"),
            _frame(MAIN, D2, "09:30:03", "10.00"),
        ],
        prev_close="10.00",
    )
    strategy = _signals_strategy(
        _signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"),
        _signal(MAIN, Side.SELL, D1, "10:00:00", qty=1000, limit_price="10.00"),
        _signal(MAIN, Side.SELL, D2, "09:30:00", qty=1000, limit_price="9.99"),
    )
    r = _run([d1, d2], strategy)

    rej = r["rejections"]
    assert len(rej) == 1
    assert rej[0]["reason_code"] == "risk.insufficient_position"
    assert rej[0]["side"] == "sell"
    assert r["summary"]["t1_blocks"] == 1
    assert r["summary"]["rejection_counts"] == {"risk.insufficient_position": 1}
    assert r["summary"]["closed_trades"] == 1
    trade = r["closed_trades"][0]
    assert trade["exit_ts"].startswith("2026-11-03T09:30:03")
    assert trade["exit_price"] == "9.99"  # 卖单吃 bid1
    assert trade["fees"] == "15.20"  # 买 5.10 + 卖 10.10
    assert trade["pnl"] == "-25.20"
    assert r["summary"]["final_equity"] == "99974.80"


def test_unfilled_limit_order_expires_at_close_and_releases_freeze():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00", bids=(("9.98", 1000),), asks=(("10.05", 1000),)),
            _frame(MAIN, D1, "09:30:03", "10.00", bids=(("9.98", 1000),), asks=(("10.05", 1000),)),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    assert r["fills"] == []
    assert r["orders"][0]["status"] == "expired"
    assert r["orders"][0]["completed_at"] == "2026-11-02T15:00:00+08:00"
    assert r["summary"]["orders_filled"] == 0
    assert r["summary"]["orders_expired"] == 1
    assert r["gaps"]["counts"].get("book.no_fill_in_limit") == 1
    # 冻结在收盘时释放，不留悬空资金占用
    assert r["daily"][0]["cash"] == "100000.00"
    assert r["daily"][0]["end_equity"] == "100000.00"


def test_limit_up_sealed_queue_first_attempt_does_not_fill():
    # 一字涨停：ask 全空、bid1 == 涨停价 11.00。首次贴板只入队，不出成交。
    frames = [
        _frame(
            MAIN,
            D1,
            hms,
            "11.00",
            bids=(("11.00", 1_000_000),),
            asks=(),
            volume=100_000,
        )
        for hms in ("09:30:00", "09:30:03", "09:30:06")
    ]
    day = _day(D1, frames)
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="11.00"))
    r = _run([day], strategy)

    assert r["fills"] == []
    assert r["orders"][0]["status"] == "expired"
    assert r["gaps"]["counts"].get("book.limit_up_queued") == 1  # 同一张单连续同 gap 只记一次
    assert r["daily"][0]["cash"] == "100000.00"
    assert r["summary"]["orders_expired"] == 1


def test_limit_up_queue_fills_at_board_price_only_after_queue_drained():
    volumes = {
        "09:30:00": 100_000,
        "09:30:03": 100_000,
        "09:30:06": 1_100_000,
        "09:30:09": 1_200_000,
        "09:30:12": 1_300_000,
    }
    frames = [
        _frame(
            MAIN,
            D1,
            hms,
            "11.00",
            bids=(("11.00", 1_000_000),),
            asks=(),
            volume=vol,
        )
        for hms, vol in volumes.items()
    ]
    day = _day(D1, frames)
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="11.00"))
    r = _run([day], strategy)

    assert len(r["fills"]) == 1
    fill = r["fills"][0]
    assert fill["price"] == "11.00"  # 板价成交，不按信号价任意成交
    assert fill["qty"] == 1000
    assert fill["ts"].startswith("2026-11-02T09:30:12")
    assert fill["fee_total"] == "5.11"
    assert r["orders"][0]["status"] == "filled"
    assert r["summary"]["fees_total"] == "5.11"


# ---------------------------------------------------------------------------
# 缺数据 / 过期 / 拒单闸门
# ---------------------------------------------------------------------------


def test_missing_book_gap_not_filled_not_zeroed():
    day = _day(
        D1,
        [
            ReplayFrame(code=MAIN, ts=_at(D1, "09:30:00"), price=Decimal("10.00"), source="quote_tick"),
            ReplayFrame(code=MAIN, ts=_at(D1, "09:30:03"), price=Decimal("10.00"), source="quote_tick"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    assert r["fills"] == []
    assert r["orders"][0]["status"] == "expired"
    assert r["gaps"]["counts"].get("book.missing") == 1
    assert r["gaps"]["events"][0]["gap"] == "book.missing"
    assert r["data_quality"]["symbol_days_missing_book"] == 1
    assert r["data_quality"]["missing_data_ratio"] == 0.5
    assert r["daily"][0]["cash"] == "100000.00"


def test_stale_book_is_gap_and_blocks_match():
    # 订单在 09:30:00 提交；下一个决策时点 09:30:20 时盘口已过期 20s > 10s，不撮合。
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            ReplayFrame(
                code=MAIN,
                ts=_at(D1, "09:30:20"),
                price=Decimal("10.00"),
                source="quote_tick",
            ),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    assert r["fills"] == []
    assert r["gaps"]["counts"].get("book.stale") == 1
    assert r["orders"][0]["status"] == "expired"


def test_stale_quote_is_rejected_at_submit():
    day = _day(D1, [_frame(MAIN, D1, "09:30:00", "10.00")])
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:32:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    assert r["orders"] == []
    assert r["rejections"][0]["reason_code"] == "quote.stale"
    assert r["summary"]["orders_submitted"] == 0


def test_missing_quote_rejected_with_quote_missing():
    day = _day(D1, [])
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    assert r["orders"] == []
    assert r["rejections"][0]["reason_code"] == "quote.missing"
    assert r["data_quality"]["missing_data_ratio"] == 1.0
    codes = {w["code"] for w in r["summary"]["warnings"]}
    assert "coverage_low" in codes
    assert r["summary"]["conclusion_allowed"] is False


def test_price_outside_limit_band_rejected():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="12.00"))
    r = _run([day], strategy)

    assert r["orders"] == []
    assert r["rejections"][0]["reason_code"] == "risk.price_out_of_cage"


def test_board_rule_blocks_gem_by_default_and_allows_when_configured():
    day = _day(
        D1,
        [
            _frame(GEM, D1, "09:30:00", "10.00", bids=(("9.99", 2000),), asks=(("10.00", 2000),)),
            _frame(GEM, D1, "09:30:03", "10.00", bids=(("9.99", 2000),), asks=(("10.00", 2000),)),
        ],
        codes=(GEM,),
    )
    strategy = _signals_strategy(_signal(GEM, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    default_run = _run([day], strategy)
    assert default_run["orders"] == []
    assert default_run["rejections"][0]["reason_code"] == "risk.mandate.board"

    gem_cfg = parse_replay_config({"initial_capital": 100000, "account_rules": {"allowed_boards": "all"}})
    allowed_run = _run([day], strategy, config=gem_cfg)
    assert allowed_run["summary"]["orders_filled"] == 1
    assert allowed_run["rejections"] == []


def test_mandate_position_cap_and_max_trades_reject():
    frames = [
        _frame(MAIN, D1, "09:30:00", "10.00"),
        _frame(MAIN, D1, "09:30:03", "10.00"),
        _frame("600519", D1, "09:30:00", "10.00"),
        _frame("600519", D1, "09:30:03", "10.00"),
    ]
    day = _day(D1, frames, codes=(MAIN, "600519"))

    # 单票仓位上限 5%：sizing 10% 超限
    pos_cfg = parse_replay_config(
        {"initial_capital": 100000, "account_rules": {"mandate": {"max_position_pct": 0.05}}}
    )
    r1 = _run(
        [day],
        _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", limit_price="10.00", sizing_pct=10)),
        config=pos_cfg,
    )
    assert r1["orders"] == []
    assert r1["rejections"][0]["reason_code"] == "risk.mandate.position"

    # 每日委托笔数上限 1：第二只票被拒
    trades_cfg = parse_replay_config(
        {"initial_capital": 100000, "account_rules": {"mandate": {"max_trades_per_day": 1}}}
    )
    r2 = _run(
        [day],
        _signals_strategy(
            _signal(MAIN, Side.BUY, D1, "09:30:00", limit_price="10.00", sizing_pct=5),
            _signal("600519", Side.BUY, D1, "09:30:00", limit_price="10.00", sizing_pct=5),
        ),
        config=trades_cfg,
    )
    assert r2["summary"]["orders_submitted"] == 1
    assert r2["summary"]["rejection_counts"] == {"risk.mandate.trades": 1}


def test_max_orders_cap_rejects_further_intents():
    frames = [
        _frame(MAIN, D1, "09:30:00", "10.00"),
        _frame(MAIN, D1, "09:30:03", "10.00"),
        _frame(MAIN, D1, "09:31:00", "10.00"),
    ]
    day = _day(D1, frames)
    cfg = parse_replay_config({"initial_capital": 100000, "max_orders": 1})
    strategy = _signals_strategy(
        _signal(MAIN, Side.BUY, D1, "09:30:00", qty=100, limit_price="10.00"),
        _signal(MAIN, Side.BUY, D1, "09:30:00", qty=100, limit_price="10.00"),
    )
    r = _run([day], strategy, config=cfg)

    assert r["summary"]["orders_submitted"] == 1
    assert r["summary"]["rejection_counts"] == {"replay.max_orders": 1}


def test_empty_frame_is_gap_not_zero_price():
    day = _day(
        D1,
        [
            ReplayFrame(code=MAIN, ts=_at(D1, "09:30:00"), price=None, book=None, source="gap_only"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    # 空帧不当作 0 价成交；09:30:00 无行情 → 拒单 quote.missing，09:30:03 的帧只供后续可见
    assert r["fills"] == []
    assert r["rejections"][0]["reason_code"] == "quote.missing"
    assert r["gaps"]["counts"].get("frame.empty") == 1
    assert r["data_quality"]["frames_without_price"] == 1


# ---------------------------------------------------------------------------
# 覆盖度 / 指标 / 拆分
# ---------------------------------------------------------------------------


def test_coverage_low_warning_and_missing_ratio():
    frames = [
        _frame(MAIN, D1, "09:30:00", "10.00"),
        _frame(MAIN, D1, "09:30:03", "10.00"),
    ]
    day = _day(D1, frames, codes=(MAIN, "600519", "601318"))
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    dq = r["data_quality"]
    assert dq["symbol_days_total"] == 3
    assert dq["symbol_days_with_frames"] == 1
    assert dq["symbol_days_with_book"] == 1
    assert dq["missing_data_ratio"] == pytest.approx(4 / 6, abs=1e-5)
    codes = {w["code"] for w in r["summary"]["warnings"]}
    assert "coverage_low" in codes
    assert r["summary"]["conclusion_allowed"] is False
    assert "数据覆盖不足" in r["summary"]["conclusion_note"]


def test_breakdowns_by_regime_session_and_sample_warning():
    d1 = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
        ],
        regime="repair",
    )
    d2 = _day(
        D2,
        [
            _frame(MAIN, D2, "13:30:00", "10.00"),
            _frame(MAIN, D2, "13:30:03", "10.00"),
        ],
        prev_close="10.00",
        regime="ice",
    )
    strategy = _signals_strategy(
        _signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"),
        _signal(MAIN, Side.SELL, D2, "13:30:00", qty=1000, limit_price="9.99"),
    )
    r = _run([d1, d2], strategy)

    mb = r["metrics_by"]
    assert mb["by_board"]["available"] is True
    assert mb["by_board"]["groups"]["main"]["trades"] == 1
    assert mb["by_board"]["groups"]["main"]["insufficient_sample"] is True
    assert "warning" in mb["by_board"]["groups"]["main"]

    assert mb["by_session"]["available"] is True
    assert mb["by_session"]["groups"]["open_0930_1000"]["trades"] == 1

    phase = mb["by_market_phase"]
    assert phase["available"] is True
    assert set(phase["groups"]) == {"repair"}
    assert phase["groups"]["repair"]["trades"] == 1

    trade = r["closed_trades"][0]
    assert trade["entry_regime"] == "repair"
    assert trade["exit_reason"] == "signal"


def test_market_phase_breakdown_unavailable_without_regime():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:30:03", "10.00"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    phase = r["metrics_by"]["by_market_phase"]
    assert phase["available"] is False
    assert phase["gap"] == "market_phase_unavailable"
    assert phase["groups"] == {}
    assert "market_phase_unavailable" in {w["code"] for w in r["summary"]["warnings"]}


def test_conclusion_gate_requires_samples_and_coverage():
    day = _day(D1, [_frame(MAIN, D1, "09:30:00", "10.00"), _frame(MAIN, D1, "09:30:03", "10.00")])
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    s = r["summary"]
    assert s["conclusion_allowed"] is False
    assert "合成场景" in s["conclusion_note"]
    codes = {w["code"] for w in s["warnings"]}
    assert {"synthetic_input", "no_trades", "history_short"} <= codes
    assert r["input"]["synthetic"] is True
    assert r["strategy"]["synthetic"] is True


# ---------------------------------------------------------------------------
# 请求 / 配置解析
# ---------------------------------------------------------------------------


def _base_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "start_date": "2026-11-02",
        "end_date": "2026-11-03",
        "codes": [MAIN],
        "strategy": {"kind": "declarative", "params": {"sizing_pct": 10}},
    }
    payload.update(overrides)
    return payload


def test_parse_request_valid_and_defaults():
    req = parse_intraday_replay_request(_base_payload(snapshot_id="snap-1"))
    assert req.start_date == D1 and req.end_date == D2
    assert req.codes == (MAIN,)
    assert req.strategy.kind == "declarative"
    assert req.strategy.params.sizing_pct == 10.0
    assert req.snapshot_id == "snap-1"
    assert req.config.initial_capital == Decimal(1000000)
    assert req.strategy.synthetic is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update({"unknown": 1}),
        lambda p: p.update({"start_date": "2026-11-03", "end_date": "2026-11-02"}),
        lambda p: p.update({"end_date": "2027-03-01"}),  # > 90 自然日
        lambda p: p.update({"codes": []}),
        lambda p: p.update({"codes": [f"60{i:04d}" for i in range(201)]}),
        lambda p: p.update({"strategy": {"kind": "bogus"}}),
        lambda p: p.update({"strategy": {"params": {"sizing_pct": 0}}}),
        lambda p: p.update({"strategy": {"params": {"sizing_pct": 101}}}),
        lambda p: p.update({"strategy": {"params": {"stop_loss_pct": 0}}}),
        lambda p: p.update({"strategy": {"params": {"price_offset_bps": 501}}}),
        lambda p: p.update({"strategy": {"params": {"trigger": "pullback"}}}),
        lambda p: p.update({"strategy": {"params": {"unknown_param": 1}}}),
        lambda p: p.update({"strategy": {"kind": "declarative", "params": {}, "screen": {}}}),
        lambda p: p.update({"strategy": {"kind": "playbook"}}),
        lambda p: p.update({"strategy": {"kind": "playbook", "playbook_key": "daban", "signals": [{"code": MAIN, "side": "BUY", "at": "09:30:00"}]}}),
        lambda p: p.update({"strategy": {"kind": "screen"}}),
        lambda p: p.update({"strategy": {"kind": "screen", "screen": {"unknown": 1}}}),
        lambda p: p.update(
            {"strategy": {"signals": [{"code": MAIN, "side": "HOLD", "at": "09:30:00"}]}}
        ),
        lambda p: p.update({"config": {"unknown_key": 1}}),
        lambda p: p.update({"config": {"max_orders": 5000}}),
        lambda p: p.update({"config": {"initial_capital": 100}}),
        lambda p: p.update({"snapshot_id": "x" * 129}),
    ],
)
def test_parse_request_rejects_invalid(mutate):
    payload = _base_payload()
    mutate(payload)
    with pytest.raises(InvalidArgument) as ei:
        parse_intraday_replay_request(payload)
    assert ei.value.code == "replay.invalid_request"


def test_signals_limit_and_declarative_without_codes():
    signals = [{"code": MAIN, "side": "BUY", "at": "09:30:00"}] * (MAX_REPLAY_SIGNALS + 1)
    payload = _base_payload(codes=[], strategy={"signals": signals})
    with pytest.raises(InvalidArgument) as ei:
        parse_intraday_replay_request(payload)
    assert ei.value.code == "replay.invalid_request"

    ok_payload = _base_payload(
        codes=[],
        strategy={"signals": [{"code": MAIN, "side": "BUY", "at": "09:30:00", "date": "2026-11-02"}]},
    )
    req = parse_intraday_replay_request(ok_payload)
    assert req.strategy.synthetic is True
    assert req.strategy.signals[0].side is Side.BUY


def test_playbook_template_mapping_and_unsupported_keys():
    payload = _base_payload(
        strategy={
            "kind": "playbook",
            "playbook_key": "daban",
            "template": {
                "mode": "daban",
                "sizing_pct": 30,
                "stop_loss_pct": -5,
                "take_profit_pct": 8,
                "entry_window": ["09:35", "10:30"],
                "exit": {"time": "14:50"},
                "max_positions": 3,
                "custom_field": "ignored",
                "another": 1,
            },
            "params": {"sizing_pct": 15},
        }
    )
    req = parse_intraday_replay_request(payload)
    p = req.strategy.params
    assert req.strategy.kind == "playbook"
    assert req.strategy.playbook_key == "daban"
    assert p.sizing_pct == 15.0  # 显式 params 覆盖模板
    assert p.stop_loss_pct == 5.0
    assert p.take_profit_pct == 8.0
    assert p.entry_start == time(9, 35)
    assert p.entry_end == time(10, 30)
    assert p.exit_time == time(14, 50)
    assert p.max_positions == 3
    assert req.strategy.unsupported_template_keys == ("another", "custom_field")


def test_parse_config_bounds():
    cfg = parse_replay_config(
        {
            "initial_capital": 50000,
            "max_orders": 10,
            "let_ratio": 0.5,
            "queue_enabled": False,
            "market_regimes": {"2026-11-02": "repair"},
            "account_rules": {"allowed_boards": "all", "mandate": {"max_position_pct": 0.1}},
        }
    )
    assert cfg.initial_capital == Decimal(50000)
    assert cfg.max_orders == 10
    assert cfg.let_ratio == 0.5
    assert cfg.queue_enabled is False
    assert cfg.market_regimes == {D1: "repair"}
    assert cfg.account_rules.mandate.max_position_pct == Decimal("0.1")


def test_engine_rejects_empty_or_oversized_day_list():
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    with pytest.raises(InvalidArgument) as ei:
        run_intraday_replay([], strategy, ReplayConfig())
    assert ei.value.code == "replay.no_trading_days"

    days = [
        _day(D1.fromordinal(D1.toordinal() + i), [_frame(MAIN, D1.fromordinal(D1.toordinal() + i), "09:30:00", "10.00")])
        for i in range(21)
    ]
    with pytest.raises(InvalidArgument) as ei2:
        run_intraday_replay(days, strategy, ReplayConfig())
    assert ei2.value.code == "replay.too_many_days"

    with pytest.raises(InvalidArgument) as ei3:
        run_intraday_replay([days[0], days[0]], strategy, ReplayConfig())
    assert ei3.value.code == "replay.invalid_days"


def test_off_day_frames_are_ignored_and_counted():
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D2, "09:30:00", "10.00"),
        ],
    )
    strategy = _signals_strategy(_signal(MAIN, Side.BUY, D1, "09:30:00", qty=1000, limit_price="10.00"))
    r = _run([day], strategy)

    assert r["data_quality"]["ignored_off_day_frames"] == 1
    assert r["data_quality"]["frame_count"] == 1


# ---------------------------------------------------------------------------
# 与模拟盘撮合纯逻辑同口径对照（直接调 plan_order_fills 对比引擎成交/费用）
# ---------------------------------------------------------------------------


def test_engine_fills_match_plan_order_fills_directly():
    from app.trading.domain.matching import QueueState, plan_order_fills
    from app.trading.domain.models import ZERO

    ts0 = _at(D1, "09:30:00")
    book0 = BookView(
        code=MAIN,
        bids=(BookLevel(Decimal("9.99"), 1000),),
        asks=(BookLevel(Decimal("10.00"), 500), BookLevel(Decimal("10.02"), 500)),
        ts=ts0,
        ingested_at=ts0,
        trade_date=D1,
        source="quote_book",
    )
    direct = plan_order_fills(
        side=Side.BUY,
        limit_price=Decimal("10.02"),
        remaining_qty=800,
        book=book0,
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        state=QueueState(),
        let_ratio=0.0,
        volume_now=100_000,
        prior_amount=ZERO,
        cash_for_order=Decimal(100000),
        qty_for_order=800,
        queue_enabled=True,
        fill_probability=None,
        order_key="1",
        now=ts0,
    )
    assert direct.plan.fills, "fixture 应能成交"

    frames = [
        ReplayFrame(
            code=MAIN,
            ts=ts0,
            price=Decimal("10.00"),
            volume=100_000,
            book=book0,
            source="quote_tick+quote_book",
            ingested_at=ts0,
            trade_date=D1,
        ),
        ReplayFrame(
            code=MAIN,
            ts=_at(D1, "09:30:03"),
            price=Decimal("10.02"),
            volume=101_000,
            book=book0,
            source="quote_tick+quote_book",
            ingested_at=ts0,
            trade_date=D1,
        ),
    ]
    day = ReplayDay(
        trade_date=D1,
        prev_closes={MAIN: Decimal("10.00")},
        frames=tuple(frames),
        instruments={MAIN: ReplayInstrument(code=MAIN, name="测试股份")},
    )
    strategy = _signals_strategy(
        _signal(MAIN, Side.BUY, D1, "09:30:00", qty=800, limit_price="10.02")
    )
    result = run_intraday_replay(
        [day],
        strategy,
        ReplayConfig(initial_capital=Decimal(100000)),
    )

    engine_fills = result["fills"]
    assert [(f["price"], f["qty"]) for f in engine_fills] == [
        (str(money_value(f.price)), f.qty) for f in direct.plan.fills
    ]
    direct_fee_total = sum((f.fee.total for f in direct.plan.fills), ZERO)
    order = result["orders"][0]
    assert order["filled_qty"] == sum(f.qty for f in direct.plan.fills)
    assert order["filled_amount"] == str(
        sum((f.amount for f in direct.plan.fills), ZERO).quantize(Decimal("0.01"))
    )
    # 费用：逐档 fee_delta 累加，与直调 plan_order_fills 一致（含首笔最低佣金、换档不重复收）
    assert order["fees_total"] == str(direct_fee_total.quantize(Decimal("0.01")))
    assert order["avg_fill_price"] == str(
        (sum((f.amount for f in direct.plan.fills), ZERO) / sum(f.qty for f in direct.plan.fills))
        .quantize(Decimal("0.01"))
    )
    # 滑点口径：相对中间价（book.mid），与 MatchPlan.slippage 同方向同数值
    expected_slip_cost = sum(
        ((f.price - direct.plan.benchmark) * f.qty for f in direct.plan.fills), ZERO
    )
    assert result["summary"]["slippage_cost"] == str(expected_slip_cost.quantize(Decimal("0.01")))
    # 引擎逐笔滑点用原始成交价（未取整），MatchPlan.slippage 用 2 位小数均价对比中间价：
    # 同一盘口下二者只差分位舍入（本样例 12.5063 vs 15.0075 bps），口径差异见文档
    manual_bps = sum(
        (((f.price - direct.plan.benchmark) / direct.plan.benchmark * 10000) * f.qty)
        for f in direct.plan.fills
    ) / sum(f.qty for f in direct.plan.fills)
    assert result["summary"]["slippage_bps_avg"] == pytest.approx(float(manual_bps), abs=0.001)
    assert abs(
        result["summary"]["slippage_bps_avg"] - float(direct.plan.slippage) * 10000
    ) < 5.0


def money_value(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


def test_replay_order_enter_terminal_stamps_completed_at_and_rejects_bad_transitions() -> None:
    """回放委托终态统一入口：与 `Order.enter_terminal` 同契约，输出时间口径一致。"""
    order = ReplayOrder(id=1, code=MAIN, side=Side.BUY, price=Decimal("10.00"), qty=100)
    filled_at = _at(D1, "10:00:00")
    order.enter_terminal(OrderStatus.FILLED, at=filled_at)
    assert order.status is OrderStatus.FILLED
    assert order.completed_at == filled_at

    # 终态→终态拒绝，不覆盖完成时间
    with pytest.raises(Conflict) as conflict:
        order.enter_terminal(OrderStatus.EXPIRED, at=_at(D1, "15:00:00"))
    assert conflict.value.code == "order.status_not_open"
    assert order.status is OrderStatus.FILLED
    assert order.completed_at == filled_at

    # 非终态目标拒绝，不动任何字段
    partial = ReplayOrder(
        id=2,
        code=MAIN,
        side=Side.BUY,
        price=Decimal("10.00"),
        qty=100,
        status=OrderStatus.PARTIAL,
    )
    with pytest.raises(InvalidArgument) as invalid:
        partial.enter_terminal(OrderStatus.PARTIAL, at=filled_at)
    assert invalid.value.code == "order.status_not_terminal"
    assert partial.status is OrderStatus.PARTIAL
    assert partial.completed_at is None
