"""鉴权副作用的响应期 flush（item 161 R2）：真库链路。

FastAPI 0.165 的 `get_request_handler` 在 `solve_dependencies` 里**先求解依赖、后校验
body 字段**，所以「合法 JSON、缺必填字段」的 `{}` 仍会让依赖执行。旧实现把
`last_used_at` / 管理员会话滑动续期放在依赖求解时 flush → 422 也会记一次凭证使用。
现在副作用在响应阶段（2xx/3xx `http.response.start`）才落库：

- 畸形 JSON（解析失败）→ 422，不写；
- `{}`（解析成功、schema 422）→ 422，不写；
- 合法 body → 200，恰好写一次；
- 管理员会话同理（`idle_expires_at` 不变 / 前进）。

用真依赖（`require_agent` / `require_admin`）+ 真中间件 + 真库，不 mock 副作用写入。
"""
from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import text

from app.core.config import settings
from app.core.route_auth_precheck import RouteAuthPrecheckMiddleware
from app.identity.api.admin_deps import require_admin
from app.identity.api.deps import require_agent
from app.identity.application.admin_auth import hash_session_token
from app.identity.application.agents import APIKEY_PREFIX, hash_secret
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

LOOP_SCOPE = "session"


class _Body(BaseModel):
    name: str


def _make_app() -> FastAPI:
    """最小真依赖 app：一条 agent apikey 路由 + 一条管理员 Cookie 路由。"""
    synthetic = FastAPI()
    synthetic.add_middleware(
        RouteAuthPrecheckMiddleware,
        dependency_overrides_provider=synthetic,
    )

    @synthetic.post("/api/v1/test/agent-body", dependencies=[Depends(require_agent)])
    async def agent_body(body: _Body) -> dict[str, str]:
        return {"name": body.name}

    @synthetic.post("/api/v1/test/admin-body", dependencies=[Depends(require_admin())])
    async def admin_body(body: _Body) -> dict[str, str]:
        return {"name": body.name}

    return synthetic


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _db_available() -> bool:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
        return True
    except Exception:  # noqa: BLE001 - 任何连库失败都只表示本机无库
        return False


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agent_key() -> AsyncIterator[tuple[str, int]]:
    """principal(agent) + agent + apikey（明文只在测试里），用完删干净。"""
    if not await _db_available():
        pytest.skip("真库用例需要 backend/.env 的 DATABASE_URL")
    tag = f"item161-{uuid4().hex[:10]}"
    plain = APIKEY_PREFIX + secrets.token_urlsafe(32)
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "status) VALUES (:pid, :name, '稳健打板手', :ns, 'active') "
                    "RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        key_id = (
            await session.execute(
                text(
                    "INSERT INTO apikey (principal_id, key_hash, name, expires_at) "
                    "VALUES (:pid, :hash, 'item161', :exp) RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "hash": hash_secret(plain),
                    "exp": now_utc() + timedelta(days=1),
                },
            )
        ).scalar_one()
    try:
        yield plain, int(key_id)
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM apikey WHERE id = :kid"), {"kid": key_id}
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
            )


def _count_touch_api_key(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, datetime]]:
    """在 repo 层记账 `touch_api_key` 调用次数（`last_used_at is not None` 无法区分 1 次/2 次）。"""
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    calls: list[tuple[int, datetime]] = []
    original = SqlIdentityRepository.touch_api_key

    async def spy(self: Any, key_id: int, at: datetime) -> None:
        calls.append((key_id, at))
        await original(self, key_id, at)

    monkeypatch.setattr(SqlIdentityRepository, "touch_api_key", spy)
    return calls


def _count_touch_session(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, datetime]]:
    """在 repo 层记账 `touch_session` 调用次数（滑动续期恰好一次）。"""
    from app.identity.infrastructure.admin_repository import SqlAdminRepository

    calls: list[tuple[str, datetime]] = []
    original = SqlAdminRepository.touch_session

    async def spy(self: Any, session_id: str, idle_expires_at: datetime) -> None:
        calls.append((session_id, idle_expires_at))
        await original(self, session_id, idle_expires_at)

    monkeypatch.setattr(SqlAdminRepository, "touch_session", spy)
    return calls


