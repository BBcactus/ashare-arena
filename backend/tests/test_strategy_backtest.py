"""回测基线：防未来函数 + 快照/策略/结算的口径测试（纯函数，不需数据库）。

防未来函数是**结构性**的（见 `app/strategy/domain/backtest.py` 模块 docstring），
这里逐条钉住四道闸：
1. `MarketSnapshot` 构造期拒绝晚于 `trade_date` 的 bar；
2. `MarketReplay._validate` 对晚于行情最后一天的日期直接报错，不静默当成「没信号」；
3. `Strategy` 协议只接快照，拿不到数据库句柄与执行价；
4. 执行价（T+1/T+2 开盘）只在策略返回之后由 replay 层查，策略无从偷看。
"""
from __future__ import annotations

import inspect
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.shared.infra.calendar import NoTradingDayError, TradingCalendar
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import ListingPosition
from app.strategy.application.backtest import (
    MarketReplay,
    ReplayData,
    replay_strategy,
)
from app.strategy.domain.backtest import (
    BacktestReport,
    Bar,
    BuyIntent,
    FutureDataError,
    Ma20VolumeBreakout,
    MarketSnapshot,
    compound,
    find_volume_anomalies,
    max_drawdown,
    simulate_trade,
)

#: 一个「放量突破」的合成基准：29 天横盘 10 元、1 万手级别成交，最后一天放量站上 MA20。
BASE_DAY = date(2026, 9, 1)
FLAT_VOLUME = 5_000_000
FLAT_CLOSE = Decimal("10.00")


def _bar(
    day: date,
    *,
    code: str = "000001",
    close: Decimal = FLAT_CLOSE,
    volume: int = FLAT_VOLUME,
    amount: Decimal | None = None,
    open_: Decimal | None = None,
) -> Bar:
    price = open_ if open_ is not None else close
    return Bar(
        code=code,
        trade_date=day,
        open=price,
        high=max(price, close),
        low=min(price, close),
        close=close,
        volume=volume,
        amount=amount if amount is not None else close * volume,
        change_pct=Decimal(0),
    )


def _series(count: int = 30, *, code: str = "000001", **last: object) -> tuple[Bar, ...]:
    """`count` 根日线：前 `count-1` 根横盘，最后一根由 `**last` 指定。"""
    bars = [_bar(BASE_DAY + timedelta(days=offset), code=code) for offset in range(count - 1)]
    bars.append(_bar(BASE_DAY + timedelta(days=count - 1), code=code, **last))  # type: ignore[arg-type]
    return tuple(bars)


def _snapshot(
    bars: tuple[Bar, ...],
    *,
    code: str = "000001",
    name: str = "平安银行",
    trade_date: date | None = None,
    unreliable: frozenset[str] = frozenset(),
) -> MarketSnapshot:
    return MarketSnapshot(
        trade_date=trade_date or bars[-1].trade_date,
        bars={code: bars},
        universe={code: name},
        unreliable_volume=unreliable,
    )


# ---------------------------------------------------------------- 闸门 1：快照


def test_snapshot_rejects_future_bar() -> None:
    """快照里出现晚于 trade_date 的 bar 必须炸掉，不能静默截断。"""
    bars = _series()
    with pytest.raises(FutureDataError, match="含未来数据"):
        MarketSnapshot(trade_date=bars[-2].trade_date, bars={"000001": bars})


def test_snapshot_rejects_unordered_bars() -> None:
    bars = _series()
    with pytest.raises(InvalidArgument, match="升序"):
        MarketSnapshot(trade_date=bars[-1].trade_date, bars={"000001": bars[::-1]})


def test_snapshot_bar_reports_suspension() -> None:
    """停牌（当日无 bar）返回 None，而不是拿上一日的价格顶替。"""
    bars = _series()
    snapshot = MarketSnapshot(trade_date=bars[-1].trade_date + timedelta(days=1), bars={"000001": bars})
    assert snapshot.bar("000001") is None


# ---------------------------------------------------------- 闸门 2：日期校验


