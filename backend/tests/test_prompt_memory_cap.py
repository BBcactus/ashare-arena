"""prompt 的收尾增量原则 + 段结构 + 整份 100k 字符预算（item 219 / 243 S4）。

S4（`docs/design/agent-context-management.md` §4 O1）：记忆（desk / 笔记）与最近事件
**不再注入 prompt**，agent 用 `desk_get` / `note_list` / `event_list` 按需拉；prompt 只在
`situation` 里留一行「自上次唤醒新增 N 条事件」的计数与入口。于是超预算时唯一还会被裁的
段是 `tools`，`who` / `situation` / `owner_notes` / `closing` 永不裁。
"""
from __future__ import annotations

import pytest

from app.agent.listener.prompt import (
    CLOSING_RULES,
    DEFAULT_PROMPT_MAX_CHARS,
    EVENT_INCREMENT_WINDOW,
    PROMPT_MAX_CHARS_ENV,
    PromptSection,
    WakeContext,
    build_prompt,
    build_prompt_sections,
    build_resume_sections,
    prompt_max_chars,
    render,
    section_spans,
)


def _ctx(**overrides) -> WakeContext:
    base: dict = {
        "agent_id": 3,
        "agent_name": "grunt",
        "session_id": "s-1",
        "origin": "scheduler",
        "access": "held",
        "event_type": "market.limit_up",
        "event_payload": {"code": "600001"},
        "mandate": {"max_position_pct": 0.2},
        "max_held_orders_per_day": 5,
        "now_text": "2026-11-26 10:30:00",
    }
    base.update(overrides)
    return WakeContext(**base)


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


def test_prompt_has_no_memory_or_recent_sections() -> None:
    """S4：记忆段（desk / 笔记）与最近事件段都不在 prompt 里了。"""
    prompt = build_prompt(_ctx(), owner_notes="不追高，单票不超过 15%。", recent_count=2)
    sections = build_prompt_sections(
        _ctx(), owner_notes="不追高，单票不超过 15%。", recent_count=2
    )

    assert [section.key for section in sections] == [
        "who",
        "situation",
        "tools",
        "owner_notes",
        "closing",
    ]
    assert "## 四、上次你留了什么" not in prompt
    assert "## 最近事件" not in prompt
    assert "desk+note" not in {section.source for section in sections}


def test_situation_only_reports_event_count_and_entry() -> None:
    """只给计数与入口，不贴事件内容；顶到窗口说「至少」，拉不到时说入口不说 0 条。"""
    situation = _by_key(build_prompt_sections(_ctx(), recent_count=2))["situation"].text
    assert "自上次唤醒新增 2 条事件，用 `event_list` 查" in situation

    at_window = _by_key(
        build_prompt_sections(_ctx(), recent_count=EVENT_INCREMENT_WINDOW)
    )["situation"].text
    assert "自上次唤醒新增至少 10 条事件" in at_window

    empty = _by_key(build_prompt_sections(_ctx(), recent_count=0))["situation"].text
    assert "自上次唤醒没有新事件" in empty

    unknown = _by_key(build_prompt_sections(_ctx(), recent_count=None))["situation"].text
    assert "事件增量用 `event_list` 查" in unknown
    assert "自上次唤醒新增 0 条" not in unknown


def test_resume_prompt_also_carries_event_hint() -> None:
    """续用轮同样只看计数：上一轮会话里有旧记忆，但这一轮新增了什么要说。"""
    resume = render(build_resume_sections(_ctx(), recent_count=3))

    assert "自上次唤醒新增 3 条事件" in resume
    assert "## 四、上次你留了什么" not in resume
    assert "## 最近事件" not in resume


def test_under_budget_is_byte_identical_to_untrimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100k 是上限不是目标：正常一轮（约 2k）不裁、不出现预算标记，逐字节等于全量拼装。"""
    monkeypatch.delenv(PROMPT_MAX_CHARS_ENV, raising=False)
    owner_notes = "不追高，单票不超过 15%。"
    prompt = build_prompt(_ctx(), owner_notes=owner_notes, recent_count=2)
    sections = build_prompt_sections(_ctx(), owner_notes=owner_notes, recent_count=2)

    assert prompt_max_chars() == DEFAULT_PROMPT_MAX_CHARS == 100_000
    assert len(prompt) < DEFAULT_PROMPT_MAX_CHARS
    assert all(section.truncated is False for section in sections)
    assert "预算折叠" not in prompt
    assert prompt == render(sections)


def test_tools_is_the_only_trimmed_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """超预算只动 tools 的次要说明：先丢说明段，剩下的话还在。

    预算取 1500：`who` / `situation` / `owner_notes` / `closing` 合计约 1.2k，tools 还剩
    得下一句话——1200 会把它压成空串，测不出「先丢说明段、再截尾部」这条规则。
    """
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "1500")
    sections = build_prompt_sections(_ctx(), owner_notes="不追高，单票不超过 15%。")
    by_key = _by_key(sections)

    assert len(render(sections)) <= 1500
    assert by_key["tools"].truncated is True
    assert by_key["tools"].text.strip()  # 还有内容，不是被压成空串
    for key in ("who", "situation", "owner_notes", "closing"):
        assert by_key[key].truncated is False


def test_protected_sections_never_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    """who / situation / owner_notes / closing 永不裁：身份、授权、契约、收尾是运行必需。"""
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "300")
    sections = build_prompt_sections(_ctx(), owner_notes="不追高，单票不超过 15%。")
    by_key = _by_key(sections)

    for key in ("who", "situation", "owner_notes", "closing"):
        assert by_key[key].truncated is False
    assert by_key["tools"].truncated is True
    # 只标真正被裁的段
    spans = {span["key"]: span for span in section_spans(sections, render(sections))}
    assert spans["situation"]["truncated"] is False
    assert spans["tools"]["truncated"] is True


def test_budget_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ARENA_PROMPT_MAX_CHARS=0` 关闭裁剪（全量，排障用）。"""
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "0")
    sections = build_prompt_sections(_ctx(), owner_notes="不追高，单票不超过 15%。")

    assert prompt_max_chars() == 0
    assert all(section.truncated is False for section in sections)
    assert "预算折叠" not in render(sections)


def test_budget_reads_env_and_falls_back_on_garbage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "300")
    assert prompt_max_chars() == 300

    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "not-a-number")
    assert prompt_max_chars() == DEFAULT_PROMPT_MAX_CHARS
