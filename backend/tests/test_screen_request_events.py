"""选股 S4 事件注册 / 渲染 / prompt 接线（无 DB）。

链路 A 的两个新事件必须同时出现在三张注册表里（severity / label / origin），
`human.screen_request` 是 P0 且自动进默认订阅；listener 的「这一轮怎么打」要明确
只能走 `screen_result_submit`，不能拿聊天正文回复。
"""
from __future__ import annotations

from app.agent.listener.prompt import EVENT_PLAYBOOKS
from app.shared.events.domain.catalog import (
    EVENT_LABELS,
    EVENT_ORIGINS,
    EVENT_SEVERITY,
    origin_of,
    severity_of,
)
from app.shared.events.domain.defaults import DEFAULT_SUBSCRIPTIONS
from app.shared.events.domain.render import render_event


def test_screen_events_registered_and_consistent() -> None:
    types = {"human.screen_request", "agent.screen_result"}
    assert types <= set(EVENT_SEVERITY)
    assert types <= set(EVENT_LABELS)
    assert types <= set(EVENT_ORIGINS)

    assert severity_of("human.screen_request") == 0
    assert severity_of("agent.screen_result") == 2
    assert origin_of("human.screen_request") == "human"
    assert origin_of("agent.screen_result") == "agent"
    assert EVENT_LABELS["human.screen_request"].name == "选股请求"
    assert EVENT_LABELS["agent.screen_result"].name == "选股结果"


def test_human_screen_request_is_in_default_subscriptions() -> None:
    assert "human.screen_request" in DEFAULT_SUBSCRIPTIONS
    # P2 结果事件不唤醒，也不进默认订阅。
    assert "agent.screen_result" not in DEFAULT_SUBSCRIPTIONS


def test_render_screen_request_and_result() -> None:
    title, summary = render_event(
        "human.screen_request",
        {
            "request_id": "r-1",
            "question": "找量比大于 2 的主板非 ST",
            "expires_at": "2026-12-09T15:20:00+08:00",
        },
    )
    assert title.startswith("选股请求")
    assert "量比大于 2" in summary

    title, summary = render_event(
        "agent.screen_result",
        {
            "request_id": "r-1",
            "status": "parsed",
            "conditions": [{"field": "pe_ttm", "op": "<", "value": 20}],
        },
    )
    assert title.startswith("选股结果")
    assert "已解析" in title
    assert "1 条条件" in summary


def test_listener_prompt_points_to_screen_result_submit() -> None:
    playbook = EVENT_PLAYBOOKS["human.screen_request"]
    assert "screen_fields" in playbook
    assert "screen_result_submit" in playbook
    assert "unparsed" in playbook