def test_validate_rejects_future_date() -> None:
    calendar = TradingCalendar.from_dates([BASE_DAY, BASE_DAY + timedelta(days=1)])
    future = calendar.last + timedelta(days=1)
    with pytest.raises(FutureDataError, match="回测不能用未来数据"):
        MarketReplay._validate(calendar, [future])


def test_validate_rejects_non_trading_day() -> None:
    calendar = TradingCalendar.from_dates([BASE_DAY, BASE_DAY + timedelta(days=2)])
    with pytest.raises(NoTradingDayError, match="不是交易日"):
        MarketReplay._validate(calendar, [BASE_DAY + timedelta(days=1)])


def test_validate_rejects_empty_calendar() -> None:
    with pytest.raises(NoTradingDayError, match="交易日历为空"):
        MarketReplay._validate(TradingCalendar.from_dates([]), [BASE_DAY])


# ---------------------------------------------------- 闸门 3：策略签名只接快照


def test_strategy_signature_only_takes_snapshot() -> None:
    """策略拿不到 session / 执行价：签名里多一个参数就说明未来函数有入口。"""
    parameters = list(inspect.signature(Ma20VolumeBreakout.select).parameters)
    assert parameters == ["self", "snapshot"]


def test_strategy_protocol_is_satisfied() -> None:
    from app.strategy.domain.backtest import Strategy

    assert isinstance(Ma20VolumeBreakout(), Strategy)


# ------------------------------------------------------------------ 基线策略


def test_breakout_selects_stock() -> None:
    snapshot = _snapshot(_series(close=Decimal("10.50"), volume=FLAT_VOLUME * 3))
    intents = Ma20VolumeBreakout().select(snapshot)
    assert [intent.code for intent in intents] == ["000001"]
    assert intents[0].score == pytest.approx(3.0)


@pytest.mark.parametrize(
    ("case", "last"),
    [
        ("跌破均线", {"close": Decimal("9.90"), "volume": FLAT_VOLUME * 3}),
        ("量比不足", {"close": Decimal("10.50"), "volume": FLAT_VOLUME}),
        ("成交额不足", {"close": Decimal("10.50"), "volume": 300_000}),
    ],
)
def test_breakout_filters(case: str, last: dict[str, object]) -> None:
    assert Ma20VolumeBreakout().select(_snapshot(_series(**last))) == (), case


def test_breakout_skips_limit_up_close() -> None:
    """收盘就是涨停价：买不到，不是「买得贵」。主板 10% → 10.00 × 1.1 = 11.00。"""
    snapshot = _snapshot(_series(close=Decimal("11.00"), volume=FLAT_VOLUME * 3))
    assert Ma20VolumeBreakout().select(snapshot) == ()


def test_breakout_skips_st_and_delisting() -> None:
    bars = _series(close=Decimal("10.50"), volume=FLAT_VOLUME * 3)
    for name in ("ST海航", "退市海航"):
        snapshot = _snapshot(bars, name=name)
        assert Ma20VolumeBreakout().select(snapshot) == (), name


def test_breakout_skips_unreliable_volume() -> None:
    """成交量口径错的票（2026-11-20 那类事故）不能拿「放量」当真信号。"""
    snapshot = _snapshot(
        _series(close=Decimal("10.50"), volume=FLAT_VOLUME * 3), unreliable=frozenset({"000001"})
    )
    assert Ma20VolumeBreakout().select(snapshot) == ()


def test_breakout_caps_top_n() -> None:
    bars = {}
    for index in range(8):
        code = f"00000{index}"
        series = _series(close=Decimal("10.50"), volume=FLAT_VOLUME * (index + 2), code=code)
        bars[code] = series
    snapshot = MarketSnapshot(
        trade_date=BASE_DAY + timedelta(days=29),
        bars=bars,
        universe={code: "平安银行" for code in bars},
    )
    intents = Ma20VolumeBreakout(top_n=3).select(snapshot)
    assert [intent.code for intent in intents] == ["000007", "000006", "000005"]


