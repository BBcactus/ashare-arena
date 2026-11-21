"""MCP 比赛工具 ↔ REST 路径契约。

agent 只能通过 MCP 进入比赛，路径或 method 拼错时 agent 只看到 gap，
所以这里逐个锁死 7 个工具的调用形态。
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


async def test_contest_list_passes_status_and_limit(captured: dict[str, Any]) -> None:
    await mcp_server.contest_list(status="running", limit=500)
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/contests"
    assert captured["params"] == {"limit": 200, "status": "running"}


async def test_contest_list_omits_empty_status(captured: dict[str, Any]) -> None:
    await mcp_server.contest_list()
    assert captured["params"] == {"limit": 20}


async def test_contest_get_path(captured: dict[str, Any]) -> None:
    await mcp_server.contest_get(7)
    assert captured == {
        "method": "GET",
        "path": "/api/v1/contests/7",
    }


async def test_contest_me_uses_identity_header_path(captured: dict[str, Any]) -> None:
    await mcp_server.contest_me(7)
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/contests/7/me"


async def test_contest_join_posts(captured: dict[str, Any]) -> None:
    await mcp_server.contest_join(7)
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/contests/7/join"


async def test_contest_cancel_posts(captured: dict[str, Any]) -> None:
    await mcp_server.contest_cancel(7)
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/contests/7/cancel"


async def test_contest_withdraw_sends_reason(captured: dict[str, Any]) -> None:
    await mcp_server.contest_withdraw(7, reason="策略失效")
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/contests/7/withdraw"
    assert captured["json"] == {"reason": "策略失效"}


async def test_contest_leaderboard_clamps_limit(captured: dict[str, Any]) -> None:
    await mcp_server.contest_leaderboard(7, limit=0)
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/contests/7/leaderboard"
    assert captured["params"] == {"limit": 1}


async def test_agent_whoami_hits_identity_endpoint(captured: dict[str, Any]) -> None:
    await mcp_server.agent_whoami()
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/agent/me"
