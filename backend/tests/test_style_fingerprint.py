"""风格指纹纯领域单测（自主成长 Phase 3，不触碰数据库）。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from app.agent.domain import style_fingerprint as fp


def _ts(day: int, hour: int = 10) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC)


def _round_trips(*, days_held: int = 1, limit_up: bool = True, pnl: float = 100.0):
    """生成 n 组买入+卖出（同一交易日买入，days_held 天后卖出）。"""
    trades = []
    for index in range(3):
        code = f"00000{index}"
        buy_day = 1 + index
        trades.append(
            {
                "code": code,
                "side": "buy",
                "qty": 100,
                "price": 10.0,
                "amount": 1000.0,
                "traded_at": _ts(buy_day),
                "sector": "电子",
                "pct_chg": 0.09 if limit_up else 0.0,
                "is_limit_up": limit_up,
            }
        )
        trades.append(
            {
                "code": code,
                "side": "sell",
                "qty": 100,
                "price": 10.0 + pnl / 100,
                "amount": 1000.0 + pnl,
                "traded_at": _ts(buy_day + days_held),
                "realized_pnl": pnl,
                "sector": "电子",
            }
        )
    return trades


def test_no_trades_is_low_confidence_and_insufficient_sample():
    result = fp.evaluate_style(
        [],
        mode="apprentice",
        declared_style={"declared": True, "labels": ["short_term"], "source": "ROLE.md"},
    )

    assert result["sample_size"] == 0
    assert result["confidence"] == 0.0
    assert result["evaluation_status"] == "insufficient_sample"
    assert result["self_consistency"] is None
    assert result["metrics"]["avg_holding_days"] is None
    assert result["metrics"]["return_pct"] is None


def test_undeclared_or_incubating_does_not_get_template_score():
    undeclared = fp.evaluate_style(
        _round_trips(),
        mode="apprentice",
        declared_style={"declared": False, "labels": [], "source": "none"},
    )
    assert undeclared["evaluation_status"] == "incubating"
    assert undeclared["self_consistency"] is None
    assert undeclared["sample_size"] == 6
    assert undeclared["metrics"]["trade_count"] == 6

    incubating = fp.evaluate_style(
        _round_trips(),
        mode=None,
        declared_style={"declared": True, "labels": ["short_term"], "source": "ROLE.md"},
    )
    assert incubating["mode"] == "incubating"
    assert incubating["evaluation_status"] == "incubating"
    assert incubating["self_consistency"] is None


def test_declared_style_consistent_with_short_term_limit_up_behavior():
    result = fp.evaluate_style(
        _round_trips(days_held=1, limit_up=True),
        mode="apprentice",
        declared_style={
            "declared": True,
            "labels": ["short_term", "limit_up"],
            "source": "ROLE.md",
        },
        min_sample=5,
    )

    assert result["sample_size"] == 6
    assert result["evaluation_status"] == "evaluated"
    assert result["self_consistency"] == 1.0
    assert result["metrics"]["avg_holding_days"] == 1.0
    assert result["metrics"]["limit_up_participation"] == 1.0
    assert result["confidence"] > 0


def test_declared_style_inconsistent_with_behavior():
    result = fp.evaluate_style(
        _round_trips(days_held=1, limit_up=False),
        mode="self_created",
        declared_style={
            "declared": True,
            "labels": ["trend", "limit_up"],
            "source": "role.style",
        },
    )

    assert result["evaluation_status"] == "evaluated"
    assert result["self_consistency"] == 0.0


def test_unobservable_labels_do_not_drag_self_consistency():
    score, notes = fp.self_consistency(
        {"avg_holding_days": 1.0, "trade_count": 6, "buy_count": 3},
        ["short_term", "macro", "theme"],
    )
    assert score == 1.0
    assert any("macro" in note for note in notes)

    missing, missing_notes = fp.self_consistency({"trade_count": 0}, ["macro"])
    assert missing is None
    assert any("暂无可观察" in note for note in missing_notes)


def test_small_sample_lowers_confidence_and_marks_insufficient():
    one_trade = [
        {
            "code": "000001",
            "side": "buy",
            "qty": 100,
            "price": 10.0,
            "traded_at": _ts(1),
            "is_limit_up": True,
            "pct_chg": 0.1,
        }
    ]
    result = fp.evaluate_style(
        one_trade,
        mode="apprentice",
        declared_style={"declared": True, "labels": ["limit_up"], "source": "ROLE.md"},
        min_sample=5,
    )
    assert result["sample_size"] == 1
    assert result["evaluation_status"] == "insufficient_sample"
    assert 0 < result["confidence"] < 0.5


def test_stability_and_differentiation_from_vectors():
    base = {"turnover": 0.4, "short_holding": 0.8, "chasing_score": 0.5}
    same = dict(base)
    far = {"turnover": 1.0, "short_holding": 0.0, "chasing_score": 0.0}

    assert fp.stability_from_vectors(same, base) == 1.0
    expected_distance = (0.36 + 0.64 + 0.25) ** 0.5 / (3 ** 0.5)
    assert fp.stability_from_vectors(far, base) == pytest.approx(1 - expected_distance, abs=1e-4)
    assert fp.stability_from_vectors(None, base) is None

    assert fp.differentiation_from_vectors(base, None) is None
    assert fp.differentiation_from_vectors(base, [same]) == 0.0
    assert fp.differentiation_from_vectors(base, [same, far]) == pytest.approx(
        expected_distance / 2, abs=1e-4
    )
    assert fp.differentiation_from_vectors({}, [same]) is None


def test_benchmark_similarity_requires_common_dimensions():
    vector = {"turnover": 0.5, "position_concentration": 0.8, "win_rate": 0.6}
    assert fp.benchmark_similarity(vector, {"turnover": 0.5, "win_rate": 0.6}) == 1.0
    assert fp.benchmark_similarity(vector, {"turnover": 1.0, "win_rate": 0.2}) == pytest.approx(
        1 - (0.5**2 + 0.4**2) ** 0.5 / (2**0.5), abs=1e-4
    )
    assert fp.benchmark_similarity(vector, {"unknown_dim": 0.5}) is None
    assert fp.benchmark_similarity(vector, {}) is None
    assert fp.benchmark_similarity({}, {"turnover": 0.5}) is None


def test_mode_does_not_hide_facts_but_signature_differs():
    trades = _round_trips(days_held=1, limit_up=True)
    declared = {
        "declared": True,
        "labels": ["short_term", "limit_up"],
        "source": "ROLE.md",
    }
    apprentice = fp.evaluate_style(trades, mode="apprentice", declared_style=declared)
    self_created = fp.evaluate_style(trades, mode="self_created", declared_style=declared)

    assert apprentice["mode"] == "apprentice"
    assert self_created["mode"] == "self_created"
    assert apprentice["metrics"] == self_created["metrics"]
    assert apprentice["self_consistency"] == self_created["self_consistency"]


def test_parse_role_md_and_detect_declared_style_priority():
    role_md = """
