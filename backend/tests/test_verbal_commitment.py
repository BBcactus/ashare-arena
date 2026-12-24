"""口头承诺未登记的最小可观察信号（item 622 / 审计 P0-3）。

纯函数：只认「回复里承诺未来动作 + 本轮没调登记工具」，只给信号，不拦消息、
不做 LLM 解析、不改任何业务结果。
"""

from __future__ import annotations

from app.agent.domain.models import ConversationEventKind
from app.agent.domain.verbal_commitment import (
    VERBAL_REGISTRATION_TOOLS,
    canonical_tool_name,
    turn_tool_names,
    verbal_commitment_signal,
)


def test_promise_without_registration_tool_returns_signal() -> None:
    signal = verbal_commitment_signal(
        reply_text="收到。明早9:30我帮你查一下大盘情绪，收盘后我再汇总一下。",
        tool_names=["quote_get"],
    )
    assert signal is not None
    assert signal["sentence"].startswith("明早9:30")
    assert "commitment_add" in signal["note"]
    assert "未拦截" in signal["note"]


def test_any_registration_tool_silences_signal_including_prefixed_names() -> None:
    text = "明早 9:30 我帮你查一下大盘情绪。"
    for name in sorted(VERBAL_REGISTRATION_TOOLS):
        assert verbal_commitment_signal(reply_text=text, tool_names=[name]) is None
    for name in (
        "mcp__ashare-arena__commitment_add",
        "mcp__ashare-arena__wake_schedule",
        "mcp__ashare-arena__agenda_add",
        "mcp__ashare-arena__commitment_reply",
    ):
        assert verbal_commitment_signal(reply_text=text, tool_names=[name]) is None


def test_questions_past_tense_negations_and_plain_text_return_none() -> None:
    for text in (
        "明早要不要我帮你查一下？",
        "明早我已经帮你查过了。",
        "明天不用我提醒你。",
        "今天大盘情绪 51.2，量能一般。",
        "",
        "   ",
    ):
        assert verbal_commitment_signal(reply_text=text, tool_names=[]) is None


def test_canonical_tool_name_keeps_plain_names() -> None:
    assert canonical_tool_name("commitment_add") == "commitment_add"
    assert canonical_tool_name("mcp__ashare-arena__wake_schedule") == "wake_schedule"
    assert canonical_tool_name("server.commitment_add") == "commitment_add"
    assert canonical_tool_name("") == ""
    assert canonical_tool_name("   ") == ""


def test_turn_tool_names_reads_only_tool_call_frames() -> None:
    events = [
        (ConversationEventKind.TOOL_CALL, {"name": "mcp__ashare-arena__quote_get"}, "1"),
        (ConversationEventKind.TOOL_CALL, {"name": ""}, "2"),
        (ConversationEventKind.TOOL_RESULT, {"call_id": "c1", "content": "{}"}, "3"),
        (ConversationEventKind.DONE, {"text": "明早我帮你查"}, "4"),
    ]
    assert turn_tool_names(events) == ["mcp__ashare-arena__quote_get"]


def test_batch_tool_names_spans_the_whole_batch_and_honours_reset() -> None:
    """「本轮」工具名按整批已落库事件算，只看最后一次 reset 之后（缺陷 1 回归）。"""
    from types import SimpleNamespace

    from app.agent.application.turns import batch_tool_names

    def ev(seq: int, kind: str, name: str | None = None):
        payload = {"name": name} if name is not None else {}
        return SimpleNamespace(sequence=seq, kind=kind, payload=payload)

    # 先 tool_call、后 done 分两条事件（甚至分两次 POST）：整批仍是同一轮
    assert batch_tool_names(
        [
            ev(1, "tool_call", "mcp__ashare-arena__commitment_add"),
            ev(2, "done"),
        ]
    ) == ["mcp__ashare-arena__commitment_add"]

    # reset 之前的工具不算本轮
    assert batch_tool_names(
        [
            ev(1, "tool_call", "mcp__ashare-arena__commitment_add"),
            ev(2, "reset"),
            ev(3, "done"),
        ]
    ) == []
    assert batch_tool_names(
        [
            ev(1, "reset"),
            ev(2, "tool_call", "mcp__ashare-arena__wake_schedule"),
            ev(3, "done"),
        ]
    ) == ["mcp__ashare-arena__wake_schedule"]
