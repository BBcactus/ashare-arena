"""最小有界交接卡（#362 D7/D8）：引用不复制、有界、隔离、撤回可见。

交接卡是所有换会话路径共用的同步上下文；它不能等异步摘要，也不能因为“让新会话
接得上”就把私聊、大段历史、过期行情或规则全文复制进去。
"""
from __future__ import annotations

from app.agent.listener.handoff import (
    HANDOFF_TITLE,
    MAX_HANDOFF_CHARS,
    build_handoff_summary,
)


def _record() -> dict[str, object]:
    return {
        "session_id": "sess-old-session-id-very-long",
        "turns": 7,
        "total_tokens": 210_000_000,
        "stop_reason": "end_turn",
        "ended_at": 1_800_000_000.0,
    }


def test_handoff_refs_rules_instead_of_copying_rule_bodies() -> None:
    text = build_handoff_summary(
        _record(),
        [],
        reason="权限配置变化",
        rules=[
            {"id": 3, "rule_type": "max_position", "content": "内部阈值不要复制"},
            {"id": 4, "rule_type": "stop_loss", "content": "也不要复制"},
        ],
        agenda=[{"id": 9, "title": "复盘昨日炸板", "due_at": "2027-01-16"}],
    )

    assert text.startswith(HANDOFF_TITLE)
    assert "`rule #3` max_position" in text
    assert "内部阈值不要复制" not in text
    assert "`agenda #9` 复盘昨日炸板" in text
    assert "rule_list" in text


def test_handoff_is_bounded_even_with_many_long_messages() -> None:
    messages = [
        {"role": "user" if index % 2 else "assistant", "content": f"第{index}条 " + "长" * 900}
        for index in range(80)
    ]

    text = build_handoff_summary(_record(), messages, reason="累计阈值", limit=50)

    assert len(text) <= MAX_HANDOFF_CHARS
    assert "更早/更多对话已省略" in text
    # 只保留最近几条，而不是把 80 条历史整段搬过去
    assert "第79条" in text and "第0条" not in text


def test_handoff_marks_recalled_messages_and_drops_system_rows() -> None:
    text = build_handoff_summary(
        _record(),
        [
            {"role": "system", "content": "system 不该进来"},
            {"role": "user", "content": "这条已经撤回", "recalled_at": "2027-01-15T10:00:00+08:00"},
            {"role": "assistant", "content": "旧结论"},
        ],
        reason="换话题",
    )

    assert "system 不该进来" not in text
    assert "[user] [已撤回]（正文不展示）" in text
    assert "这条已经撤回" not in text
    assert "[agent] 旧结论" in text


def test_handoff_scope_is_explicit_and_empty_history_is_not_faked() -> None:
    text = build_handoff_summary(
        None,
        None,
        reason="换话题",
        scope="agent=7 · owner=3 · line=room:12",
        line="room:12",
    )

    assert "- 隔离：agent=7 · owner=3 · line=room:12" in text
    assert "- 会话线：`room:12`" in text
    assert "没有可用的最近对话" in text
    assert "- 上一会话：0 轮 · 0 tokens" in text


def test_handoff_without_history_still_states_the_next_step_boundary() -> None:
    text = build_handoff_summary(
        _record(),
        [],
        reason="agent 请求",
        next_step="接着核对未完成的挂单",
        boundary="只处理 event 1203 之后的消息",
        limit=0,
    )

    assert "接着核对未完成的挂单" in text
    assert "只处理 event 1203 之后的消息" in text
    assert "按会话策略不附最近对话" in text
