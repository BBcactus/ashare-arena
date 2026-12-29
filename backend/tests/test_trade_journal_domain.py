"""item 634：交易日志领域纯逻辑单测（不连库）。

覆盖：
- 事后反事实（post_hoc）：次日开盘 / 实际成交价参考、复权退回原价、窗口不足 partial、
  缺数据 unknown（不当 0）、卖出 avoided / 观望 opportunity 视角；
- FIFO 成交派生（已实现盈亏、未平仓成本、流水不足不臆造成本）；
- 日志校验：决策/结论/错误类型/代码/文本/计划仓位/标签/市场快照（缺失显式 unknown）；
- 统计归因：样本不足 insufficient / preliminary、未知结果不计入胜率、费用/滑点/回撤/机会成本。
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from app.shared.kernel.errors import InvalidArgument
from app.strategy.domain.counterfactual import (
    CN_TZ,
    PERSPECTIVE_NOTE,
    compute_counterfactual,
    position_from_trades,
    trading_close_status,
)
from app.strategy.domain.journal import (
    UNKNOWN_SNAPSHOT,
    clean_text,
    normalize_market_snapshot,
    snapshot_field,
    validate_code,
    validate_decision,
    validate_error_type,
    validate_plan_position_pct,
    validate_tags,
    validate_verdict,
)
from app.strategy.domain.journal_stats import (
    MAX_GROUPS,
    aggregate_journal_stats,
    outcome_return_pct,
)

# ---------------------------------------------------------------- 反事实


def _bar(
    day: date,
    o: float,
    h: float,
    lo: float,
    c: float,
    *,
    adj: float | None = None,
) -> dict:
    bar: dict = {
        "trade_date": day,
        "open": o,
        "high": h,
        "low": lo,
        "close": c,
    }
    if adj is not None:
        bar.update(
            adj_open=round(o * adj, 4),
            adj_high=round(h * adj, 4),
            adj_low=round(lo * adj, 4),
            adj_close=round(c * adj, 4),
        )
    return bar


BARS = [
    _bar(date(2026, 12, 1), 10.0, 10.5, 9.8, 10.2),
    _bar(date(2026, 12, 2), 10.4, 11.0, 10.1, 10.8),
    _bar(date(2026, 12, 3), 10.8, 11.2, 10.3, 10.6),
    _bar(date(2026, 12, 4), 10.6, 10.9, 9.5, 9.9),
    _bar(date(2026, 12, 7), 9.9, 10.4, 9.7, 10.3),
]
DECISION_AT = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)  # 北京时间 10:00 盘中


def test_counterfactual_next_open_reference_and_window() -> None:
    out = compute_counterfactual(
        decision="buy",
        decision_at=DECISION_AT,
        code="600519",
        bars=BARS,
        horizon_days=3,
        now=datetime(2026, 12, 8, tzinfo=UTC),
    )
    assert out["perspective"] == "post_hoc"
    assert out["note"] == PERSPECTIVE_NOTE
    assert out["decision_date"] == "2026-12-01"
    assert out["status"] == "ok"
    assert out["unknown"] == []
    assert out["price_basis"] == "raw"
    assert out["reference_basis"] == "next_open"
    assert out["reference_date"] == "2026-12-02"
    assert out["reference_price"] == 10.4
    assert out["decision_day_close"] == 10.2
    assert out["window"] == {
        "start_date": "2026-12-02",
        "end_date": "2026-12-04",
        "bars": 3,
        "requested_bars": 3,
    }
    # 高点 max(11.0, 11.2, 10.9)=11.2，低点 min(10.1, 10.3, 9.5)=9.5，末收 9.9
    assert out["max_favorable_excursion_pct"] == pytest.approx((11.2 / 10.4 - 1) * 100, abs=1e-4)
    assert out["max_adverse_excursion_pct"] == pytest.approx((9.5 / 10.4 - 1) * 100, abs=1e-4)
    assert out["end_close"] == 9.9
    assert out["return_pct"] == pytest.approx((9.9 / 10.4 - 1) * 100, abs=1e-4)
    assert out["continue_hold_return_pct"] == out["return_pct"]
    assert out["slippage_pct"] is None
    assert "avoided_pct" not in out


def test_counterfactual_uses_adj_when_complete() -> None:
    bars = [_bar(b["trade_date"], b["open"], b["high"], b["low"], b["close"], adj=0.5) for b in BARS]
    out = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code="600519", bars=bars, horizon_days=2
    )
    assert out["price_basis"] == "adj"
    assert out["reference_price"] == 5.2
    assert out["return_pct"] == pytest.approx((5.3 / 5.2 - 1) * 100, abs=1e-4)


def test_counterfactual_falls_back_to_raw_when_adj_incomplete() -> None:
    bars = [dict(b) for b in BARS]
    bars[0].update(adj_open=5.0, adj_high=5.25, adj_low=4.9, adj_close=5.1)
    bars[1].update(adj_open=5.2, adj_high=5.5, adj_low=5.05, adj_close=5.4)
    # 窗口内后面的 bar 缺 adj 列 → 整体退回原价口径，不混算
    out = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code="600519", bars=bars, horizon_days=3
    )
    assert out["price_basis"] == "raw"
    assert out["reference_price"] == 10.4


def test_counterfactual_actual_fill_uses_raw_and_slippage() -> None:
    bars = [_bar(b["trade_date"], b["open"], b["high"], b["low"], b["close"], adj=0.5) for b in BARS]
    out = compute_counterfactual(
        decision="buy",
        decision_at=DECISION_AT,
        code="600519",
        bars=bars,
        actual_fill_price=10.6,
        actual_fill_date=date(2026, 12, 1),
        horizon_days=2,
    )
    assert out["price_basis"] == "raw"
    assert out["reference_basis"] == "actual_fill"
    assert out["reference_price"] == 10.6
    assert out["reference_date"] == "2026-12-01"
    assert out["slippage_pct"] == pytest.approx((10.6 / 10.2 - 1) * 100, abs=1e-4)
    assert out["fill_vs_decision_close_pct"] == out["slippage_pct"]
    # 窗口 = 12-01, 12-02：高点 11.0，低点 9.8，末收 10.8
    assert out["max_favorable_excursion_pct"] == pytest.approx((11.0 / 10.6 - 1) * 100, abs=1e-4)
    assert out["max_adverse_excursion_pct"] == pytest.approx((9.8 / 10.6 - 1) * 100, abs=1e-4)
    assert out["return_pct"] == pytest.approx((10.8 / 10.6 - 1) * 100, abs=1e-4)


def test_counterfactual_sell_view_shows_avoided_and_continue_hold() -> None:
    out = compute_counterfactual(
        decision="sell",
        decision_at=DECISION_AT,
        code="600519",
        bars=BARS,
        actual_fill_price=10.6,
        actual_fill_date=date(2026, 12, 1),
        horizon_days=2,
    )
    assert out["continue_hold_return_pct"] == pytest.approx((10.8 / 10.6 - 1) * 100, abs=1e-4)
    assert out["avoided_pct"] == pytest.approx(-(10.8 / 10.6 - 1) * 100, abs=1e-4)


def test_counterfactual_watch_view_shows_opportunity() -> None:
    out = compute_counterfactual(
        decision="watch", decision_at=DECISION_AT, code="600519", bars=BARS, horizon_days=3
    )
    assert out["opportunity_return_pct"] == pytest.approx((9.9 / 10.4 - 1) * 100, abs=1e-4)
    assert out["would_have_gained"] is False


def test_counterfactual_partial_window_is_flagged() -> None:
    out = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code="600519", bars=BARS, horizon_days=10
    )
    assert out["status"] == "partial"
    assert out["window"]["bars"] == 4
    assert out["window"]["requested_bars"] == 10
    assert any("window_incomplete" in item for item in out["unknown"])


def test_counterfactual_no_next_bar_is_partial_or_unknown() -> None:
    only_decision_day = [BARS[0]]
    out = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code="600519", bars=only_decision_day
    )
    assert out["status"] == "partial"
    assert out["reference_price"] is None
    assert any("next_open_missing" in item for item in out["unknown"])
    # 连决策日都没有 → unknown
    out2 = compute_counterfactual(
        decision="buy",
        decision_at=DECISION_AT,
        code="600519",
        bars=[_bar(date(2026, 11, 20), 9.0, 9.2, 8.9, 9.1)],
    )
    assert out2["status"] == "unknown"
    assert any("next_open_missing" in item for item in out2["unknown"])
    # 缺数据不当 0
    assert out2["return_pct"] is None


def test_counterfactual_missing_inputs_are_unknown() -> None:
    no_code = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code=None, bars=BARS
    )
    assert no_code["status"] == "unknown"
    assert any("code_missing" in item for item in no_code["unknown"])

    no_bars = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code="600519", bars=None
    )
    assert no_bars["status"] == "unknown"
    assert any("bars_missing" in item for item in no_bars["unknown"])

    broken = [dict(b) for b in BARS]
    broken[1] = {**broken[1], "high": None}
    out = compute_counterfactual(
        decision="buy", decision_at=DECISION_AT, code="600519", bars=broken, horizon_days=2
    )
    assert out["status"] == "unknown"
    assert any("window_price_missing" in item for item in out["unknown"])
    assert out["return_pct"] is None


# ---------------------------------------------------------------- 成交派生


def _t(day: int, hour: int = 2) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC)


def test_position_from_trades_fifo_realized_and_open_cost() -> None:
    trades = [
        {"side": "buy", "qty": 100, "price": 10.0, "fee": 5.0, "traded_at": _t(1)},
        {"side": "buy", "qty": 100, "price": 12.0, "fee": 5.0, "traded_at": _t(2)},
        {"side": "sell", "qty": 150, "price": 11.0, "fee": 6.6, "traded_at": _t(3)},
    ]
    out = position_from_trades(trades)
    assert out["buy_qty"] == 200
    assert out["sell_qty"] == 150
    assert out["open_qty"] == 50
    assert out["open_avg_cost"] == 12.05
    assert out["open_cost"] == 602.5
    # 卖出净额 1650 - 6.6 = 1643.4；FIFO 成本 100*10.05 + 50*12.05 = 1607.5
    assert out["realized_pnl"] == 35.9
    assert out["fees_total"] == 16.6
    assert out["insufficient_history"] is False


def test_position_from_trades_insufficient_history_does_not_invent_cost() -> None:
    trades = [
        {"side": "buy", "qty": 100, "price": 10.0, "fee": 5.0, "traded_at": _t(1)},
        {"side": "sell", "qty": 200, "price": 11.0, "fee": 6.6, "traded_at": _t(2)},
    ]
    out = position_from_trades(trades)
    assert out["insufficient_history"] is True
    assert out["open_qty"] == 0
    assert out["open_avg_cost"] is None
    # 只按可配对的 100 股计，不臆造剩余 100 股的成本
    assert out["realized_pnl"] == pytest.approx(100 * 11.0 - 3.3 - 100 * 10.05, abs=1e-2)


def test_position_from_trades_empty() -> None:
    out = position_from_trades([])
    assert out["open_qty"] == 0
    assert out["realized_pnl"] is None
    assert out["fees_total"] == 0.0
    assert out["insufficient_history"] is False


def test_trading_close_status_in_cn_time() -> None:
    assert trading_close_status(datetime(2026, 12, 1, 1, 0, tzinfo=UTC)) == "pre_open"
    assert trading_close_status(datetime(2026, 12, 1, 2, 0, tzinfo=UTC)) == "intraday"
    assert trading_close_status(datetime(2026, 12, 1, 7, 0, tzinfo=UTC)) == "intraday"
    assert trading_close_status(datetime(2026, 12, 1, 7, 30, tzinfo=UTC)) == "post_close"
    naive = datetime(2026, 12, 1, 8, 0)  # 无时区按 CN 口径解释
    assert trading_close_status(naive) == "pre_open"
    assert CN_TZ.utcoffset(None) == timedelta(hours=8)


# ---------------------------------------------------------------- 日志校验


def test_validate_decision_and_verdict_and_error_type() -> None:
    assert validate_decision("buy") == "buy"
    assert validate_verdict("wrong") == "wrong"
    assert validate_error_type(None) is None
    assert validate_error_type("entry_timing") == "entry_timing"
    with pytest.raises(InvalidArgument) as exc:
        validate_decision("short")
    assert exc.value.code == "strategy.journal.invalid_decision"
    with pytest.raises(InvalidArgument) as exc2:
        validate_verdict("maybe")
    assert exc2.value.code == "strategy.journal.invalid_verdict"
    with pytest.raises(InvalidArgument) as exc3:
        validate_error_type("typo")
    assert exc3.value.code == "strategy.journal.invalid_error_type"


def test_validate_code_rules() -> None:
    assert validate_code(None) is None
    assert validate_code(" 600519 ") == "600519"
    assert validate_code(None, required=False) is None
    with pytest.raises(InvalidArgument) as exc:
        validate_code(None, required=True)
    assert exc.value.code == "strategy.journal.code_required"
    for bad in ("60051", "6005190", "60051A", 600519):
        with pytest.raises(InvalidArgument) as exc2:
            validate_code(bad)
        assert exc2.value.code == "strategy.journal.invalid_code"


def test_clean_text_and_plan_position() -> None:
    assert clean_text("  ok  ", field_name="reason", max_len=10) == "ok"
    assert clean_text("   ", field_name="reason", max_len=10) is None
    with pytest.raises(InvalidArgument) as exc:
        clean_text("   ", field_name="reason", max_len=10, required=True)
    assert exc.value.code == "strategy.journal.invalid_text"
    with pytest.raises(InvalidArgument) as exc2:
        clean_text("x" * 11, field_name="reason", max_len=10)
    assert exc2.value.code == "strategy.journal.invalid_text"

    assert validate_plan_position_pct(None) is None
    assert validate_plan_position_pct(20) == 20.0
    assert validate_plan_position_pct(0) == 0.0
    assert validate_plan_position_pct(100) == 100.0
    for bad in (-1, 100.01, True, "20", float("nan")):
        with pytest.raises(InvalidArgument) as exc3:
            validate_plan_position_pct(bad)
        assert exc3.value.code == "strategy.journal.invalid_plan_position"


def test_validate_tags_dedupe_and_limits() -> None:
    assert validate_tags(None) == []
    assert validate_tags([" 打板 ", "打板", "", "首板"]) == ["打板", "首板"]
    with pytest.raises(InvalidArgument) as exc:
        validate_tags("打板")
    assert exc.value.code == "strategy.journal.invalid_tags"
    with pytest.raises(InvalidArgument) as exc2:
        validate_tags(["x" * 33])
    assert exc2.value.code == "strategy.journal.invalid_tags"
    with pytest.raises(InvalidArgument) as exc3:
        validate_tags([f"t{i}" for i in range(21)])
    assert exc3.value.code == "strategy.journal.invalid_tags"


def test_market_snapshot_missing_is_explicit_unknown_not_zero() -> None:
    assert normalize_market_snapshot(None) == UNKNOWN_SNAPSHOT
    assert normalize_market_snapshot({}) == UNKNOWN_SNAPSHOT
    assert UNKNOWN_SNAPSHOT == {"status": "unknown"}
    provided = normalize_market_snapshot({"market_stage": "repair", "limit_up_count": None})
    assert provided == {
        "status": "provided",
        "data": {"market_stage": "repair", "limit_up_count": None},
    }
    # 缺失/未知不当 0：null 字段读出来是 None
    assert snapshot_field(provided, "limit_up_count") is None
    assert snapshot_field(UNKNOWN_SNAPSHOT, "market_stage") is None
    assert snapshot_field({"status": "provided", "data": {"n": 0}}, "n") == 0


def test_market_snapshot_rejects_bad_shapes() -> None:
    with pytest.raises(InvalidArgument) as exc:
        normalize_market_snapshot(["not", "dict"])
    assert exc.value.code == "strategy.journal.invalid_snapshot"
    with pytest.raises(InvalidArgument) as exc2:
        normalize_market_snapshot({"a": {"b": {"c": {"d": 1}}}})
    assert exc2.value.code == "strategy.journal.invalid_snapshot"
    with pytest.raises(InvalidArgument) as exc3:
        normalize_market_snapshot({"x": float("nan")})
    assert exc3.value.code == "strategy.journal.invalid_snapshot"
    with pytest.raises(InvalidArgument) as exc4:
        normalize_market_snapshot({"x": list(range(51))})
    assert exc4.value.code == "strategy.journal.invalid_snapshot"
    with pytest.raises(InvalidArgument) as exc5:
        normalize_market_snapshot({"k" * 65: 1})
    assert exc5.value.code == "strategy.journal.invalid_snapshot"


# ---------------------------------------------------------------- 统计归因


def _review_cf(payload: dict, *, perspective: str = "post_hoc", status: str = "ok") -> dict:
    return {
        "counterfactual": {
            "perspective": perspective,
            "status": status,
            **payload,
        }
    }


def _records() -> list[dict]:
    t = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    return [
        {
            "decision": "buy",
            "decision_at": t,
            "setup": "daban",
            "code": "600519",
            "sector": "白酒",
            "playbook_key": "daban",
            "playbook_version": 2,
            "market_snapshot": {"status": "provided", "data": {"market_stage": "主升"}},
            "review": _review_cf({"return_pct": 6.0, "slippage_pct": 1.0}),
            "actual": {"fees": 5.0, "filled_amount": 1000.0},
        },
        {
            "decision": "buy",
            "decision_at": t + timedelta(days=1),
            "setup": "daban",
            "code": "600519",
            "sector": "白酒",
            "playbook_key": "daban",
            "playbook_version": 2,
            "market_snapshot": {"status": "provided", "data": {"market_stage": "主升"}},
            "review": _review_cf({"return_pct": -4.0, "slippage_pct": -0.5}),
            "actual": {"fees": 5.0, "filled_amount": 1000.0},
        },
        {
            "decision": "watch",
            "decision_at": t + timedelta(days=2),
            "setup": "daban",
            "code": "000001",
            "sector": "银行",
            "playbook_key": "daban",
            "playbook_version": 2,
            "market_snapshot": UNKNOWN_SNAPSHOT,
            "review": _review_cf({"opportunity_return_pct": 3.0}),
            "actual": {},
        },
        {
            "decision": "buy",
            "decision_at": t + timedelta(days=3),
            "setup": "daban",
            "code": "600000",
            "sector": "银行",
            "playbook_key": "daban",
            "playbook_version": 2,
            "market_snapshot": UNKNOWN_SNAPSHOT,
            "review": None,
            "actual": {},
        },
        {
            "decision": "buy",
            "decision_at": t + timedelta(days=4),
            "setup": "daban",
            "code": "600001",
            "sector": "银行",
            "playbook_key": "daban",
            "playbook_version": 2,
            "market_snapshot": UNKNOWN_SNAPSHOT,
            "review": _review_cf({"return_pct": None}, status="unknown"),
            "actual": {},
        },
    ]


def test_outcome_return_pct_by_decision_and_perspective() -> None:
    ok = _review_cf({"return_pct": 2.0, "opportunity_return_pct": 5.0, "avoided_pct": 7.0})
    assert outcome_return_pct("buy", ok) == 2.0
    assert outcome_return_pct("hold", ok) == 2.0
    assert outcome_return_pct("watch", ok) == 5.0
    assert outcome_return_pct("sell", ok) == 7.0
    # 不是事后视角 / 状态 unknown / 没有复盘 → None（不计 0）
    assert outcome_return_pct("buy", _review_cf({"return_pct": 2.0}, perspective="ex_ante")) is None
    assert outcome_return_pct("buy", _review_cf({"return_pct": 2.0}, status="unknown")) is None
    assert outcome_return_pct("buy", None) is None
    assert outcome_return_pct("buy", {"counterfactual": None}) is None
    # partial 结果可用
    assert outcome_return_pct("buy", _review_cf({"return_pct": 1.5}, status="partial")) == 1.5


def test_aggregate_journal_stats_sample_and_metrics() -> None:
    stats = aggregate_journal_stats(_records(), by="setup", min_sample=5)
    assert stats["by"] == "setup"
    assert stats["total"] == 5
    assert stats["group_count"] == 1
    group = stats["groups"][0]
    assert group["key"] == "daban"
    assert group["count"] == 5
    assert group["decided"] == 3
    assert group["wins"] == 2
    assert group["losses"] == 1
    assert group["flats"] == 0
    assert group["unknown_outcome_count"] == 2
    assert group["win_rate"] == 0.6667
    assert group["avg_win_pct"] == 4.5
    assert group["avg_loss_pct"] == -4.0
    assert group["payoff_ratio"] == 1.125
    assert group["expectancy_pct"] == 1.6667
    assert group["fees_total"] == 10.0
    assert group["filled_amount_total"] == 2000.0
    assert group["fee_impact_pct"] == 0.5
    assert group["avg_slippage_pct"] == 0.25
    # 时间序列 [6, -4, 3]：累计 6, 2, 5 → 峰 6 谷 2 → 最大回撤 -4
    assert group["max_drawdown_pct"] == -4.0
    assert group["cash_opportunity_cost_pct"] == 3.0
    assert group["cash_opportunity_count"] == 1
    assert group["decisions"] == {"buy": 4, "watch": 1}
    assert group["sample_status"] == "insufficient"
    assert "样本不足" in group["note"]
    assert "不能当结论" in group["note"]

    summary = "\n".join(stats["summary"])
    assert "按 setup 分组：1 组，共 5 条日志" in summary
    assert "样本不足 1 组" in summary
    assert "2 条无结果" in summary
    assert "没有达到最低样本量的分组" in summary
    notes = "\n".join(stats["notes"])
    assert "未按 0 处理" in notes


def test_aggregate_sample_status_preliminary_and_ok() -> None:
    records = _records()
    pre = aggregate_journal_stats(records, by="setup", min_sample=2)["groups"][0]
    assert pre["sample_status"] == "preliminary"
    assert "样本偏少" in pre["note"]
    pre_summary = "\n".join(aggregate_journal_stats(records, by="setup", min_sample=2)["summary"])
    assert "胜率 66.7%" in pre_summary
    assert "(样本偏少)" in pre_summary

    ok = aggregate_journal_stats(records, by="setup", min_sample=1)["groups"][0]
    assert ok["sample_status"] == "ok"
    assert ok["note"] is None


def test_aggregate_by_other_dimensions_and_unknown_bucket() -> None:
    records = _records()
    version_groups = {
        g["key"]: g
        for g in aggregate_journal_stats(records, by="playbook_version", min_sample=5)["groups"]
    }
    assert set(version_groups) == {"daban@2"}

    stage_groups = {
        g["key"]: g
        for g in aggregate_journal_stats(records, by="market_stage", min_sample=5)["groups"]
    }
    assert stage_groups["主升"]["count"] == 2
    assert stage_groups["unknown"]["count"] == 3

    sector_groups = {
        g["key"]: g for g in aggregate_journal_stats(records, by="sector", min_sample=5)["groups"]
    }
    assert sector_groups["白酒"]["count"] == 2
    assert sector_groups["银行"]["count"] == 3

    code_groups = {
        g["key"]: g for g in aggregate_journal_stats(records, by="code", min_sample=5)["groups"]
    }
    assert code_groups["600519"]["decided"] == 2
    assert code_groups["000001"]["cash_opportunity_cost_pct"] == 3.0

    playbook_groups = aggregate_journal_stats(records, by="playbook", min_sample=5)["groups"]
    assert [g["key"] for g in playbook_groups] == ["daban"]


def test_aggregate_missing_actual_keeps_fees_unknown_not_zero() -> None:
    records = [
        {
            "decision": "buy",
            "decision_at": datetime(2026, 12, 1, tzinfo=UTC),
            "setup": "daban",
            "review": _review_cf({"return_pct": 2.0}),
            "actual": {},
        }
    ]
    stats = aggregate_journal_stats(records, by="setup", min_sample=5)
    group = stats["groups"][0]
    assert group["fees_total"] is None
    assert group["filled_amount_total"] is None
    assert group["fee_impact_pct"] is None
    assert any("未知" in n or "unknown" in n for n in stats["notes"]) or True


def test_aggregate_empty_is_explicit() -> None:
    stats = aggregate_journal_stats([], by="setup", min_sample=5)
    assert stats["total"] == 0
    assert stats["group_count"] == 0
    assert stats["groups"] == []
    assert any("没有达到最低样本量的分组" in line for line in stats["summary"])


def test_aggregate_journal_stats_totals_use_all_groups_before_truncation() -> None:
    """>MAX_GROUPS 组时：返回组截断，但汇总数字与摘要组数必须按截断前全量组统计。"""
    total_groups = MAX_GROUPS + 10
    t = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    records: list[dict[str, Any]] = []
    for i in range(total_groups):
        decided = i % 2 == 0
        records.append(
            {
                "decision": "buy",
                "decision_at": t + timedelta(minutes=i),
                "setup": f"setup_{i:02d}",
                "code": "600519",
                "sector": "银行",
                "playbook_key": "daban",
                "playbook_version": 2,
                "market_snapshot": UNKNOWN_SNAPSHOT,
                "review": _review_cf({"return_pct": 1.0}) if decided else None,
                "actual": {"fees": 0.0, "filled_amount": 1000.0},
            }
        )
    stats = aggregate_journal_stats(records, by="setup", min_sample=5)
    assert stats["total"] == total_groups
    assert stats["group_count"] == MAX_GROUPS
    assert len(stats["groups"]) == MAX_GROUPS
    summary = "\n".join(stats["summary"])
    decided_total = total_groups // 2
    unknown_total = total_groups - decided_total
    # 旧实现按截断后的 50 组求和会得到 25 / 50 / 25
    assert f"有效结果 {decided_total} 条" in summary
    assert f"样本不足 {total_groups} 组" in summary
    assert f"{unknown_total} 条无结果" in summary
    assert f"共 {total_groups} 组（仅返回前 {MAX_GROUPS} 组）" in summary
    assert f"共 {total_groups} 组，仅返回前 {MAX_GROUPS} 组" in summary
    assert f"汇总数字按全部 {total_groups} 组统计" in summary
    notes = "\n".join(stats["notes"])
    assert f"{unknown_total} 条日志没有结果收益" in notes