async def _last_used_at(key_id: int) -> datetime | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT last_used_at FROM apikey WHERE id = :kid"),
                {"kid": key_id},
            )
        ).scalar_one()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        pytest.param(b"{bad json", 422, id="malformed-json"),
        pytest.param(b"{}", 422, id="schema-invalid"),
    ],
)
async def test_rejected_body_does_not_touch_apikey(
    agent_key: tuple[str, int],
    payload: bytes,
    expected_status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """畸形 JSON 与「合法 JSON 但缺必填字段」都不写 `last_used_at`（R2 核心）。"""
    plain, key_id = agent_key
    calls = _count_touch_api_key(monkeypatch)
    app = _make_app()
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/test/agent-body",
            content=payload,
            headers={"authorization": f"Bearer {plain}", "content-type": "application/json"},
        )
    assert response.status_code == expected_status, response.text
    assert calls == []
    assert await _last_used_at(key_id) is None


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_accepted_body_touches_apikey_exactly_once(
    agent_key: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """合法 body → 200，`touch_api_key` 恰好写一次（repo 层计数，不只看非 None）。"""
    plain, key_id = agent_key
    calls = _count_touch_api_key(monkeypatch)
    app = _make_app()
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/test/agent-body",
            content=json.dumps({"name": "ok"}),
            headers={"authorization": f"Bearer {plain}", "content-type": "application/json"},
        )
    assert response.status_code == 200, response.text
    assert [call[0] for call in calls] == [key_id]
    touched = await _last_used_at(key_id)
    assert touched is not None
    assert touched.tzinfo is not None


# ---------------------------------------------------------------- 管理员会话


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def admin_session_cookie() -> AsyncIterator[tuple[str, str]]:
    """admin_role + admin_user + admin_session；返回 (cookie 值, session id)。"""
    if not await _db_available():
        pytest.skip("真库用例需要 backend/.env 的 DATABASE_URL")
    tag = f"item161-{uuid4().hex[:10]}"
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO admin_role (name, permissions) "
                "VALUES ('super_admin', '[\"*\"]'::jsonb) ON CONFLICT (name) DO NOTHING"
            )
        )
        user_id = (
            await session.execute(
                text(
                    "INSERT INTO admin_user (username, password_hash, role, status) "
                    "VALUES (:username, 'x', 'super_admin', 'active') RETURNING id"
                ),
                {"username": tag},
            )
        ).scalar_one()
        session_id = (
            await session.execute(
                text(
                    "INSERT INTO admin_session "
                    "(admin_user_id, token_hash, expires_at, idle_expires_at) "
                    "VALUES (:uid, :hash, :exp, :idle) RETURNING id"
                ),
                {
                    "uid": user_id,
                    "hash": hash_session_token(token),
                    "exp": now + timedelta(hours=8),
                    "idle": now + timedelta(minutes=10),
                },
            )
        ).scalar_one()
    try:
        yield token, str(session_id)
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM admin_session WHERE id = :sid"), {"sid": session_id}
            )
            await session.execute(
                text("DELETE FROM admin_user WHERE id = :uid"), {"uid": user_id}
            )


async def _idle_expires_at(session_id: str) -> datetime:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT idle_expires_at FROM admin_session WHERE id = :sid"),
                {"sid": session_id},
            )
        ).scalar_one()


def _admin_headers(token: str) -> dict[str, str]:
    return {
        "cookie": f"{settings.admin_cookie_name}={token}",
        "x-admin-request": "1",
        "content-type": "application/json",
    }


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        pytest.param(b"{bad json", 422, id="malformed-json"),
        pytest.param(b"{}", 422, id="schema-invalid"),
    ],
)
async def test_rejected_body_does_not_slide_admin_session(
    admin_session_cookie: tuple[str, str],
    payload: bytes,
    expected_status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理员会话：422（解析失败 / 字段非法）都不延长 `idle_expires_at`。"""
    token, session_id = admin_session_cookie
    calls = _count_touch_session(monkeypatch)
    before = await _idle_expires_at(session_id)
    app = _make_app()
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/test/admin-body", content=payload, headers=_admin_headers(token)
        )
    assert response.status_code == expected_status, response.text
    assert calls == []
    assert await _idle_expires_at(session_id) == before


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_accepted_body_slides_admin_session(
    admin_session_cookie: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理员会话：合法 body → 200，`touch_session` 恰好一次（idle_expires_at 前进）。"""
    token, session_id = admin_session_cookie
    calls = _count_touch_session(monkeypatch)
    before = await _idle_expires_at(session_id)
    app = _make_app()
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/test/admin-body",
            content=json.dumps({"name": "ok"}),
            headers=_admin_headers(token),
        )
    assert response.status_code == 200, response.text
    assert [call[0] for call in calls] == [session_id]
    after = await _idle_expires_at(session_id)
    assert after > before