"""item 618：`admin_session` Cookie Path 放宽到 `/api/v1`，覆盖 `/api/v1/strategy/*`。

管理后台（`/admin` 与 `/admin-v2`）的策略页走 `lib/admin-api.ts` 调
`/api/v1/strategy/roles|playbooks`。旧 `Path=/api/v1/admin` 时浏览器不会把 Cookie
发给这些路径 → `strategy.current_actor` 认不到后台会话 → 401。

无库单测锁 Cookie 属性与 Path 匹配；真库用例锁「带 Cookie 访问 strategy 路由按管理员身份」，
并锁写方法缺 `X-Admin-Request` 时回退到用户/agent 凭证（不再被后台 CSRF 闸 403）。
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text
from starlette.responses import Response

from app.core.config import settings
from app.identity.api.admin_routes import (
    COOKIE_PATH,
    LEGACY_COOKIE_PATHS,
    _clear_session_cookie,
    _set_session_cookie,
)
from app.identity.application.admin_auth import hash_session_token
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"


def _cookie_sent_to(cookie_path: str, request_path: str) -> bool:
    """RFC 6265 §5.1.4 path-match：浏览器是否把 Path=cookie_path 的 Cookie 发给 request_path。"""
    if request_path == cookie_path:
        return True
    if not request_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


def _cookie_attrs(raw: str) -> dict[str, str]:
    """把一条 `Set-Cookie` 原文拆成属性表（键小写、值去引号、布尔属性存空串）。

    G9-1（第 9 轮评审）：浏览器删 Cookie 按「名字 + Domain + Path」**全等**匹配——
    `path=/api/v1/admin` 这类子串断言对 `Path=/api/v1/admin-v2` 也放行，签发/清除
    属性一旦分叉就删不掉废票。属性断言一律解析后比全等（与
    `test_user_session_db._cookie_attrs` 同口径；
    `test_set_session_cookie_path_and_legacy_cleanup` 里按 `max-age=0` 过滤
    `issued`/`cleared` 的两处是「哪条是清除头」的分类谓词，不是属性断言，
    保持不变）。
    """
    attrs: dict[str, str] = {}
    for piece in raw.split(";")[1:]:
        p = piece.strip().replace('"', "")
        if "=" in p:
            k, _, v = p.partition("=")
            attrs[k.strip().lower()] = v.strip()
        elif p:
            attrs[p.lower()] = ""
    return attrs


def test_cookie_path_covers_admin_and_strategy_routes() -> None:
    assert COOKIE_PATH == "/api/v1"
    for request_path in (
        "/api/v1/admin/me",
        "/api/v1/strategy/roles",
        "/api/v1/strategy/playbooks",
        "/api/v1/strategy/roles/稳健打板手",
    ):
        assert _cookie_sent_to(COOKIE_PATH, request_path), request_path
    assert not _cookie_sent_to(COOKIE_PATH, "/api/v2/strategy/roles")
    assert not _cookie_sent_to(COOKIE_PATH, "/health")


def test_set_session_cookie_path_and_legacy_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "admin_cookie_secure", None)
    response = Response()
    _set_session_cookie(response, "session-token")

    cookies = response.headers.getlist("set-cookie")
    issued = [cookie for cookie in cookies if "max-age=0" not in cookie.lower()]
    cleared = [cookie for cookie in cookies if "max-age=0" in cookie.lower()]
    assert len(issued) == 1
    # G11-1（第 11 轮评审）：签发侧同样解析后判全等——原子串断言依赖
    # Starlette 的属性输出顺序与 `;` 终止符，不是属性值的精确比较。
    issued_attrs = _cookie_attrs(issued[0])
    assert issued_attrs.get("path") == COOKIE_PATH, issued_attrs
    assert "httponly" in issued_attrs and issued_attrs["httponly"] == "", issued_attrs
    assert issued_attrs.get("samesite") == "strict", issued_attrs
    assert f"{settings.admin_cookie_name}=session-token" in issued[0]

    assert len(cleared) == len(LEGACY_COOKIE_PATHS)
    legacy_paths = {_cookie_attrs(cookie).get("path") for cookie in cleared}
    assert legacy_paths == set(LEGACY_COOKIE_PATHS), (
        f"清除头的 Path 必须逐个全等命中旧口径，实得 {sorted(x or '' for x in legacy_paths)}"
    )


def test_clear_session_cookie_expires_current_and_legacy_paths() -> None:
    response = Response()
    _clear_session_cookie(response)
    cookies = response.headers.getlist("set-cookie")
    assert len(cookies) == 1 + len(LEGACY_COOKIE_PATHS)
    for expected_path in (COOKIE_PATH, *LEGACY_COOKIE_PATHS):
        assert any(
            _cookie_attrs(cookie).get("path") == expected_path
            and _cookie_attrs(cookie).get("max-age") == "0"
            for cookie in cookies
        ), expected_path


async def _db_available() -> bool:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
        return True
    except Exception:  # noqa: BLE001 - 任何连库失败都只表示本机无库
        return False


def _disable_dev_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    monkeypatch.setattr(settings, "arena_service_token", "")


@pytest_asyncio.fixture(loop_scope="session")
async def admin_cookie_and_private_role() -> AsyncIterator[tuple[str, str]]:
    """管理员会话 + 一条仅管理员可见的私有角色；返回 (cookie 值, 角色名)。"""
    if not await _db_available():
        pytest.skip("真库用例需要 backend/.env 的 DATABASE_URL")
    tag = f"item618-{uuid.uuid4().hex[:10]}"
    token = secrets.token_urlsafe(32)
    role_name = f"private-{tag}"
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
        await session.execute(
            text(
                "INSERT INTO role (name, mandate, source, visibility, status, user_id) "
                "VALUES (:name, '{\"max_gross_pct\": 0.5}'::jsonb, 'user', 'private', "
                "'active', :uid)"
            ),
            {"name": role_name, "uid": uuid.uuid4()},
        )
    try:
        yield token, role_name
    finally:
        async with session_scope() as session:
            await session.execute(text("DELETE FROM role WHERE name = :name"), {"name": role_name})
            await session.execute(
                text("DELETE FROM admin_session WHERE id = :sid"), {"sid": session_id}
            )
            await session.execute(text("DELETE FROM admin_user WHERE id = :uid"), {"uid": user_id})


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_strategy_roles_accepts_admin_cookie_as_admin(
    api_client: AsyncClient,
    admin_cookie_and_private_role: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带 `admin_session`（Path=/api/v1 会发给 /api/v1/strategy/*）读 roles → 200 且按管理员看。"""
    _disable_dev_fallback(monkeypatch)
    token, role_name = admin_cookie_and_private_role

    response = await api_client.get(
        "/api/v1/strategy/roles",
        headers={"cookie": f"{settings.admin_cookie_name}={token}"},
    )

    assert response.status_code == 200, response.text
    items = response.json()["data"]["fact"]["items"]
    matched = [item for item in items if item["name"] == role_name]
    assert len(matched) == 1, "管理员应能看到其他用户的私有角色"
    assert matched[0]["can_edit"] is True


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_strategy_write_with_admin_cookie_without_csrf_falls_back(
    api_client: AsyncClient,
    admin_cookie_and_private_role: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用户端写请求（无 `X-Admin-Request`）戴着后台 Cookie 不认后台会话，回退到其他凭证。"""
    _disable_dev_fallback(monkeypatch)
    token, _role_name = admin_cookie_and_private_role

    response = await api_client.post(
        "/api/v1/strategy/roles",
        headers={"cookie": f"{settings.admin_cookie_name}={token}"},
        json={},
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.missing_credential"
