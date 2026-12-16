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
from sqlalchemy import text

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


async def _reset(
    user_id: uuid.UUID,
    *,
    password: str | None = None,
    revoke_agent_credentials: bool = True,
) -> None:
    async with session_scope() as session:
        await ResetUserPassword(SqlIdentityRepository(session)).execute(
            user_id,
            password=password,
            revoke_agent_credentials=revoke_agent_credentials,
        )


async def _version(user_id: uuid.UUID) -> int:
    async with session_scope() as session:
        user = await SqlIdentityRepository(session).get_user_by_id(user_id)
    assert user is not None
    return user.token_version


async def _credential_version(user_id: uuid.UUID) -> int:
    async with session_scope() as session:
        user = await SqlIdentityRepository(session).get_user_by_id(user_id)
    assert user is not None
    return user.credential_version


async def _seed_agent(user_id: uuid.UUID, tag: str) -> uuid.UUID:
    """直接落一个归属该用户的 agent（不动角色/打法目录，测试只关心归属与凭据）。"""
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :name) RETURNING id"
                ),
                {"name": f"{tag}-agent"},
            )
        ).scalar_one()
        return (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id) VALUES (:pid, :name, '稳健打板手', :ns, :owner) "
                    "RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": f"{tag}-agent",
                    "ns": f"agent.{tag}",
                    "owner": user_id,
                },
            )
        ).scalar_one()


