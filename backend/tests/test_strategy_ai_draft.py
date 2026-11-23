"""AI 草稿单测：只校验「模型输出 → 表单字段」这一层，不连库、不连网。

覆盖：正常 JSON、第一次坏 JSON 重试后成功、连续两次坏 JSON 失败、
超时直接失败（不重试）、打法规则字段保留在 template 内。
"""
from __future__ import annotations

from typing import Any

import pytest

from app.shared.kernel.errors import InvalidArgument
from app.shared.llm import LlmTimeout
from app.strategy.application.ai_templates import (
    GeneratePlaybookTemplate,
    GenerateRoleTemplate,
)


class FakeLlm:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, str]] = []

    async def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        self.calls.append({"system": system, "user": user})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


ROLE_JSON = {
    "name": "低吸老手",
    "mandate": {
        "max_position_pct": 0.15,
        "max_gross_pct": 0.5,
        "max_daily_loss_pct": 0.02,
        "max_trades_per_day": 6,
    },
    "allowed_playbooks": ["low_absorb"],
    "forbidden": ["ST"],
    "tags": ["游资", "低吸"],
    "style": "左侧试探",
    "horizon": "3d",
    "brief": {"persona": "老手", "not_a_section": "丢弃"},
    "visibility": "public",
}


async def test_role_draft_maps_and_validates() -> None:
    llm = FakeLlm(ROLE_JSON)
    result = await GenerateRoleTemplate(llm).execute("低吸老手", playbook_keys=["low_absorb"])
    draft = result["draft"]
    assert draft["name"] == "低吸老手"
    assert draft["mandate"]["max_position_pct"] == 0.15
    assert draft["allowed_playbooks"] == ["low_absorb"]
    assert draft["brief"] == {"persona": "老手"}
    assert draft["visibility"] == "public"
    assert draft["source"] == "user"
    assert "low_absorb" in llm.calls[0]["system"]


async def test_role_draft_rejects_playbook_outside_catalog_then_retries() -> None:
    bad = {**ROLE_JSON, "allowed_playbooks": ["daban", "不存在的打法"]}
    llm = FakeLlm(bad, ROLE_JSON)
    result = await GenerateRoleTemplate(llm).execute("低吸", playbook_keys=["low_absorb"])
    assert result["draft"]["allowed_playbooks"] == ["low_absorb"]
    assert len(llm.calls) == 2
    assert "不存在的打法" in llm.calls[1]["user"]


async def test_role_draft_fails_after_two_bad_outputs() -> None:
    bad = {"name": ""}
    llm = FakeLlm(bad, bad)
    with pytest.raises(InvalidArgument) as exc:
        await GenerateRoleTemplate(llm).execute("随便", playbook_keys=["daban"])
    assert exc.value.code == "strategy.ai.invalid_output"
    assert exc.value.detail == {"attempts": 2}


async def test_timeout_is_not_retried() -> None:
    llm = FakeLlm(LlmTimeout("超时"))
    with pytest.raises(LlmTimeout):
        await GenerateRoleTemplate(llm).execute("随便", playbook_keys=["daban"])
    assert len(llm.calls) == 1


PLAYBOOK_JSON = {
    "key": "custom_low",
    "name": "自定义低吸",
    "description": "只做主线回踩",
    "template": {
        "mode": "low_absorb",
        "entry": "主线回踩 5 日线缩量",
        "exit": "跌破 10 日线走",
        "entry_window": "09:35-14:30",
        "sizing_pct": 15,
        "stop_loss_pct": -4,
        "take_profit_pct": 8,
        "scenario": "情绪回暖",
        "risk_controls": ["不碰 ST", "单票不超过 15%"],
        "notes": "agent 自行实现",
    },
    "status": "active",
}


async def test_playbook_draft_keeps_rules_inside_template() -> None:
    llm = FakeLlm(PLAYBOOK_JSON)
    result = await GeneratePlaybookTemplate(llm).execute("自定义低吸")
    draft = result["draft"]
    assert draft["key"] == "custom_low"
    assert draft["template"]["entry"] == "主线回踩 5 日线缩量"
    assert draft["template"]["exit"] == "跌破 10 日线走"
    assert draft["template"]["risk_controls"] == ["不碰 ST", "单票不超过 15%"]
    assert draft["template"]["scenario"] == "情绪回暖"


async def test_playbook_draft_rejects_invalid_key_and_retries() -> None:
    bad = {**PLAYBOOK_JSON, "key": "BAD KEY!"}
    llm = FakeLlm(bad, PLAYBOOK_JSON)
    result = await GeneratePlaybookTemplate(llm).execute("自定义低吸")
    assert result["draft"]["key"] == "custom_low"
    assert len(llm.calls) == 2


async def test_playbook_draft_rejects_missing_template_fields() -> None:
    bad = {**PLAYBOOK_JSON, "template": {"mode": "x", "sizing_pct": 200, "stop_loss_pct": 0}}
    llm = FakeLlm(bad, bad)
    with pytest.raises(InvalidArgument) as exc:
        await GeneratePlaybookTemplate(llm).execute("随便")
    assert exc.value.code == "strategy.ai.invalid_output"
