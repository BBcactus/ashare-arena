"""MCP 策略工具 ↔ REST 路径契约。

agent 通过 MCP 选角色/读打法/生成打法，路径或 method 拼错时它只看到 gap，
所以这里把 8 个工具的调用形态逐个锁死。
"""
from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        box.update(method=method, path=path, **kwargs)
        return {"fact": {"ok": True}, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)
    return box


async def test_role_list_omits_empty_filters(captured: dict[str, Any]) -> None:
    await mcp_server.role_list()
    assert captured == {"method": "GET", "path": "/api/v1/strategy/roles", "params": {}}


async def test_role_list_passes_filters(captured: dict[str, Any]) -> None:
    await mcp_server.role_list(status="active", source="preset")
    assert captured["params"] == {"status": "active", "source": "preset"}


async def test_role_get_path(captured: dict[str, Any]) -> None:
    await mcp_server.role_get("稳健打板手")
    assert captured == {"method": "GET", "path": "/api/v1/strategy/roles/稳健打板手"}


async def test_role_create_posts_mandate(captured: dict[str, Any]) -> None:
    mandate = {
        "max_position_pct": 0.2,
        "max_gross_pct": 0.6,
        "max_daily_loss_pct": 0.03,
        "max_trades_per_day": 8,
    }
    await mcp_server.role_create(
        name="自定义",
        mandate=mandate,
        allowed_playbooks=["daban"],
        style="只打主线",
    )
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/strategy/roles"
    assert captured["json"] == {
        "name": "自定义",
        "mandate": mandate,
        "allowed_playbooks": ["daban"],
        "style": "只打主线",
    }


async def test_playbook_list_passes_filters(captured: dict[str, Any]) -> None:
    await mcp_server.playbook_list(source="preset")
    assert captured["params"] == {"source": "preset"}


async def test_playbook_get_path(captured: dict[str, Any]) -> None:
    await mcp_server.playbook_get("daban")
    assert captured == {"method": "GET", "path": "/api/v1/strategy/playbooks/daban"}


async def test_playbook_create_does_not_claim_source(captured: dict[str, Any]) -> None:
    template = {"mode": "custom_breakout", "sizing_pct": 10, "stop_loss_pct": -4}
    await mcp_server.playbook_create(
        key="custom_breakout", name="突破回踩", template=template, description="回踩均线"
    )
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/strategy/playbooks"
    # source/agent_id 由后端按 apikey 解析，agent 不能自报
    assert captured["json"] == {
        "key": "custom_breakout",
        "name": "突破回踩",
        "template": template,
        "description": "回踩均线",
    }


async def test_role_update_put_path_and_partial_body(captured: dict[str, Any]) -> None:
    await mcp_server.role_update("我的角色", new_name="新名字", style="趋势")
    assert captured == {
        "method": "PUT",
        "path": "/api/v1/strategy/roles/我的角色",
        "json": {"name": "新名字", "style": "趋势"},
    }


async def test_role_update_never_passes_agent_id(captured: dict[str, Any]) -> None:
    await mcp_server.role_update("我的角色", mandate={"max_position_pct": 0.2})
    assert "agent_id" not in captured["json"]


async def test_role_delete_path(captured: dict[str, Any]) -> None:
    await mcp_server.role_delete("我的角色")
    assert captured == {"method": "DELETE", "path": "/api/v1/strategy/roles/我的角色"}


async def test_tool_gap_carries_hint(captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        raise mcp_server.ArenaError("HTTP 409: 已存在", code="strategy.role.name_conflict")

    monkeypatch.setattr(mcp_server, "_request", failing)
    result = await mcp_server.role_create(name="稳健打板手", mandate={})
    assert result["fact"] is None
    assert result["gap"].startswith("[strategy.role.name_conflict]")
    assert "下一步" in result["gap"]


async def test_role_create_passes_brief(captured: dict[str, Any]) -> None:
    """角色长文本档案必须能通过 MCP 直写：agent 侧不能再退回 REST 手搓。"""
    brief = {
        "persona": "前置猎手：等涨停打开后的第一次回封，人狠话不多",
        "buy_logic": "封板量比 >2 且开板幅度 <3% 时接回封",
        "sell_logic": "次日高开 >5% 走一半，跌破前收走完",
        "risk_discipline": "连亏三笔当天停手，不碰 ST",
        "notes": "只做主线题材",
    }
    await mcp_server.role_create(
        name="特朗普前置猎手", mandate={"max_position_pct": 0.3}, brief=brief
    )
    assert captured["json"] == {
        "name": "特朗普前置猎手",
        "mandate": {"max_position_pct": 0.3},
        "brief": brief,
    }


async def test_role_update_passes_brief_and_can_clear(captured: dict[str, Any]) -> None:
    brief = {"persona": "只改人设，其它不动"}
    await mcp_server.role_update("我的角色", brief=brief)
    assert captured["json"] == {"brief": brief}

    await mcp_server.role_update("我的角色", brief={})
    assert captured["json"] == {"brief": {}}


async def test_role_create_omits_brief_when_none(captured: dict[str, Any]) -> None:
    """省略 brief 时不能塞 null：REST 的 create 会把 None 当"不写"，但少传更干净。"""
    await mcp_server.role_create(name="不写档案", mandate={})
    assert "brief" not in captured["json"]
