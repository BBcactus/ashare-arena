"""item 273 显示修复：静态段分类只有一个事实源。

管理后台按 `context_audit.STATIC_SECTION_KEYS` 把段标成「静态 / 动态」。item 273 S1
把 system 段从 3 段（who / tools / closing）扩到 12 段后，这里如果还留着旧清单，
扩出来的段会被误标成动态段。`context_audit` 现在直接 import `prompt` 的常量，
下面三条断言钉住两者一致，防再次漂移。
"""
from __future__ import annotations

from types import SimpleNamespace

from app.agent.application import context_audit
from app.agent.listener import prompt


def test_context_audit_static_keys_match_prompt() -> None:
    """管理后台的静态段判据必须与 prompt 拼装侧完全一致。"""
    assert context_audit.STATIC_SECTION_KEYS == prompt.STATIC_SECTION_KEYS


def test_static_keys_are_exactly_the_twelve_system_sections() -> None:
    """显式钉住 12 段：多一段少一段都要在这里有意改，而不是悄悄漂移。"""
    assert prompt.PROMPT_SECTION_KEYS == (
        "platform",
        "who",
        "owner",
        "competition",
        "role",
        "playbook",
        "capabilities",
        "workspace",
        "tools",
        "subscriptions",
        "config",
        "closing",
    )
    # `room` 是条件静态段（群聊轮才有），不进角色档位的 12 段白名单，但确实走 system
    # 通道——所以 STATIC 比 PROMPT_SECTION_KEYS 多且仅多这一个键。
    assert prompt.STATIC_SECTION_KEYS == frozenset(prompt.PROMPT_SECTION_KEYS) | {"room"}


def test_sections_marks_new_system_keys_static() -> None:
    """行为面：新扩的 system 段要真的发 `segment="static"`，动态段仍是 dynamic。"""

    row = SimpleNamespace(
        sections=[
            {"key": "platform", "title": "平台", "start": 0, "end": 4},
            {"key": "subscriptions", "title": "订阅", "start": 4, "end": 6},
            {"key": "situation", "title": "局势", "start": 6, "end": 8},
        ]
    )

    segments = {
        item["key"]: item["segment"]
        for item in context_audit._sections(row, include_content=False)
    }
    assert segments == {
        "platform": "static",
        "subscriptions": "static",
        "situation": "dynamic",
    }