## 角色定义
游资，专注首板与二板打板。

## 风格
短线、追涨。
"""
    parsed = fp.parse_role_md(role_md)
    assert parsed["mode"] is None

    parsed_mode = fp.parse_role_md("## 评估\n- 模式：学徒\n")
    assert parsed_mode["mode"] == "apprentice"
    assert fp.parse_role_md("mode: self_created")["mode"] == "self_created"
    assert fp.parse_role_md("模式：火星人")["mode"] is None

    detected = fp.detect_declared_style(
        texts=[("ROLE.md", role_md), ("role.style", "价值投资")],
        labels=["short_term", "未知标签"],
        labels_source="role.tags",
    )
    assert detected["declared"] is True
    assert detected["source"] == "ROLE.md"
    assert {"short_term", "limit_up", "chase"} <= set(detected["labels"])
    assert "value" in detected["labels"]  # 文本关键词汇总，但来源标记仍以 ROLE.md 为先
    assert detected["raw_labels"] == ["short_term", "未知标签"]

    from_labels = fp.detect_declared_style(labels=["低吸"], labels_source="role.tags")
    assert from_labels["labels"] == ["dip_buy"]
    assert from_labels["source"] == "role.tags"
    assert from_labels["raw_labels"] == ["低吸"]

    empty = fp.detect_declared_style()
    assert empty == {
        "declared": False,
        "labels": [],
        "keywords": [],
        "raw_labels": [],
        "source": "none",
    }


def test_entropy_from_counts():
    assert fp.entropy_from_counts({}) == 0.0
    assert fp.entropy_from_counts({"only": 5}) == 0.0
    assert fp.entropy_from_counts({"a": 1, "b": 1}) == 1.0
    assert fp.entropy_from_counts({"a": 0, "b": 3}) == 0.0


def test_metrics_include_equity_drawdown_positions_and_sectors():
    trades = [
        {
            "code": "000001",
            "side": "buy",
            "qty": 100,
            "price": 10.0,
            "amount": 1000.0,
            "traded_at": _ts(1),
            "sector": "电子",
            "pct_chg": 0.06,
        },
        {
            "code": "000001",
            "side": "sell",
            "qty": 100,
            "price": 11.0,
            "amount": 1100.0,
            "traded_at": _ts(3),
            "realized_pnl": 100.0,
        },
    ]
    equity = [
        (date(2026, 12, 1), 10000.0),
        (date(2026, 12, 2), 9500.0),
        (date(2026, 12, 3), 9800.0),
    ]
    positions = [
        {"code": "000001", "market_value": 9000.0, "qty": 100},
        {"code": "600000", "market_value": 1000.0, "qty": 100},
    ]
    metrics = fp.compute_style_metrics(
        trades, equity_series=equity, positions=positions, window_days=20
    )

    assert metrics["trade_count"] == 2
    assert metrics["avg_holding_days"] == 2.0
    assert metrics["return_pct"] == pytest.approx(-0.02)
    assert metrics["max_drawdown"] == pytest.approx(0.05)
    assert metrics["win_rate"] == 1.0
    assert metrics["chasing_score"] == 1.0
    assert metrics["dip_buy_score"] == 0.0
    assert metrics["position_concentration"] == pytest.approx(0.82, abs=1e-4)
    assert metrics["position_ratio"] == pytest.approx(10000.0 / 9800.0, abs=1e-4)
    assert metrics["top_sector"] == "电子"
    assert metrics["top_sector_share"] == 1.0
    assert metrics["turnover"] == pytest.approx(2100.0 / ((10000 + 9500 + 9800) / 3), abs=1e-4)


def test_trade_record_dataclass_supported():
    trades = [
        fp.TradeRecord(
            code="000001",
            side="buy",
            qty=100,
            price=10.0,
            amount=1000.0,
            traded_at=_ts(1) - timedelta(days=0),
            is_limit_up=True,
        )
    ]
    metrics = fp.compute_style_metrics(trades)
    assert metrics["buy_count"] == 1
    assert metrics["limit_up_participation"] == 1.0
