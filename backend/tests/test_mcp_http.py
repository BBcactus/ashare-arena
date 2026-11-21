"""远程 MCP 传输：每请求 Bearer 鉴权 + contextvar 绑定。"""
from __future__ import annotations

import json
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.agent.api import mcp_http, mcp_server


def _echo_app() -> Starlette:
    async def echo(request):
        return JSONResponse(
            {
                "key": mcp_server._CTX_KEY.get(),
                "session": mcp_server._CTX_SESSION.get(),
                "base": mcp_server._CTX_BASE.get(),
            }
        )

    return Starlette(routes=[Route("/", echo)])


def test_http_transport_rejects_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_auth(key: str) -> Any:
        return object() if key == "zt_ok" else None

    monkeypatch.setattr(mcp_http, "authenticate_key", fake_auth)
    client = TestClient(mcp_http.McpAuthMiddleware(_echo_app()))

    assert client.get("/").status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_http_transport_binds_key_and_session(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_auth(key: str) -> Any:
        return object()

    monkeypatch.setattr(mcp_http, "authenticate_key", fake_auth)
    client = TestClient(mcp_http.McpAuthMiddleware(_echo_app()))

    response = client.get(
        "/",
        headers={
            "Authorization": "Bearer zt_ok",
            "X-Arena-Session": "wake:7",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["key"] == "zt_ok"
    assert body["session"] == "wake:7"
    assert body["base"] == mcp_http.INTERNAL_BASE_URL


def test_context_is_reset_after_request(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_auth(key: str) -> Any:
        return object()

    monkeypatch.setattr(mcp_http, "authenticate_key", fake_auth)
    client = TestClient(mcp_http.McpAuthMiddleware(_echo_app()))
    client.get("/", headers={"Authorization": "Bearer zt_ok"})

    assert mcp_server._CTX_KEY.get() is None
    assert mcp_server._CTX_SESSION.get() is None


def test_mcp_mount_serves_json_rpc_without_key_as_401() -> None:
    from app.main import app

    client = TestClient(app)
    response = client.post(
        "/mcp",
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            }
        ),
        headers={"content-type": "application/json", "accept": "application/json"},
    )
    assert response.status_code == 401