# ---------------------------------------------------------------- 量能异常检测


def test_volume_anomaly_flags_unit_error() -> None:
    """成交额不变、成交量缩小 100 倍（「手」混进「股」）→ VWAP 跳 100 倍。"""
    bars = list(_series())
    last = bars[-1]
    bars[-1] = Bar(
        code=last.code,
        trade_date=last.trade_date,
        open=last.open,
        high=last.high,
        low=last.low,
        close=last.close,
        volume=last.volume // 100,
        amount=last.amount,
    )
    assert find_volume_anomalies(bars) == ("000001",)


def test_volume_anomaly_ignores_normal_days() -> None:
    assert find_volume_anomalies(_series(close=Decimal("10.50"), volume=FLAT_VOLUME * 3)) == ()


def test_volume_anomaly_ignores_missing_amount() -> None:
    bars = list(_series())
    last = bars[-1]
    bars[-1] = Bar(
        code=last.code,
        trade_date=last.trade_date,
        open=last.open,
        high=last.high,
        low=last.low,
        close=last.close,
        volume=last.volume,
        amount=None,
    )
    assert find_volume_anomalies(bars) == ()


# ------------------------------------------------------------------ 结算与统计


def test_simulate_trade_charges_fees() -> None:
    trade = simulate_trade(
        signal_date=BASE_DAY,
        intent=BuyIntent(code="000001", score=1.0, reason="test"),
        name="平安银行",
        entry_date=BASE_DAY + timedelta(days=1),
        entry_price=Decimal("10.00"),
        exit_date=BASE_DAY + timedelta(days=2),
        exit_price=Decimal("11.00"),
    )
    assert trade.gross_return == pytest.approx(0.10)
    # 买 10 万：佣金 25 + 过户费 1；卖 11 万：佣金 27.5 + 印花税 55 + 过户费 1.1
    assert trade.fee == Decimal("109.60")
    assert trade.net_return == pytest.approx(0.098904)


def test_simulate_trade_rejects_non_positive_price() -> None:
    with pytest.raises(InvalidArgument, match="成交价必须为正"):
        simulate_trade(
            signal_date=BASE_DAY,
            intent=BuyIntent(code="000001", score=1.0, reason="test"),
            name="平安银行",
            entry_date=BASE_DAY + timedelta(days=1),
            entry_price=Decimal(0),
            exit_date=BASE_DAY + timedelta(days=2),
            exit_price=Decimal("11.00"),
        )


def test_max_drawdown() -> None:
    assert max_drawdown(compound([0.10, -0.1818])) == pytest.approx(-0.1818, abs=1e-4)
    assert max_drawdown([1.0, 1.1, 1.2]) == 0.0


def test_report_statistics() -> None:
    trade = simulate_trade(
        signal_date=BASE_DAY,
        intent=BuyIntent(code="000001", score=1.0, reason="test"),
        name="平安银行",
        entry_date=BASE_DAY + timedelta(days=1),
        entry_price=Decimal("10.00"),
        exit_date=BASE_DAY + timedelta(days=2),
        exit_price=Decimal("10.50"),
    )
    report = BacktestReport(
        strategy="test",
        params={},
        start=BASE_DAY,
        end=BASE_DAY,
        trades=(trade,),
        daily_returns=((BASE_DAY, trade.net_return),),
        benchmark_returns=((BASE_DAY, 0.01),),
    )
    assert report.count == 1
    assert report.win_rate == 1.0
    assert report.avg_return == pytest.approx(trade.net_return)
    assert report.summary()["excess_avg_return"] == pytest.approx(
        round(trade.net_return - 0.01, 6)
    )


# ------------------------------------------------------------------- 重放


class _AlwaysBuy:
    name = "always_buy"

    def __init__(self, code: str = "000001") -> None:
        self._code = code

    def select(self, snapshot: MarketSnapshot) -> list[BuyIntent]:
        return [BuyIntent(code=self._code, score=1.0, reason="test")]


