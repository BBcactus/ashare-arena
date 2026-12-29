from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Fee, Side
from app.trading.domain.models import Position, QuoteView, Trade
from app.trading.domain.position_metrics import position_metrics

ACCOUNT = uuid4()
TODAY = date(2026, 12, 3)


def trade(day, side, qty, price, fee="0", *, code="600601", account_id=ACCOUNT):
    moment = datetime.fromisoformat(f"{day}T10:00:00+08:00")
    fee_value = Decimal(fee)
    return Trade(
        order_id=1,
        account_id=account_id,
        code=code,
        side=Side(side),
        qty=qty,
        price=Decimal(price),
        amount=Decimal(price) * qty,
        fee=Fee(
            commission=fee_value, stamp_tax=Decimal(0), transfer_fee=Decimal(0), total=fee_value
        ),
        traded_at=moment,
    )


def quote(price="10.35", prev="10", day=TODAY):
    moment = datetime.combine(day, datetime.min.time(), tzinfo=CN_TZ).replace(hour=11)
    return QuoteView(
        code="600601",
        name="方正科技",
        price=Decimal(price),
        prev_close=Decimal(prev),
        limit_up=None,
        limit_down=None,
        as_of=moment,
        ingested_at=moment,
        trade_date=day,
    )


def position(qty=100, cost="10.5001", price="10.35"):
    return Position(
        account_id=ACCOUNT,
        code="600601",
        qty_total=qty,
        cost_price=Decimal(cost),
        last_price=Decimal(price),
    )


def test_first_day_pnl_uses_actual_fill_and_fees_not_stock_change():
    row = position_metrics(
        position(), quote(), [trade("2026-12-03", "buy", 100, "10.45", "5.01")], today=TODAY
    )
    assert row["daily_pnl"] == Decimal("-15.01")
    assert row["daily_pnl_pct"] == Decimal("-15.01") / Decimal("1050.01")
    assert row["holding_days"] == 1 and row["opened_on"] == TODAY
    assert row["opened_at"].isoformat() == "2026-12-03T10:00:00+08:00"
    assert row["break_even_pct"] == Decimal("10.5001") / Decimal("10.35") - 1


def test_overnight_pnl_differs_from_accumulated_pnl():
    row = position_metrics(
        position(cost="10", price="10.9"),
        quote("10.9", "10.8"),
        [trade("2026-11-30", "buy", 100, "10")],
        today=TODAY,
    )
    assert row["daily_pnl"] == Decimal("10.00")
    assert row["pnl_pct"] == Decimal("0.09")
    assert row["holding_days"] == 4
    assert row["break_even_pct"] == 0


def test_partial_sale_and_top_up_include_sell_fees_and_buy_capital():
    history = [
        trade("2026-12-02", "buy", 100, "10"),
        trade("2026-12-03", "buy", 100, "11", "5"),
        trade("2026-12-03", "sell", 50, "12", "5"),
    ]
    row = position_metrics(position(150, "10.525", "12"), quote("12", "10"), history, today=TODAY)
    assert row["daily_pnl"] == Decimal("290.00")
    assert row["daily_pnl_pct"] == Decimal(290) / Decimal(2105)
    assert row["holding_days"] == 2


def test_partial_sale_moves_cost_into_diluted_and_counts_realized():
    """卖出一半：摊薄成本下移，累计盈亏 = 浮动 + 已实现。"""
    history = [
        trade("2026-12-02", "buy", 700, "7.30", "5.11"),
        trade("2026-12-03", "sell", 400, "7.69", "6.57"),
    ]
    row = position_metrics(
        position(qty=300, cost="7.3073", price="7.34"),
        quote("7.34", "7.47"),
        history,
        today=TODAY,
    )
    # 含费买入 5115.11 − 卖出净额 3069.43 = 2045.68 → /300 = 6.8189
    assert row["diluted_cost"] == Decimal("6.8189")
    # 累计 = 7.34 × 300 − 2045.68 = 156.32；浮动 = (7.34 − 7.3073) × 300 = 9.81
    assert row["total_pnl"] == Decimal("156.32")
    assert row["realized_pnl"] == Decimal("146.51")
    assert row["total_pnl_pct"] == Decimal("156.32") / (Decimal("7.3073") * 300)
    assert row["break_even_pct"] == Decimal(0)


def test_exit_then_reopen_does_not_carry_previous_realized():
    """上一轮清仓的已实现不串到新一轮。"""
    history = [
        trade("2026-11-01", "buy", 100, "10"),
        trade("2026-11-02", "sell", 100, "11"),
        trade("2026-12-03", "buy", 100, "10.45", "5.01"),
    ]
    row = position_metrics(position(), quote(), history, today=TODAY)
    assert row["diluted_cost"] == Decimal("10.5001")
    assert row["realized_pnl"] == Decimal("0.00")


def test_fully_exited_previous_cycle_does_not_inflate_holding_days():
    history = [
        trade("2026-11-01", "buy", 100, "10"),
        trade("2026-11-02", "sell", 100, "11"),
        trade("2026-12-03", "buy", 100, "10.45", "5.01"),
    ]
    row = position_metrics(position(), quote(), history, today=TODAY)
    assert row["holding_days"] == 1
    assert row["opened_at"].isoformat() == "2026-12-03T10:00:00+08:00"


def test_incomplete_trade_history_leaves_history_metrics_blank():
    row = position_metrics(position(), quote(), [], today=TODAY)
    assert row["daily_pnl"] is None and row["holding_days"] is None
    assert row["daily_pnl_gap"]


def test_missing_quote_and_prev_close_do_not_create_fake_profit():
    history = [trade("2026-12-02", "buy", 100, "10")]
    row = position_metrics(position(), None, history, today=TODAY)
    assert row["daily_pnl"] is None and row["break_even_pct"] is None and row["pnl_pct"] is None
    row = position_metrics(position(), quote(prev="0"), history, today=TODAY)
    assert row["daily_pnl"] is None


def test_quote_before_latest_buy_cannot_value_new_position():
    row = position_metrics(
        position(),
        quote(day=date(2026, 12, 2)),
        [trade("2026-12-03", "buy", 100, "10.45", "5.01")],
        today=TODAY,
    )
    assert row["daily_pnl"] is None and "行情早于" in row["daily_pnl_gap"]


def test_closed_position_keeps_realized_pnl_and_daily_pnl():
    # 当日清仓行（qty_total=0）：本轮已实现 = 卖出净额 − 买入含费；
    # 当日盈亏仍按同一公式算（0 市值 − 昨收持仓 + 卖出净额 − 买入含费）。
    history = [
        trade("2026-12-02", "buy", 100, "10", "5"),
        trade("2026-12-03", "sell", 100, "10.5", "5"),
    ]
    row = position_metrics(
        position(qty=0, cost="0"), quote(price="10.5", prev="10"), history, today=TODAY
    )
    assert row["realized_pnl"] == Decimal("40.00")
    assert row["total_pnl"] == Decimal("40.00")
    assert row["daily_pnl"] == Decimal("45.00")
    assert row["diluted_cost"] is None and row["pnl_pct"] is None
    assert row["daily_pnl_gap"] is None


def test_other_accounts_and_stocks_are_not_mixed_into_metrics():
    row = position_metrics(
        position(),
        quote(),
        [
            trade("2026-12-03", "buy", 100, "10.45", "5.01"),
            trade("2026-12-03", "buy", 1000, "20", account_id=uuid4()),
            trade("2026-12-03", "buy", 1000, "20", code="600000"),
        ],
        today=TODAY,
    )
    assert row["daily_pnl"] == Decimal("-15.01")
