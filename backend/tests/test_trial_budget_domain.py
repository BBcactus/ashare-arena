"""item 635 / item 636 策略试验预算与打法晋级/退役领域纯函数单测（不连库）。

覆盖：预算字段校验、上限命中与买入边界、成交事实重算（手续费/卖单 realized_pnl）、
评价的最小样本/放大/暂停/退役/回放回退与空仓现金拖累缺口。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.shared.kernel.errors import InvalidArgument
from app.strategy.domain.trial_budget import (
    TrialBudget,
    check_buy_order,
    check_limits,
    compute_budget_metrics,
    validate_budget_fields,
    validate_reason,
    validate_update_fields,
)
from app.strategy.domain.trial_evaluation import (
    EvaluationPolicy,
    build_cash_and_idle_metrics,
    evaluate_trial,
    parse_policy,
)

CN = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)  # 北京 10:00


def _budget(**overrides: Any) -> TrialBudget:
    base: dict[str, Any] = {
        "id": 1,
        "account_id": "00000000-0000-0000-0000-000000000001",
        "agent_id": "00000000-0000-0000-0000-0000000000aa",
        "user_id": "00000000-0000-0000-0000-0000000000a1",
        "playbook_key": "daban",
        "playbook_version": 1,
        "name": "首板小仓试错",
        "status": "active",
        "baseline_equity": Decimal("10000.00"),
        "baseline_as_of": NOW,
        "max_loss_per_trade": Decimal("200.00"),
        "max_daily_loss": Decimal("400.00"),
        "max_cumulative_loss": Decimal("800.00"),
        "max_drawdown_pct": Decimal("0.10"),
        "max_position_pct": Decimal("0.30"),
        "max_trades_total": 10,
        "max_trades_per_day": 2,
        "deadline_at": NOW + timedelta(days=5),
        "status_reason": None,
        "trigger_evidence": {},
        "status_changed_at": NOW,
        "idempotency_key": None,
        "created_by_type": "agent",
        "created_by_id": "agent:aa",
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(overrides)
    return TrialBudget(**base)


def _trade(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 1,
        "order_id": 1,
        "side": "sell",
        "code": "600519",
        "price": Decimal("10.50"),
        "qty": 100,
        "amount": Decimal("1050.00"),
        "fee": Decimal("5.00"),
        "realized_pnl": Decimal("45.00"),
        "traded_at": NOW - timedelta(hours=1),
    }
    base.update(overrides)
    return base


# --- 字段校验 ---


def test_validate_budget_fields_requires_at_least_one_limit() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        validate_budget_fields(
            playbook_key="daban",
            playbook_version=1,
            name="空预算",
            now=NOW,
            max_loss_per_trade=None,
        )
    assert excinfo.value.code == "strategy.trial_budget.no_limits"


def test_validate_budget_fields_rejects_bad_values_and_accepts_valid() -> None:
    with pytest.raises(InvalidArgument):
        validate_budget_fields(
            playbook_key="daban",
            playbook_version=1,
            name="x",
            max_loss_per_trade=0,
            now=NOW,
        )
    with pytest.raises(InvalidArgument):
        validate_budget_fields(
            playbook_key="daban",
            playbook_version=1,
            name="x",
            max_drawdown_pct=Decimal("1.5"),
            now=NOW,
        )
    with pytest.raises(InvalidArgument):
        validate_budget_fields(
            playbook_key="daban",
            playbook_version=1,
            name="x",
            deadline_at=NOW - timedelta(days=1),
            now=NOW,
        )
    with pytest.raises(InvalidArgument):
        validate_budget_fields(playbook_key="", playbook_version=1, name="x", now=NOW)

    ok = validate_budget_fields(
        playbook_key="daban",
        playbook_version=None,
        name=" 首板小仓 ",
        max_loss_per_trade=Decimal(200),
        max_drawdown_pct=Decimal("0.15"),
        max_trades_total=10,
        deadline_at=NOW + timedelta(days=5),
        now=NOW,
    )
    assert ok["name"] == "首板小仓"
    assert ok["max_loss_per_trade"] == Decimal("200.00")
    assert ok["max_drawdown_pct"] == Decimal("0.1500")
    assert ok["max_trades_total"] == 10
    assert ok["deadline_at"] == NOW + timedelta(days=5)


def test_validate_update_fields_only_returns_explicit_fields() -> None:
    with pytest.raises(InvalidArgument):
        validate_update_fields(name=None, now=NOW)
    updates = validate_update_fields(
        name="改名试验",
        max_loss_per_trade=Decimal(150),
        max_daily_loss=None,
        deadline_at=None,
        now=NOW,
    )
    assert updates == {
        "name": "改名试验",
        "max_loss_per_trade": Decimal("150.00"),
        "max_daily_loss": None,
        "deadline_at": None,
    }
    assert validate_update_fields(now=NOW) == {}


def test_validate_reason_required_and_trimmed() -> None:
    assert validate_reason("  小仓验证失败  ") == "小仓验证失败"
    with pytest.raises(InvalidArgument):
        validate_reason("   ", required=True)
    with pytest.raises(InvalidArgument):
        validate_reason("x" * 501)


# --- 指标重算与界限 ---


def test_metrics_recompute_from_trades_without_double_counting() -> None:
    budget = _budget(max_trades_total=10, max_trades_per_day=2)
    trades = [
        _trade(id=1, side="buy", qty=100, amount=Decimal(1000), fee=Decimal(5), realized_pnl=Decimal(0)),
        _trade(id=2, side="sell", qty=100, amount=Decimal(1050), fee=Decimal("5.00"), realized_pnl=Decimal("45.00")),
        # 同一笔成交被重复传入也只按稳定事实重算（真实由 oms_trade 唯一行保证）
        _trade(id=3, side="sell", qty=100, amount=Decimal(950), fee=Decimal("5.00"), realized_pnl=Decimal("-55.00"), traded_at=NOW - timedelta(days=2)),
    ]
    metrics = compute_budget_metrics(trades, budget=budget, today=NOW.astimezone(CN).date(), now=NOW, marks={"600519": Decimal("10.00")})
    assert metrics["trade_count"] == 3
    assert metrics["trades_today"] == 2
    assert metrics["fees_total"] == pytest.approx(15.0)
    assert metrics["realized_pnl"] == pytest.approx(-10.0)
    assert metrics["daily_loss"] == pytest.approx(0.0)
    assert metrics["cumulative_loss"] == pytest.approx(10.0)
    assert metrics["closed_trades"] == 2
    assert metrics["win_rate"] == pytest.approx(0.5)
    assert metrics["realized_return_pct"] == pytest.approx(-0.1, abs=0.001)
    assert metrics["drawdown_pct"] == pytest.approx(0.001, abs=1e-5)
    assert metrics["open_exposure"] == pytest.approx(0.0)  # buy/sell 数量冲平
    assert metrics["open_positions"] == []
    assert metrics["gaps"] == []

    # 重算幂等：同样事实反复算，结果不变（部分成交/重放不会重复扣）
    again = compute_budget_metrics(list(reversed(trades)), budget=budget, today=NOW.astimezone(CN).date(), now=NOW, marks={"600519": Decimal("10.00")})
    assert again == metrics


def test_metrics_daily_loss_and_missing_mark_gap() -> None:
    budget = _budget()
    trades = [
        _trade(id=1, side="buy", qty=200, amount=Decimal(2000), fee=Decimal(5), realized_pnl=Decimal(0)),
        _trade(id=2, side="sell", qty=100, amount=Decimal(1050), fee=Decimal(5), realized_pnl=Decimal(45)),
    ]
    metrics = compute_budget_metrics(trades, budget=budget, today=NOW.astimezone(CN).date(), now=NOW, marks={})
    assert len(metrics["open_positions"]) == 1
    assert metrics["open_positions"][0]["code"] == "600519"
    assert metrics["open_positions"][0]["qty"] == 100
    assert metrics["open_exposure"] is None
    assert "open_position_mark_missing" in metrics["gaps"]


def test_check_limits_reports_first_hit_with_evidence() -> None:
    budget = _budget(max_trades_total=1, max_trades_per_day=5)
    metrics = compute_budget_metrics([_trade()], budget=budget, today=NOW.astimezone(CN).date(), now=NOW)
    hit = check_limits(budget, metrics, now=NOW)
    assert hit["hit"] is True
    assert hit["to_status"] == "exhausted"
    assert hit["reason_code"] == "trades_total_limit"
    assert hit["evidence"]["threshold"] == 1
    assert hit["evidence"]["observed"] == 1
    assert hit["evidence"]["as_of"] == NOW.isoformat()

    expired = _budget(deadline_at=NOW - timedelta(seconds=1))
    hit = check_limits(expired, metrics, now=NOW)
    assert hit["hit"] is True
    assert hit["to_status"] == "expired"
    assert hit["reason_code"] == "deadline_reached"

    ok = _budget(max_trades_total=10, max_trades_per_day=5)
    assert check_limits(ok, metrics, now=NOW)["hit"] is False


def test_check_buy_order_enforces_per_trade_and_position_and_status() -> None:
    budget = _budget()
    metrics = compute_budget_metrics([], budget=budget, today=NOW.astimezone(CN).date(), now=NOW)
    # 最坏亏损 = 买入金额 + 费用：2100+5 > 200
    decision = check_buy_order(budget, metrics, amount=Decimal(2100), est_fee=Decimal(5), now=NOW)
    assert decision["exhaust"] is None
    assert decision["block"]["code"] == "strategy.trial_budget.per_trade_limit"

    # 金额在单次上限内（195+5=200 == 上限，不超过）
    ok = check_buy_order(budget, metrics, amount=Decimal(195), est_fee=Decimal(5), now=NOW)
    assert ok["exhaust"] is None
    assert ok["block"] is None

    # 仓位 30% * 10000 = 3000，买入 195 不会超
    pct = check_buy_order(
        _budget(max_loss_per_trade=Decimal(5000), max_position_pct=Decimal("0.30")),
        metrics,
        amount=Decimal(3001),
        est_fee=Decimal(1),
        now=NOW,
    )
    assert pct["block"]["code"] == "strategy.trial_budget.position_limit"

    # 缺持仓估值 → 显式 metrics_unavailable，不按 0 放行
    gap_metrics = compute_budget_metrics(
        [_trade(side="buy", qty=100, amount=Decimal(1000), fee=Decimal(5), realized_pnl=Decimal(0))],
        budget=budget,
        today=NOW.astimezone(CN).date(),
        now=NOW,
        marks={},
    )
    gap = check_buy_order(
        _budget(max_loss_per_trade=Decimal(5000), max_position_pct=Decimal("0.30")),
        gap_metrics,
        amount=Decimal(100),
        est_fee=Decimal(1),
        now=NOW,
    )
    assert gap["block"]["code"] == "strategy.trial_budget.metrics_unavailable"

    paused = _budget(status="paused")
    blocked = check_buy_order(paused, metrics, amount=Decimal(10), est_fee=Decimal(0), now=NOW)
    assert blocked["exhaust"] is None
    assert blocked["block"]["code"] == "strategy.trial_budget.paused"

    # 买入前累计亏损触限 → 标 exhausted，而不是继续放行
    loss_metrics = {
        **metrics,
        "cumulative_loss": Decimal("900.00"),
    }
    hit = check_buy_order(budget, loss_metrics, amount=Decimal(10), est_fee=Decimal(0), now=NOW)
    assert hit["exhaust"]["hit"] is True
    assert hit["exhaust"]["to_status"] == "exhausted"
    assert hit["block"] is None


# --- 评价 ---


def _evaluation_inputs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "budget": _budget().to_payload(),
        "metrics": {
            "trade_count": 25,
            "closed_trades": 25,
            "win_rate": 0.52,
            "expectancy_pct": 1.2,
            "profit_factor": 1.8,
            "drawdown_pct": 0.08,
            "avg_win": 3.0,
            "avg_loss": 1.5,
            "realized_return_pct": 12.0,
            "winning_trades": 13,
        },
        "journal_group": None,
        "journal_info": {"available": False, "gap": "journal_stats_unavailable"},
        "replay": {"available": False, "gap": "intraday_replay_unavailable"},
        "cash_and_idle": {
            "account_equity": 10000.0,
            "cash_weight": 0.3,
            "idle_now": True,
            "equity_curve_days": 30,
            "idle_days": 10,
            "idle_day_ratio": 0.33,
            "missed_opportunity_count": 3,
            "missed_opportunity_avg_pct": 2.5,
            "gaps": [],
        },
        "policy": EvaluationPolicy(),
        "now": NOW,
    }
    base.update(overrides)
    return base


def test_evaluate_insufficient_sample_does_not_conclude() -> None:
    inputs = _evaluation_inputs()
    inputs["metrics"] = {**inputs["metrics"], "closed_trades": 2, "win_rate": 1.0}
    result = evaluate_trial(**inputs)
    assert result["recommendation"] == "continue"
    assert result["sample_status"] == "insufficient"
    assert result["conclusion_allowed"] is False
    assert result["no_forced_trading"] is True
    assert result["single_trade_conclusion"] is False
    assert any(r["code"] == "sample_insufficient" for r in result["reasons"])
    # 回放不可用显式标注，不造数
    assert result["replay"]["available"] is False
    assert result["replay"]["gap"] == "intraday_replay_unavailable"
    assert "intraday_replay_unavailable" in result["gaps"]


def test_evaluate_scale_up_and_retire_and_data_states() -> None:
    scale = evaluate_trial(**_evaluation_inputs())
    assert scale["recommendation"] == "scale_up"
    assert scale["sample_status"] == "ok"
    assert scale["suggested_adjustment"]["max_position_pct_multiplier"] == 2.0
    assert scale["suggested_adjustment"]["apply"] == "manual"

    bad = _evaluation_inputs()
    bad["metrics"] = {
        **bad["metrics"],
        "win_rate": 0.3,
        "expectancy_pct": -1.0,
        "profit_factor": 0.7,
        "drawdown_pct": 0.30,
    }
    retired = evaluate_trial(**bad)
    assert retired["recommendation"] == "retire"
    codes = {r["code"] for r in retired["reasons"]}
    assert "drawdown_retire_threshold" in codes
    assert "negative_expectancy" in codes

    # 回放结论可用且为负 → 退役理由包含回放
    replay = _evaluation_inputs()
    replay["replay"] = {
        "available": True,
        "summary": {"conclusion_allowed": True, "total_return": -0.05, "expectancy": -0.003},
    }
    replay_res = evaluate_trial(**replay)
    assert replay_res["replay"]["available"] is True
    assert replay_res["replay"]["conclusion_allowed"] is True
    assert "replay_bad" in {r["code"] for r in replay_res["reasons"]}

    # 主动暂停/退役状态映射
    paused = _evaluation_inputs()
    paused["budget"] = _budget(status="paused", status_reason="等回放数据").to_payload()
    paused_res = evaluate_trial(**paused)
    assert paused_res["recommendation"] == "pause"

    retired_budget = _evaluation_inputs()
    retired_budget["budget"] = _budget(status="retired").to_payload()
    assert evaluate_trial(**retired_budget)["recommendation"] == "retire"

    # 预算到期（deadline 已过）overlay 为 expired
    expired = _evaluation_inputs()
    expired["budget"] = _budget(deadline_at=NOW - timedelta(hours=1)).to_payload()
    expired_res = evaluate_trial(**expired)
    assert expired_res["effective_status"] == "expired"
    assert expired_res["recommendation"] == "pause"


def test_parse_policy_bounds_and_cash_idle_gaps() -> None:
    policy = parse_policy({"min_sample": 8, "scale_min_sample": 16})
    assert policy.min_sample == 8 and policy.scale_min_sample == 16
    with pytest.raises(InvalidArgument):
        parse_policy({"min_sample": 20, "scale_min_sample": 10})
    with pytest.raises(InvalidArgument):
        parse_policy({"max_drawdown_pct": 0.01, "retire_max_drawdown_pct": 0.001})
    with pytest.raises(InvalidArgument):
        parse_policy({"unknown_field": 1})

    cash = build_cash_and_idle_metrics(
        account_snapshot={"cash": 8000.0, "available_cash": 7000.0, "equity": 10000.0},
        equity_curve=[{"trade_date": "2026-12-23", "equity_close": 10000.0, "cash_close": 8000.0, "net_flow": 0.0}],
        journal_group=None,
        journal_available=False,
    )
    assert cash["cash_weight"] == pytest.approx(0.8)
    assert cash["idle_day_ratio"] is None
    assert "equity_curve_insufficient" in cash["gaps"]
    assert "journal_samples_unavailable" in cash["gaps"]
