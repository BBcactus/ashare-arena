"""item 273-S4：行情流可以静默（silent）的文案契约。

`silent` 不是第四种 outcome：复用已有的 `noop`（`docs/design/system-prompt-composition.md`
§6.1）。本片只改 prompt / 工具描述，所以这里钉的是「措辞里说清了静默」与
「枚举没有被顺手扩成 silent」这两件事，不钉逐字文案。
"""
from __future__ import annotations

from app.agent.api import mcp_server
from app.agent.listener.prompt import CLOSING_RULES, EVENT_PLAYBOOKS
from app.shared.events.domain.models import WakeOutcome


def test_closing_rules_says_noop_is_silent_and_normal() -> None:
    assert "`outcome=noop`" in CLOSING_RULES
    assert "静默" in CLOSING_RULES
    # 「是常态，不是异常」——agent 不该把无操作当失败来硬凑动作。
    assert "常态" in CLOSING_RULES


def test_closing_rules_allow_market_stream_silence_but_not_event_wakes() -> None:
    assert "行情流可以静默" in CLOSING_RULES
    assert "market_stream" in CLOSING_RULES
    # 事件类唤醒（human / risk / trading / contest / system）必须给判断，不许静默。
    assert "事件类唤醒" in CLOSING_RULES
    assert "必须给出判断" in CLOSING_RULES


def test_market_playbooks_state_silent_noop_explicitly() -> None:
    for key in ("market.watch_hit", "agent.proactive_glance"):
        text = EVENT_PLAYBOOKS[key]
        assert "静默" in text, key
        assert "`wake_done outcome=noop`" in text, key


def test_wake_done_description_marks_noop_as_silent() -> None:
    tools = {tool.name: tool for tool in mcp_server.server._tool_manager.list_tools()}
    assert "noop 没动（静默）" in (tools["wake_done"].description or "")


def test_wake_outcome_enum_is_not_extended_with_silent() -> None:
    assert {item.value for item in WakeOutcome} == {"acted", "noop", "blocked", "partial"}
