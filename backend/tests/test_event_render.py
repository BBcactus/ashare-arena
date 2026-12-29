"""读侧事件渲染器：标题/摘要的形状、长度上限与纯函数性。

这里钉的是**契约**而不是某天的文案：同一 (type, payload) 必须得到同一结果，
标题 ≤ `TITLE_MAX`、摘要 ≤ `SUMMARY_MAX`，payload 缺字段也不抛异常。
"""
from __future__ import annotations

import pytest

from app.shared.events.domain.render import (
    SUMMARY_MAX,
    TITLE_MAX,
    first_sentence,
    render_event,
    render_wake,
)

LIMIT_UP = {
    "code": "603366",
    "name": "日出东方",
    "price": "10.22",
    "change_pct": "0.10010764122009277",
    "trade_date": "2026-11-23",
    "board_count": 5,
    "first_seal_time": "2026-11-23T09:41:00+08:00",
}


def _assert_shape(title: str, summary: str) -> None:
    assert 0 < len(title) <= TITLE_MAX
    assert len(summary) <= SUMMARY_MAX


def test_limit_up_renders_code_name_board_and_first_seal():
    title, summary = render_event("market.limit_up", LIMIT_UP)
    _assert_shape(title, summary)
    assert title == "603366 日出东方 涨停（5 板，09:41 首封）"
    assert "10.22" in summary
    assert "10.01%" in summary


def test_limit_up_first_board_and_missing_seal_time():
    title, _ = render_event(
        "market.limit_up", {**LIMIT_UP, "board_count": 1, "first_seal_time": None}
    )
    _assert_shape(title, "")
    assert "首板" in title
    assert "首封" not in title  # 缺字段就少写一段，不编时间


def test_break_board_counts_breaks():
    title, summary = render_event(
        "market.break_board",
        {
            "code": "600592",
            "name": "龙溪股份",
            "price": "13.80",
            "change_pct": "0.0858",
            "break_count": 4,
        },
    )
    _assert_shape(title, summary)
    assert title == "600592 龙溪股份 炸板（炸板 4 次）"
    assert "涨停板被打开" in summary


@pytest.mark.parametrize(
    ("event_type", "expected"),
    [
        ("schedule.open", "开盘唤醒"),
        ("schedule.reflect", "复盘唤醒"),
        ("schedule.research", "研究唤醒"),
    ],
)
def test_schedule_titles_are_distinct_from_agenda(event_type: str, expected: str):
    title, summary = render_event(event_type, {"reason": "盘后时点"})
    _assert_shape(title, summary)
    assert title == expected
    assert "盘后时点" in summary


def test_agenda_due_uses_first_sentence_of_question():
    question = (
        "15:05 后取当日涨停池，统计连板高度分布并判断明日主线。"
        "如果高度断裂，则降低仓位。"
    )
    title, summary = render_event(
        "agent.agenda_due", {"kind": "review", "agenda_id": 19, "question": question}
    )
    _assert_shape(title, summary)
    assert title.startswith("复盘议程 · ")
    assert "如果高度断裂" not in title  # 第二句不进标题
    assert len(summary) <= SUMMARY_MAX


def test_unregistered_type_falls_back_without_raising():
    title, summary = render_event(
        "custom.unknown", {"code": "600519", "reason": "上游新增类型尚未登记"}
    )
    _assert_shape(title, summary)
    assert "custom.unknown" in title
    assert "600519" in title


def test_missing_payload_never_raises():
    for event_type in ("market.limit_up", "market.break_board", "schedule.open"):
        title, summary = render_event(event_type, {})
        _assert_shape(title, summary)


def test_render_is_pure_same_input_same_output():
    first = render_event("market.limit_up", LIMIT_UP)
    second = render_event("market.limit_up", dict(LIMIT_UP))
    assert first == second


def test_wake_render_keeps_operational_states():
    assert render_wake(origin="human:7", state="ok", outcome="acted")[0] == "人指令唤醒"
    assert render_wake(origin="event", state="timeout", outcome=None)[0] == "唤醒超时"
    assert render_wake(origin="event", state="ok", outcome="acted")[0] == "唤醒后动手"
    assert render_wake(origin="event", state="ok", outcome=None)[0] == "唤醒"


def test_long_fields_are_clipped_not_overflowed():
    title, summary = render_event(
        "agent.self_trigger", {"reason": "太长了" * 50}
    )
    _assert_shape(title, summary)
    assert title.endswith("…")


def test_first_sentence_stops_at_sentence_separator():
    assert first_sentence("第一句。第二句。") == "第一句"
    assert first_sentence("没有句号但是很长" * 10, limit=10) == "没有句号但是很长没…"


def test_agent_lifecycle_does_not_render_bare_agent_id():
    """`agent.unbound` 的 payload 只有 agent_id：标题不能只剩一个「3」。"""
    title, _ = render_event("agent.unbound", {"agent_id": 3})
    assert title == "解绑引擎"
    title, _ = render_event("agent.status_changed", {"status": "paused"})
    assert title == "Agent 启停 · 已暂停"


def test_order_triggered_renders_condition_and_child_result():
    title, summary = render_event(
        "trading.order_triggered",
        {
            "code": "600000",
            "side": "sell",
            "kind": "oco_stop",
            "qty": 1000,
            "child_order_id": 901,
            "child_status": "submitted",
            "trigger_snapshot": {"price": "9.49", "change_pct": "-5.10"},
        },
    )
    _assert_shape(title, summary)
    assert "600000" in title
    assert "条件触发" in title
    assert "OCO 止损" in title
    assert "9.49" in summary
    assert "-5.10%" in summary
    assert "901" in summary
    assert "已提交" in summary


def test_order_triggered_renders_rejection_reason():
    title, summary = render_event(
        "trading.order_triggered",
        {
            "code": "600000",
            "side": "sell",
            "kind": "stop_loss",
            "qty": 1000,
            "child_status": "rejected",
            "rejection": {"code": "risk.insufficient_position", "message": "可卖数量不足"},
        },
    )
    _assert_shape(title, summary)
    assert "止损" in title
    assert "子单被拒" in summary
    assert "可卖数量不足" in summary
    assert "{" not in summary  # 不能只显示 JSON
