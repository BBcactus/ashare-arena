"""m02728：比赛落后压力/追赶处方（纯函数单测）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.agent.application.contest_pressure import (
    build_pressure_fields,
    pressure_tier,
    render_pressure,
    strategy_directive,
)
from app.competition.domain.models import CONTEST_AUTONOMY_EVENTS, CONTEST_CATCHUP_EVENT


def _ranked() -> list[dict]:
    return [
        {
            "agent_id": "a",
            "agent_name": "甲",
            "rank": 1,
            "return_pct": Decimal("0.08"),
            "equity": Decimal(10800),
        },
        {
            "agent_id": "b",
            "agent_name": "乙",
            "rank": 2,
            "return_pct": Decimal("0.02"),
            "equity": Decimal(10200),
            "cash": Decimal(5100),
            "positions": 1,
            "trades_today": 0,
        },
        {
            "agent_id": "c",
            "agent_name": "丙",
            "rank": 3,
            "return_pct": Decimal("-0.01"),
            "equity": Decimal(9900),
            "cash": Decimal(9900),
            "positions": 0,
            "trades_today": 0,
        },
    ]


def test_pressure_fields_lagging_agent_has_gap_target_and_directive() -> None:
    f = build_pressure_fields(
        contest_id=1,
        contest_name="月度赛",
        end_date=date(2027, 1, 13),
        today=date(2026, 12, 29),
        now=None,
        ranked=_ranked(),
        own_agent_id="b",
    )
    assert f is not None
    assert f["rank"] == 2 and f["total_entries"] == 3
    assert Decimal(f["gap_to_leader"]) == Decimal("0.06")
    assert f["days_left"] > 0
    # 追赶第1名需 (10800/10200 - 1) ≈ 5.88%
    assert abs(float(f["required_total_return"]) - (10800 / 10200 - 1)) < 1e-4
    assert f["pressure_tier"] in {"大幅落后", "末段追赶", "落后"}
    assert "落后第1名" in f["strategy_directive"]
    assert "不熟不做" in f["strategy_directive"]
    assert f["cash"] == 5100.0 and f["position_ratio"] == 0.5
    text = render_pressure(f)
    assert "追上第1名需要" in text
    assert "策略处方" in text


def test_pressure_fields_leader_shows_defend_and_expand() -> None:
    f = build_pressure_fields(
        contest_id=1,
        contest_name="月度赛",
        end_date=date(2027, 1, 13),
        today=date(2026, 12, 29),
        now=None,
        ranked=_ranked(),
        own_agent_id="a",
    )
    assert f is not None and f["rank"] == 1
    assert f["pressure_tier"] == "领先"
    assert Decimal(f["gap_to_leader"]) == Decimal("0.06")  # 领先第2名的幅度
    text = render_pressure(f)
    assert "领先第2名" in text
    assert "追上第1名需要" not in text


def test_pressure_tier_thresholds_and_catchup_event_registered() -> None:
    assert pressure_tier(1, 8, Decimal(0), 10) == "领先"
    assert pressure_tier(2, 8, Decimal("0.005"), 10) == "落后"
    assert pressure_tier(2, 8, Decimal("0.05"), 10) == "大幅落后"
    assert pressure_tier(2, 8, Decimal("0.005"), 3) == "末段追赶"
    assert CONTEST_CATCHUP_EVENT in CONTEST_AUTONOMY_EVENTS
    # 空仓落后：处方必须点到空仓与试仓/触发器
    d = strategy_directive(
        tier="落后",
        rank=3,
        total=3,
        gap=Decimal("0.05"),
        days_left=8,
        required_total=0.1,
        required_daily=0.012,
        cash=10000.0,
        position_ratio=0.0,
        positions=0,
        trades_today=0,
    )
    assert "空仓" in d and "watch_create" in d


def test_contest_pressure_text_disabled_by_default(monkeypatch) -> None:
    """默认开关关闭：不查库、不产出任何比赛处方段。"""
    import asyncio
    import uuid

    from app.agent.application import contest_pressure as module

    async def boom(*_a, **_k):
        raise AssertionError("flag off must not query pressure")

    monkeypatch.setattr(module, "_load_pressures", boom)
    monkeypatch.setattr(
        module, "settings", type("S", (), {"autonomy_contest_prescriptions_enabled": False})()
    )
    assert asyncio.run(module.contest_pressure_text(None, agent_id=uuid.uuid4())) == ""
