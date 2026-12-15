"""用户 JWT 改口令 / 管理员重置后失效（P2，安全整改）。

真库 + 真 app：登录拿 token → `/auth/me` 200；管理员重置（`ResetUserPassword`，与
`POST /admin/users/{id}/password` 同一条用例）把账号 `token_version` +1 后，旧 token
一律 401 `auth.token_invalid`；新口令重新登录 200；其他用户不受影响。加列前签发的
旧 token 没有 `ver`，账号没改过口令时按 0 兼容，第一次改口令后同样失效。
"""
from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient

from app.identity.application.admin_users import ResetUserPassword
from app.identity.application.users import RegisterUser
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PASSWORD = "correct-pass-1"
NEW_PASSWORD = "reset-pass-2"


def _tag() -> str:
    return "tok" + uuid.uuid4().hex[:10]


async def _seed_user(username: str, password: str = PASSWORD) -> uuid.UUID:
    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=username, password=password
        )
        return user.id


async def _login(client: AsyncClient, username: str, password: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["access_token"]


async def _me(client: AsyncClient, token: str):
    return await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )


async def _reset(user_id: uuid.UUID, *, password: str | None = None) -> None:
    async with session_scope() as session:
        await ResetUserPassword(SqlIdentityRepository(session)).execute(
            user_id, password=password
        )


async def _version(user_id: uuid.UUID) -> int:
    async with session_scope() as session:
        user = await SqlIdentityRepository(session).get_user_by_id(user_id)
    assert user is not None
    return user.token_version


@module_loop
async def test_password_reset_invalidates_existing_token(api_client: AsyncClient) -> None:
    username = _tag()
    user_id = await _seed_user(username)
    old_token = await _login(api_client, username, PASSWORD)
    assert (await _me(api_client, old_token)).status_code == 200
    assert await _version(user_id) == 0

    await _reset(user_id, password=NEW_PASSWORD)
    assert await _version(user_id) == 1

    # 重置后旧 token 立即 401；文案不泄露「版本不对」这类细节。
    resp = await _me(api_client, old_token)
    assert resp.status_code == 401
    assert resp.json()["data"]["code"] == "auth.token_invalid"

    # 新口令能登录（新 token 带新版本），旧口令不行；旧 token 仍失效。
    new_token = await _login(api_client, username, NEW_PASSWORD)
    assert (await _me(api_client, new_token)).status_code == 200
    old_password = await api_client.post(
        "/api/v1/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert old_password.status_code == 403
    assert (await _me(api_client, old_token)).status_code == 401


@module_loop
async def test_reset_only_invalidates_target_user(api_client: AsyncClient) -> None:
    name_a, name_b = _tag(), _tag()
    user_a = await _seed_user(name_a)
    await _seed_user(name_b)
    token_a = await _login(api_client, name_a, PASSWORD)
    token_b = await _login(api_client, name_b, PASSWORD)

    await _reset(user_a, password=NEW_PASSWORD)

    assert (await _me(api_client, token_a)).status_code == 401
    assert (await _me(api_client, token_b)).status_code == 200


@module_loop
async def test_legacy_token_without_ver_survives_until_first_bump(
    api_client: AsyncClient,
) -> None:
    from app.core.config import settings

    username = _tag()
    user_id = await _seed_user(username)
    async with session_scope() as session:
        user = await SqlIdentityRepository(session).get_user_by_id(user_id)
    assert user is not None
    # 模拟加列前签发的 token：claims 里没有 `ver`。
    key_material = settings.user_jwt_secret
    legacy_token, _ = encode_token(
        subject=user.principal_id,
        claims={"uid": str(user.id), "name": user.username},
        secret=key_material,
        ttl_hours=1,
    )
    # 账号 token_version 仍是 0 → 旧 token 按 `ver=0` 兼容。
    assert (await _me(api_client, legacy_token)).status_code == 200

    await _reset(user_id, password=NEW_PASSWORD)
    assert (await _me(api_client, legacy_token)).status_code == 401


@module_loop
async def test_concurrent_resets_each_bump_once(api_client: AsyncClient) -> None:
    username = _tag()
    user_id = await _seed_user(username)
    assert await _version(user_id) == 0

    # 并发重置由数据库行级串行化：5 次重置 = +5，不丢更新、也不把一次重置算两次。
    await asyncio.gather(
        *[_reset(user_id, password=f"reset-pass-{i}") for i in range(5)]
    )
    assert await _version(user_id) == 5


def _admin_headers() -> dict[str, str]:
    from app.core.config import settings

    return {
        "cookie": f"{settings.admin_cookie_name}=tok",
        "x-admin-request": "1",
    }


class _FakeAdminAuth:
    """替换 `AuthenticateAdminSession`：跳过登录，直接给一个全权管理员。"""

    def __init__(self, principal) -> None:
        self.principal = principal

    def __call__(self, repo):
        return self

    async def execute(self, token, *, policy=None):
        return self.principal


def _admin_principal():
    from app.identity.domain.admin import (
        AdminPrincipal,
        AdminRole,
        AdminStatus,
        AdminUser,
    )

    user = AdminUser(
        id="u-tokver",
        username="token-version-admin",
        display_name=None,
        role="super_admin",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    return AdminPrincipal(
        user=user,
        role=AdminRole("super_admin", None, ("*",)),
        session_id="s-tokver",
        permissions=("*",),
    )


@pytest.fixture()
def admin_auth(monkeypatch):
    from app.identity.api import admin_deps

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(
        admin_deps, "AuthenticateAdminSession", _FakeAdminAuth(_admin_principal())
    )


@module_loop
async def test_admin_reset_route_invalidates_user_token(
    api_client: AsyncClient, admin_auth
) -> None:
    """走真实后台路由 `POST /admin/users/{id}/password`，证明路由链路也踢旧 token。"""
    username = _tag()
    user_id = await _seed_user(username)
    token = await _login(api_client, username, PASSWORD)
    assert (await _me(api_client, token)).status_code == 200

    resp = await api_client.post(
        f"/api/v1/admin/users/{user_id}/password",
        json={"password": NEW_PASSWORD},
        headers=_admin_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert await _version(user_id) == 1

    assert (await _me(api_client, token)).status_code == 401
    new_token = await _login(api_client, username, NEW_PASSWORD)
    assert (await _me(api_client, new_token)).status_code == 200