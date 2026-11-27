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
    EventDelta,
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


def _delta(new: int, *, window: int | None = None, since_last_wake: bool = True) -> EventDelta:
    """窗口条数默认为 `new`（窗口里全是新的）；测「窗口里有旧事件」时显式传 window。"""
    return EventDelta(
        window=new if window is None else window,
        new=new,
        since_last_wake=since_last_wake,
    )


def _by_key(sections: list[PromptSection]) -> dict[str, PromptSection]:
    return {section.key: section for section in sections}


def test_closing_rules_require_increment_only_messages() -> None:
    """收尾段必须写清增量原则：没新东西不发消息、要发只写增量、memory 已有的不要重抄。"""
    assert "新东西" in CLOSING_RULES
    assert "没有新东西就不发消息" in CLOSING_RULES
    assert "只写增量" in CLOSING_RULES
    assert "不要重抄" in CLOSING_RULES
    # item 273 S1：closing 也是 system 段（11 段之一）——全量里有，续用轮不再重发
    assert CLOSING_RULES in [section.text for section in build_prompt_sections(_ctx())]
    assert CLOSING_RULES not in [section.text for section in build_resume_sections(_ctx())]


def test_prompt_has_no_memory_or_recent_sections() -> None:
    """S4：记忆段（desk / 笔记）与最近事件段都不在 prompt 里了。"""
    prompt = build_prompt(_ctx(), owner_notes="不追高，单票不超过 15%。", event_delta=_delta(2))
    sections = build_prompt_sections(
        _ctx(), owner_notes="不追高，单票不超过 15%。", event_delta=_delta(2)
    )

    # item 273 S1：system 11 段（platform → … → closing）在前，动态段 situation →
    # owner_notes 在后（owner / competition 是条件段，这个 ctx 没有环境快照）。
    assert [section.key for section in sections] == [
        "platform",
        "who",
        "role",
        "playbook",
        "capabilities",
        "tools",
        "subscriptions",
        "config",
        "closing",
        "situation",
        "owner_notes",
    ]
    assert "## 四、上次你留了什么" not in prompt
    assert "## 最近事件" not in prompt
    assert "desk+note" not in {section.source for section in sections}


def test_situation_only_reports_event_count_and_entry() -> None:
    """只给计数与入口，不贴事件内容；顶到窗口说「至少」，拉不到时说入口不说 0 条。"""
    situation = _by_key(build_prompt_sections(_ctx(), event_delta=_delta(2)))[
        "situation"
    ].text
    assert "自上次唤醒新增 2 条事件，用 `event_list` 查" in situation

    at_window = _by_key(
        build_prompt_sections(
            _ctx(), event_delta=_delta(EVENT_INCREMENT_WINDOW)
        )
    )["situation"].text
    assert "自上次唤醒新增至少 10 条事件" in at_window

    # 窗口顶到 10 条、但只有 2 条是上次唤醒后新增：只说「至少 2 条」，不说 10 条。
    partly_old = _by_key(
        build_prompt_sections(_ctx(), event_delta=_delta(2, window=10))
    )["situation"].text
    assert "自上次唤醒新增至少 2 条事件" in partly_old
    assert "新增 10 条" not in partly_old

    # 窗口里全是旧事件：没有新增就是没有，别拿历史冒充。
    stale = _by_key(
        build_prompt_sections(_ctx(), event_delta=_delta(0, window=10))
    )["situation"].text
    assert "自上次唤醒没有新事件" in stale

    empty = _by_key(build_prompt_sections(_ctx(), event_delta=_delta(0)))["situation"].text
    assert "自上次唤醒没有新事件" in empty

    # listener 刚起、没有游标：只说入口，不把窗口条数说成新增。
    cold = _by_key(
        build_prompt_sections(
            _ctx(), event_delta=_delta(0, window=6, since_last_wake=False)
        )
    )["situation"].text
    assert "事件增量用 `event_list` 查" in cold
    assert "重启后第一轮" in cold
    assert "新增" not in cold

    unknown = _by_key(build_prompt_sections(_ctx(), event_delta=None))["situation"].text
    assert "事件增量用 `event_list` 查" in unknown
    assert "自上次唤醒新增 0 条" not in unknown


def test_resume_prompt_also_carries_event_hint() -> None:
    """续用轮同样只看计数：上一轮会话里有旧记忆，但这一轮新增了什么要说。"""
    resume = render(build_resume_sections(_ctx(), event_delta=_delta(3)))

    assert "自上次唤醒新增 3 条事件" in resume
    assert "## 四、上次你留了什么" not in resume
    assert "## 最近事件" not in resume


def test_under_budget_is_byte_identical_to_untrimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100k 是上限不是目标：正常一轮（约 2k）不裁、不出现预算标记，逐字节等于全量拼装。"""
    monkeypatch.delenv(PROMPT_MAX_CHARS_ENV, raising=False)
    owner_notes = "不追高，单票不超过 15%。"
    prompt = build_prompt(_ctx(), owner_notes=owner_notes, event_delta=_delta(2))
    sections = build_prompt_sections(_ctx(), owner_notes=owner_notes, event_delta=_delta(2))

    assert prompt_max_chars() == DEFAULT_PROMPT_MAX_CHARS == 100_000
    assert len(prompt) < DEFAULT_PROMPT_MAX_CHARS
    assert all(section.truncated is False for section in sections)
    assert "预算折叠" not in prompt
    assert prompt == render(sections)


def test_tools_is_the_only_trimmed_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """超预算只动 tools 的次要说明：先丢说明段，剩下的话还在。

    预算取 2700：item 273 S1 的 11 段 system 骨架 + situation 合计约 2.3k，item 278 给
    closing 加了 agenda_done / output_write 两条闭环（约 +210 字），item 273 S4 又给 closing
    加了「行情流可以静默」（约 +200 字），tools 还剩得下一句话——取 2500 会先撞上骨架本身、
    把 tools 压成空串，测不出「先丢说明段、再截尾部」这条规则。
    """
    monkeypatch.setenv(PROMPT_MAX_CHARS_ENV, "2700")
    sections = build_prompt_sections(_ctx(), owner_notes="不追高，单票不超过 15%。")
    by_key = _by_key(sections)

    assert len(render(sections)) <= 2700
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
