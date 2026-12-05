"""唤醒 prompt 的「现在」行带上市场时段（owner：让 agent 别纯靠猜盘口时段）。

时段由调用方用纯函数 `market_session()` 算好、经 `wake_context(session_label=...)` 注入；
`_now_text` 只负责拼「时间（时段）」。空 = 没算出来，退回只发时间文本。
"""

from __future__ import annotations

from app.agent.listener.prompt import build_resume_sections, wake_context


def _now_line(*, session_label: str) -> str:
    ctx = wake_context(
        {"agent_id": "a"},
        {"name": "测试"},
        {},
        now_text="2026-12-05 10:00:00",
        session_label=session_label,
    )
    text = "\n".join(section.text for section in build_resume_sections(ctx))
    return next(line for line in text.splitlines() if line.startswith("- 现在："))


def test_now_line_includes_session_label() -> None:
    assert _now_line(session_label="早盘") == "- 现在：2026-12-05 10:00:00（早盘）"


def test_now_line_strips_label_whitespace() -> None:
    assert _now_line(session_label="  午休 ") == "- 现在：2026-12-05 10:00:00（午休）"


def test_now_line_without_label_keeps_plain_time() -> None:
    assert _now_line(session_label="") == "- 现在：2026-12-05 10:00:00"
