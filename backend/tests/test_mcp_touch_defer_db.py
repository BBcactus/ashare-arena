"""远程 `/mcp` 的 apikey touch 延后到「请求被受理」之后（B 路线 BF1，真库）。

REST 面在 #359/#360（item 158 P2-B / item 161 R2）立下不变量：鉴权副作用
（apikey `last_used_at`）只在响应 2xx/3xx 时落库，「凭证有效 + 畸形 body」的
4xx 不留使用痕迹。`/mcp` 走的是 ASGI 层 `McpAuthMiddleware`，不在预检中间件的
APIRoute 索引里，曾经漏装这道闸：有效 apikey 只要把 key 递到认证层，畸形请求
也会先写 `last_used_at` 并 commit。

这里用真 app + 真库 + 真 MCP 传输验证修复后的三条：

- 有效 key + 畸形 JSON-RPC（解析失败）→ 4xx，`touch_api_key` 一次都不调；
- 有效 key + 正常请求（`initialize`，响应 200）→ `touch_api_key` 恰好调一次、
  `last_used_at` 前进；
- 无效 key → 401，不 touch（保持原行为）。

红点注入：把 `McpAuthMiddleware` 的延后拆掉（不在 `auth_result_cache()` 内调用
`authenticate_key`，恢复「认证即 touch」）→ 第一条用例必须变红。

DB 不可用时整个文件 skip（与 `tests/test_agent_disabled_auth_db.py` 同口径）。
"""
from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.api import mcp_http, mcp_server
from app.identity.application.agents import APIKEY_PREFIX, hash_secret
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

LOOP_SCOPE = "session"
MCP_HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}


async def _db_available() -> bool:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
        return True
    except Exception:  # noqa: BLE001 - 任何连库失败都只表示本机无库
        return False


@asynccontextmanager
async def _mcp_client() -> AsyncIterator[AsyncClient]:
    """按用例现建一条 `/mcp` 链路（同 `main.py` 的装配：McpPathMiddleware +
    McpAuthMiddleware + 真 streamable app）。

    不复用 `mcp_http.mcp_asgi` 模块级单例：它的 session manager 一次性 run()，
    且 anyio 任务组不能跨 pytest 的任务边界进出。lifespan 在**本测试任务内**
    进/出，ASGITransport 不发 lifespan 也不影响。
    """
    if not await _db_available():
        pytest.skip("MCP touch 延后用例需要 backend/.env 的 DATABASE_URL")
    asgi = mcp_http.build_streamable_app(mcp_server.server)
    chain = mcp_http.McpAuthMiddleware(mcp_http._NormalizePath(asgi))
    app = FastAPI()
    app.add_middleware(mcp_http.McpPathMiddleware)
    app.mount("/mcp", chain)
    async with asgi.router.lifespan_context(asgi), AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://127.0.0.1:8700",
        follow_redirects=False,
    ) as client:
        yield client


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def live_key() -> AsyncIterator[tuple[str, int]]:
    """principal(agent) + active agent + 未过期 apikey；用例后按依赖顺序清理。"""
    tag = f"bf1-{uuid.uuid4().hex[:12]}"
    plain = APIKEY_PREFIX + secrets.token_urlsafe(32)
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, 'trader', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        key_id = (
            await session.execute(
                text(
                    "INSERT INTO apikey (principal_id, key_hash, name, expires_at) "
                    "VALUES (:pid, :hash, 'bf1-probe', :exp) RETURNING id"
                ),
                {"pid": principal_id, "hash": hash_secret(plain), "exp": now_utc() + timedelta(days=1)},
            )
        ).scalar_one()
    try:
        yield plain, int(key_id)
    finally:
        async with session_scope() as session:
            await session.execute(text("DELETE FROM apikey WHERE id = :kid"), {"kid": key_id})
            await session.execute(text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id})
            await session.execute(text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id})


def _count_touch_api_key(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, datetime]]:
    """repo 层记账 `touch_api_key` 调用（区分 0 次 / 1 次 / 2 次，同 item 161 用例）。"""
    calls: list[tuple[int, datetime]] = []
    original = SqlIdentityRepository.touch_api_key

    async def spy(self: Any, key_id: int, at: datetime) -> None:
        calls.append((key_id, at))
        await original(self, key_id, at)

    monkeypatch.setattr(SqlIdentityRepository, "touch_api_key", spy)
    return calls


async def _last_used_at(key_id: int) -> datetime | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT last_used_at FROM apikey WHERE id = :kid"), {"kid": key_id}
            )
        ).scalar_one()


def _initialize_body() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
    }


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_mcp_malformed_request_does_not_touch_apikey(
    live_key: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """有效 key + 畸形 JSON（解析失败）→ 4xx：`last_used_at` 一个字节都不写。"""
    plain, key_id = live_key
    calls = _count_touch_api_key(monkeypatch)
    async with _mcp_client() as client:
        response = await client.post(
            "/mcp",
            content=b"{bad json",
            headers={**MCP_HEADERS, "Authorization": f"Bearer {plain}"},
        )
    assert response.status_code >= 400, (response.status_code, response.text[:200])
    assert calls == []
    assert await _last_used_at(key_id) is None


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_mcp_accepted_request_touches_apikey_exactly_once(
    live_key: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """有效 key + 正常 MCP 请求（响应 200）→ 恰好 touch 一次、`last_used_at` 前进。"""
    plain, key_id = live_key
    calls = _count_touch_api_key(monkeypatch)
    async with _mcp_client() as client:
        response = await client.post(
            "/mcp",
            content=json.dumps(_initialize_body()),
            headers={**MCP_HEADERS, "Authorization": f"Bearer {plain}"},
        )
    assert response.status_code == 200, response.text[:400]
    assert [call[0] for call in calls] == [key_id]
    touched = await _last_used_at(key_id)
    assert touched is not None
    assert touched.tzinfo is not None


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_mcp_invalid_key_never_touches(monkeypatch: pytest.MonkeyPatch) -> None:
    """无效 key：401 且从不 touch（修复没有把副作用挪到别的错误分支上）。"""
    calls = _count_touch_api_key(monkeypatch)
    async with _mcp_client() as client:
        response = await client.post(
            "/mcp",
            content=json.dumps(_initialize_body()),
            headers={**MCP_HEADERS, "Authorization": f"Bearer {APIKEY_PREFIX}nonexistent"},
        )
    assert response.status_code == 401
    assert calls == []
