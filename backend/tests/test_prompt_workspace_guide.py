"""item 392：system 引导 agent 主动用工作区、长期记忆与自动化机制。

owner 的观察是「工作区里很多文件根本没用上」：原 prompt 只在动态 `memory` 段里写一句
「阅读 AGENTS.md 和 SOUL.md」，没说其它文件干什么、什么时候读、判断该写到哪里。这里守住
新增的 `workspace` 段与 `capabilities` 的「主动」条，防止后续改文案时又退回只给一句话。
"""
from __future__ import annotations

from app.agent.listener.prompt import build_prompt, split_prompt
from tests.test_listener import _ctx


def test_workspace_section_lists_files_and_read_triggers() -> None:
    """文件用途、必读 / 按需、什么时候读，四件事都要在 system 里说清。"""
    prompt = build_prompt(_ctx())

    assert "## 工作区与长期记忆" in prompt
    for name in (
        "AGENTS.md",
        "SOUL.md",
        "MEMORY.md",
        "memory/<topic>.md",
        "outputs/",
        "runs/",
        ".arena-meta.json",
        ".greeted",
        "outbox.db",
        "api-key",
        "CLAUDE.md",
    ):
        assert name in prompt, name
    assert "（必读）" in prompt
    assert "（按需）" in prompt
    assert "新会话或长期上下文丢失时" in prompt
    assert "`api-key` 绝不写进记忆" in prompt


def test_workspace_section_says_where_memory_goes() -> None:
    """记忆不是只有 MEMORY.md：判断 / 立场 / 计划 / 议程 / 产出各有落点。"""
    prompt = build_prompt(_ctx())

    for tool in (
        "note_add",
        "desk_set",
        "plan_create",
        "agenda_add",
        "wake_schedule",
        "output_write",
    ):
        assert tool in prompt, tool
    assert "笔记只能追加" in prompt
    assert "带 `protect` 绑服务端止损/止盈 OCO" in prompt
    assert "其余止损和失效仍是你写的判断线" in prompt


def test_workspace_section_degrades_when_local_tools_are_off() -> None:
    """本机工具关闭时不引导 Read 工作区文件，只留「文件不可读写」的说明。"""
    prompt = build_prompt(_ctx(local_tools_allowed=False))

    assert "## 工作区与长期记忆" in prompt
    assert "本机工具已关闭：工作区文件不可读写" in prompt
    assert "`AGENTS.md`（必读）" not in prompt
    # 记忆工具仍然可用：写在哪里这一半不受本机闸影响
    assert "`note_add`" in prompt


def test_config_section_uses_real_watchlist_tool_name() -> None:
    """`watch_list` 不是工具名；用错会让 agent 调一个不存在的工具。"""
    prompt = build_prompt(_ctx(watch_count=3))

    assert "`watchlist_get`" in prompt
    assert "`watch_list`" not in prompt


def test_who_section_asks_agent_whoami_before_acting() -> None:
    """身份核对要落在静态段，不依赖某一轮的 situation。"""
    static = split_prompt(_ctx()).static

    assert "`agent_whoami`" in static
    assert "不要用错身份继续" in static