def _replay_data(
    bars: tuple[Bar, ...],
    opens: dict[date, dict[str, Decimal]],
    *,
    calendar_extra: tuple[date, ...] = (),
) -> ReplayData:
    days = sorted({bar.trade_date for bar in bars} | set(opens) | set(calendar_extra))
    return ReplayData(
        calendar=TradingCalendar.from_dates(days),
        snapshots={bars[-1].trade_date: _snapshot(bars)},
        opens=opens,
    )


def test_replay_settles_next_open_to_next_next_open() -> None:
    bars = _series()
    entry_day = bars[-1].trade_date + timedelta(days=1)
    exit_day = bars[-1].trade_date + timedelta(days=2)
    data = _replay_data(
        bars,
        {
            entry_day: {"000001": Decimal("10.00")},
            exit_day: {"000001": Decimal("10.50")},
        },
    )
    report = replay_strategy(data, _AlwaysBuy())
    assert report.count == 1
    assert report.trades[0].entry_date == entry_day
    assert report.trades[0].exit_date == exit_day
    assert report.trades[0].net_return < 0.05  # 毛收益 5%，扣费后略低


def test_replay_skips_limit_up_open() -> None:
    """T+1 开盘即涨停（= 昨收 × 1.1）买不进去，记为跳过而不是亏损。"""
    bars = _series()
    entry_day = bars[-1].trade_date + timedelta(days=1)
    exit_day = bars[-1].trade_date + timedelta(days=2)
    data = _replay_data(
        bars,
        {
            entry_day: {"000001": Decimal("11.00")},
            exit_day: {"000001": Decimal("12.00")},
        },
    )
    report = replay_strategy(data, _AlwaysBuy())
    assert report.count == 0
    assert report.skips == {"T+1 一字涨停（买不进）": 1}


def test_replay_skips_unsuspension() -> None:
    """T+1/T+2 有交易日但该票没有行情（停牌）→ 记为跳过。"""
    bars = _series()
    entry_day = bars[-1].trade_date + timedelta(days=1)
    exit_day = bars[-1].trade_date + timedelta(days=2)
    data = _replay_data(bars, {}, calendar_extra=(entry_day, exit_day))
    report = replay_strategy(data, _AlwaysBuy())
    assert report.count == 0
    assert report.skips == {"停牌（T+1/T+2 无行情）": 1}


def test_replay_skips_window_tail() -> None:
    """窗口最后一天算不出 T+2，必须记「无法结算」而不是当成 0 收益。"""
    bars = _series()
    days = [bar.trade_date for bar in bars]
    data = ReplayData(
        calendar=TradingCalendar.from_dates(days),
        snapshots={days[-1]: _snapshot(bars)},
        opens={},
    )
    report = replay_strategy(data, _AlwaysBuy())
    assert report.count == 0
    assert report.skips == {"窗口末端无 T+1/T+2 交易日，无法结算": 1}
    assert report.daily_returns == ()


def test_breakout_keeps_no_limit_listing_day_close() -> None:
    """上市第 1 个交易日无涨跌幅：收盘 11.00 不是涨停价，不能被涨停过滤挡掉。"""
    bars = _series(code="001381", close=Decimal("11.00"), volume=FLAT_VOLUME * 3)
    listing = {"001381": ListingPosition(1, bars[-1].trade_date)}
    snapshot = MarketSnapshot(
        trade_date=bars[-1].trade_date,
        bars={"001381": bars},
        universe={"001381": "某主板新股"},
        listing=listing,
    )
    assert [intent.code for intent in Ma20VolumeBreakout().select(snapshot)] == ["001381"]


def test_breakout_still_skips_limit_up_without_listing_info() -> None:
    """回归：没有上市信息时，收盘涨停仍然被过滤（与改动前一致）。"""
    bars = _series(code="001381", close=Decimal("11.00"), volume=FLAT_VOLUME * 3)
    snapshot = MarketSnapshot(
        trade_date=bars[-1].trade_date,
        bars={"001381": bars},
        universe={"001381": "某主板新股"},
    )
    assert Ma20VolumeBreakout().select(snapshot) == ()
