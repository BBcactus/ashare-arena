"""item 219：prompt 收尾的增量原则 + 整份 prompt 的 100k 字符预算。

背景：agent 每轮把「上次你留了什么」里的判断/持仓/标的再抄一遍发出消息（run 1062 的
`noop` 轮仍发 456 字持仓表格）。两条一起压：收尾静态段写清「没新东西就不发、要发只写增量」；
另给整份 prompt 一个 100k 上限（`ARENA_PROMPT_MAX_CHARS`），只在异常膨胀时才裁。
"""
from __future__ import annotations

import pytest

from app.agent.listener.prompt import (
    CLOSING_RULES,
    DEFAULT_PROMPT_MAX_CHARS,
    PROMPT_MAX_CHARS_ENV,
    PromptSection,
    WakeContext,
    _last_time,
    _recent,
    build_prompt,
    build_prompt_sections,
    build_resume_sections,
    prompt_max_chars,
    render,
    section_spans,
)


def _ctx() -> WakeContext:
    return WakeContext(agent_id=3, agent_name="grunt", session_id="s-1", origin="scheduler")


def _desk() -> dict:
    return {
        "thesis": "主线在算力，等二次确认",
        "open_questions": ["成交量能不能续", "海外算力链是否跟涨"],
        "watchlist": ["000001", "600519"],
    }


def _notes(count: int = 3, size: int = 800) -> list[dict]:
    return [
        {"subject": f"标的{i}", "claim": "A" * size, "confidence": 0.6} for i in range(count)
    ]


def _events(count: int = 12, size: int = 300) -> list[dict]:
    return [
        {
            "type": "market.limit_up",
            "subject_id": f"0000{index:02d}",
            "payload": {"name": "B" * size},
            "as_of": "2026-11-25T09:35:00+08:00",
        }
        for index in range(count)
    ]


def _by_key(sections: list[PromptSection]) -> dict[str, PromptSection]:
    return {section.key: section for section in sections}


def test_closing_rules_require_increment_only_messages() -> None:
    """收尾段必须写清增量原则：没新东西不发消息、要发只写增量、memory 已有的不要重抄。"""
    assert "新东西" in CLOSING_RULES
    assert "没有新东西就不发消息" in CLOSING_RULES
    assert "只写增量" in CLOSING_RULES
    assert "不要重抄" in CLOSING_RULES
    # 静态段同时进全量与续用两种 prompt
    assert CLOSING_RULES in [section.text for section in build_resume_sections(_ctx())]


def test_under_budget_is_byte_identical_to_untrimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100k 是上限不是目标：正常一轮（约 5k）不裁、不出现预算标记，逐字节等于全量拼装。"""
    monkeypatch.delenv(PROMPT_MAX_CHARS_ENV, raising=False)
    desk, notes = _desk(), _notes(count=2, size=100)
    prompt = build_prompt(_ctx(), desk=desk, notes=notes)
    sections = build_prompt_sections(_ctx(), desk=desk, notes=notes)

    assert prompt_max_chars() == DEFAULT_PROMPT_MAX_CHARS == 100_000
    assert len(prompt) < DEFAULT_PROMPT_MAX_CHARS
    assert all(section.truncated is False for section in sections)
    assert "预算折叠" not in prompt
    assert _by_key(sections)["memory"].text == _last_time(desk, notes)


def test_default_budget_marker_says_100k(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认 100k 预算触发时，正文标记就是「已按 100k 预算折叠更早的笔记 N 条」。"""
    monkeypatch.delenv(PROMPT_MAX_CHARS_ENV, raising=False)
    notes = _notes(count=3, size=40_000)  # memory 约 120k，必然超默认预算

    sections = build_prompt_sections(_ctx(), desk=_desk(), notes=notes)
    memory = _by_key(sections)["memory"]

    assert len(render(sections)) <= DEFAULT_PROMPT_MAX_CHARS
    assert memory.truncated is True
    assert "……（已按 100k 预算折叠更早的笔记" in memory.text


def test_over_budget_folds_oldest_notes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """超预算先裁 memory：丢最旧的笔记、留疑问与主线判断、正文写清折叠条数。"""
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "2500")
    desk, notes = _desk(), _notes(count=3, size=800)
    sections = build_prompt_sections(_ctx(), desk=desk, notes=notes)
    memory = _by_key(sections)["memory"]

    assert len(render(sections)) <= 2500
    assert memory.truncated is True
    assert "预算折叠更早的笔记 2 条" in memory.text
    assert "还挂着的疑问" in memory.text
    assert "主线判断" in memory.text


def test_over_budget_folds_oldest_events_after_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    """笔记折完还超才动 recent：从最旧的往前丢，正文写清折叠条数。"""
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "2200")
    sections = build_prompt_sections(_ctx(), desk=_desk(), notes=_notes(), recent=_events())
    recent = _by_key(sections)["recent"]

    assert len(render(sections)) <= 2200
    assert recent.truncated is True
    assert "预算折叠更早的事件" in recent.text
    assert "event_list" not in recent.text  # 预算标记取代「还有 N 条去查全量」提示


def test_tools_is_the_last_thing_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    """笔记与事件都折完还超，才动 tools 的次要说明（并只把它自己标成 truncated）。

    预算取 1300：`who` / `situation` / `closing` 三段不可裁（≈1036 字），加上折叠后的
    memory/recent 与分隔符，tools 至少还留得下一句话——1200 会把它压成空串，那样就
    测不出「先丢说明段、再截尾部」这条规则了（item 243 S1a 把 held 授权说明从 tools
    挪进 situation，整体下限抬高了约 90 字）。
    """
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "1300")
    sections = build_prompt_sections(_ctx(), desk=_desk(), notes=_notes(), recent=_events())
    by_key = _by_key(sections)

    assert len(render(sections)) <= 1300
    assert by_key["tools"].truncated is True
    assert by_key["tools"].text.strip()  # 还有内容，不是被压成空串
    assert by_key["who"].truncated is False
    assert by_key["closing"].truncated is False


def test_protected_sections_never_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    """who / situation / closing 永不裁：授权、会话号、收尾契约是运行必需。"""
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "300")
    sections = build_prompt_sections(_ctx(), desk=_desk(), notes=_notes(), recent=_events())
    by_key = _by_key(sections)

    for key in ("who", "situation", "closing"):
        assert by_key[key].truncated is False
    assert by_key["memory"].truncated is True
    # 只标真正被裁的段
    spans = {span["key"]: span for span in section_spans(sections, render(sections))}
    assert spans["situation"]["truncated"] is False
    assert spans["memory"]["truncated"] is True


def test_budget_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ARENA_PROMPT_MAX_CHARS=0` 关闭裁剪（全量，排障用）。"""
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "0")
    sections = build_prompt_sections(_ctx(), desk=_desk(), notes=_notes(), recent=_events())

    assert prompt_max_chars() == 0
    assert all(section.truncated is False for section in sections)
    assert "预算折叠" not in render(sections)
    assert _by_key(sections)["recent"].text == _recent(_events())


def test_budget_reads_env_and_falls_back_on_garbage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "300")
    assert prompt_max_chars() == 300

    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "not-a-number")
    assert prompt_max_chars() == DEFAULT_PROMPT_MAX_CHARS