async def _issue_apikey(client: AsyncClient, token: str, agent_id: uuid.UUID) -> str:
    resp = await client.post(
        f"/api/v1/my/agents/{agent_id}/apikeys",
        json={"name": "token-version-test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["apikey"]


async def _issue_pairing_code(
    client: AsyncClient, token: str, agent_id: uuid.UUID
) -> str:
    resp = await client.post(
        f"/api/v1/my/agents/{agent_id}/pairing-code",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["code"]


async def _wakes_with(client: AsyncClient, credential: str, *, agent_id=None):
    headers = {"Authorization": f"Bearer {credential}"}
    if agent_id is not None:
        headers["X-Arena-Agent"] = str(agent_id)
    return await client.get("/api/v1/wakes", headers=headers)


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
    assert await _credential_version(user_id) == 5  # 默认轮换，两个水位同步推进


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

    async def execute(self, token, *, policy=None, slide=None):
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
    assert resp.json()["data"]["agent_credentials_revoked"] is True
    assert await _version(user_id) == 1
    assert await _credential_version(user_id) == 1

    assert (await _me(api_client, token)).status_code == 401
    new_token = await _login(api_client, username, NEW_PASSWORD)
    assert (await _me(api_client, new_token)).status_code == 200


@module_loop
async def test_admin_reset_route_can_keep_agent_credentials(
    api_client: AsyncClient, admin_auth
) -> None:
    username = _tag()
    user_id = await _seed_user(username)
    agent_id = await _seed_agent(user_id, username)
    token = await _login(api_client, username, PASSWORD)
    key = await _issue_apikey(api_client, token, agent_id)

    resp = await api_client.post(
        f"/api/v1/admin/users/{user_id}/password",
        json={"password": NEW_PASSWORD, "revoke_agent_credentials": False},
        headers=_admin_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["agent_credentials_revoked"] is False
    assert await _version(user_id) == 1
    assert await _credential_version(user_id) == 0

    assert (await _me(api_client, token)).status_code == 401
    assert (await _wakes_with(api_client, key)).status_code == 200


@module_loop
async def test_user_identity_path_rejects_stale_token_after_reset(
    api_client: AsyncClient,
) -> None:
    """`require_agent` 的用户 JWT 分支（`user_identity`）也必须复查版本。

    这条路径不经过 `user_from_token`，只靠 `/auth/me` 的用例测不到；用 agent 作用域
    的 `/wakes` 打它，删掉 `deps.py` 里 `user_identity` 的版本比对后必须变红。
    """
    username = _tag()
    user_id = await _seed_user(username)
    agent_id = await _seed_agent(user_id, username)
    token = await _login(api_client, username, PASSWORD)
    assert (await _wakes_with(api_client, token, agent_id=agent_id)).status_code == 200

    await _reset(user_id, password=NEW_PASSWORD)

    resp = await _wakes_with(api_client, token, agent_id=agent_id)
    assert resp.status_code == 401
    assert resp.json()["data"]["code"] == "auth.token_invalid"


@module_loop
async def test_password_reset_revokes_apikey_issued_before(api_client: AsyncClient) -> None:
    """改口令 = 该用户名下全部凭据轮换：旧 apikey 401 `auth.apikey_stale`。"""
    name_a, name_b = _tag(), _tag()
    user_a = await _seed_user(name_a)
    user_b = await _seed_user(name_b)
    agent_a = await _seed_agent(user_a, name_a)
    agent_b = await _seed_agent(user_b, name_b)
    token_a = await _login(api_client, name_a, PASSWORD)
    token_b = await _login(api_client, name_b, PASSWORD)
    key_a = await _issue_apikey(api_client, token_a, agent_a)
    key_b = await _issue_apikey(api_client, token_b, agent_b)
    assert (await _wakes_with(api_client, key_a)).status_code == 200
    assert (await _wakes_with(api_client, key_b)).status_code == 200

    await _reset(user_a, password=NEW_PASSWORD)
    assert await _version(user_a) == 1
    assert await _credential_version(user_a) == 1  # 默认全量轮换

    stale = await _wakes_with(api_client, key_a)
    assert stale.status_code == 401
    assert stale.json()["data"]["code"] == "auth.apikey_stale"
    # 别的用户的 key 不受影响
    assert (await _wakes_with(api_client, key_b)).status_code == 200
    # 用新登录的 JWT 重新签发后恢复可用
    token_new = await _login(api_client, name_a, NEW_PASSWORD)
    key_new = await _issue_apikey(api_client, token_new, agent_a)
    assert (await _wakes_with(api_client, key_new)).status_code == 200


@module_loop
async def test_password_reset_invalidates_unexchanged_pairing_code(
    api_client: AsyncClient,
) -> None:
    username = _tag()
    user_id = await _seed_user(username)
    agent_id = await _seed_agent(user_id, username)
    token = await _login(api_client, username, PASSWORD)
    code = await _issue_pairing_code(api_client, token, agent_id)

    await _reset(user_id, password=NEW_PASSWORD)

    stale = await api_client.post("/api/v1/pairing/exchange", json={"code": code})
    assert stale.status_code == 403
    assert stale.json()["data"]["code"] == "auth.pairing_code_stale"

    # 重置后用新 JWT 重新签发的配对码照常可兑换
    token_new = await _login(api_client, username, NEW_PASSWORD)
    fresh = await _issue_pairing_code(api_client, token_new, agent_id)
    exchanged = await api_client.post("/api/v1/pairing/exchange", json={"code": fresh})
    assert exchanged.status_code == 200, exchanged.text
    assert exchanged.json()["data"]["apikey"]


@module_loop
async def test_reset_can_keep_agent_credentials(api_client: AsyncClient) -> None:
    """传 `revoke_agent_credentials=false`：只踢用户会话，agent 凭据继续可用。"""
    username = _tag()
    user_id = await _seed_user(username)
    agent_id = await _seed_agent(user_id, username)
    token = await _login(api_client, username, PASSWORD)
    key = await _issue_apikey(api_client, token, agent_id)
    code = await _issue_pairing_code(api_client, token, agent_id)

    await _reset(user_id, password=NEW_PASSWORD, revoke_agent_credentials=False)

    assert await _version(user_id) == 1
    assert await _credential_version(user_id) == 0
    # 旧 JWT 仍然失效：/auth/me 与 agent 作用域入口都 401。
    assert (await _me(api_client, token)).status_code == 401
    assert (
        await _wakes_with(api_client, token, agent_id=agent_id)
    ).status_code == 401
    # agent 凭据继续可用：旧 apikey 200、未兑换的配对码仍能换。
    assert (await _wakes_with(api_client, key)).status_code == 200
    exchanged = await api_client.post("/api/v1/pairing/exchange", json={"code": code})
    assert exchanged.status_code == 200, exchanged.text
    assert exchanged.json()["data"]["apikey"]