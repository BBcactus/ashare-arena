"""`GET /agents` 与 `GET /agents/{id}` 的身份鉴权（roadmap #23）。

两条读接口此前没有任何身份依赖：匿名能列出全库 agent，详情还带 `principal_id` /
`mandate` / `api_keys` 元数据。这里守住五件事：

1. 匿名一律 401（用户通道没有 dev 兜底，`api_auth_required` 不影响这条）；
2. 用户 JWT 只读自己名下的 agent（`owner_user_id` 过滤在 SQL 里）；
3. 别人的 agent id 一律 404 `agent.not_owned`，不泄露存在性；
4. 平台公共 agent（`owner_user_id IS NULL`）同样不在任何用户名下；
5. 软删 agent 与 `/my/agents` 默认口径一致：列表不列、详情 404。

真库用例：造两个用户（各一个活 agent + 一个软删 agent）与一个平台 agent，
跑完删干净。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.main import app
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
SIGNING_KEY = settings.user_jwt_secret


@dataclass(frozen=True)
class Seeded:
    tag: str
    a_agent: UUID
    a_deleted_agent: UUID
    b_agent: UUID
    b_deleted_agent: UUID
    platform_agent: UUID
    a_headers: dict[str, str]
    a_expired_headers: dict[str, str]
    b_headers: dict[str, str]


async def _insert_principal(session: Any, *, kind: str, name: str) -> UUID:
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES (:kind, :name) RETURNING id"
                ),
                {"kind": kind, "name": name},
            )
        ).scalar_one()
    )


async def _insert_agent(
    session: Any,
    *,
    principal_id: UUID,
    name: str,
    namespace: str,
    owner: UUID | None = None,
    deleted: bool = False,
) -> UUID:
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status, deleted_at) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, :status, "
                    "CASE WHEN :deleted THEN now() ELSE NULL END) RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": name,
                    "ns": namespace,
                    "owner": owner,
                    "status": "disabled" if deleted else "active",
                    "deleted": deleted,
                },
            )
        ).scalar_one()
    )


async def _seed_user(
    session: Any, tag: str
) -> tuple[UUID, UUID, UUID, dict[str, str], dict[str, str]]:
    """建一个用户：一个活 agent、一个软删 agent；返回活/删 id 与活/过期 token。"""
    principal_id = await _insert_principal(session, kind="user", name=tag)
    user_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
    )
    live_principal_id = await _insert_principal(
        session, kind="agent", name=f"{tag}-agent"
    )
    live_agent_id = await _insert_agent(
        session,
        principal_id=live_principal_id,
        name=f"{tag}-agent",
        namespace=f"agent.{tag}",
        owner=user_id,
    )
    deleted_principal_id = await _insert_principal(
        session, kind="agent", name=f"{tag}-deleted-agent"
    )
    deleted_agent_id = await _insert_agent(
        session,
        principal_id=deleted_principal_id,
        name=f"{tag}-deleted-agent",
        namespace=f"agent.{tag}-deleted",
        owner=user_id,
        deleted=True,
    )
    claims = {"uid": str(user_id), "name": tag}
    token, _ = encode_token(
        subject=principal_id,
        claims=claims,
        secret=SIGNING_KEY,
        ttl_hours=1,
    )
    expired_token, _ = encode_token(
        subject=principal_id,
        claims=claims,
        secret=SIGNING_KEY,
        ttl_hours=-1,
    )
    return (
        user_id,
        live_agent_id,
        deleted_agent_id,
        {"Authorization": f"Bearer {token}"},
        {"Authorization": f"Bearer {expired_token}"},
    )


async def _seed_platform_agent(session: Any, tag: str) -> UUID:
    """平台公共 agent：`owner_user_id IS NULL`，不属于任何用户。"""
    principal_id = await _insert_principal(session, kind="agent", name=tag)
    return await _insert_agent(
        session,
        principal_id=principal_id,
        name=tag,
        namespace=f"agent.{tag}",
    )


async def _cleanup(seeded: Seeded) -> None:
    async with session_scope() as session:
        for agent_id in (
            seeded.a_agent,
            seeded.a_deleted_agent,
            seeded.b_agent,
            seeded.b_deleted_agent,
            seeded.platform_agent,
        ):
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
            )
        for username in (f"{seeded.tag}-a", f"{seeded.tag}-b"):
            await session.execute(
                text("DELETE FROM user_account WHERE username = :username"),
                {"username": username},
            )
        for name in (
            f"{seeded.tag}-a",
            f"{seeded.tag}-b",
            f"{seeded.tag}-a-agent",
            f"{seeded.tag}-a-deleted-agent",
            f"{seeded.tag}-b-agent",
            f"{seeded.tag}-b-deleted-agent",
            f"{seeded.tag}-platform",
        ):
            await session.execute(
                text("DELETE FROM principal WHERE display_name = :name"), {"name": name}
            )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def client_and_seed() -> AsyncIterator[tuple[AsyncClient, Seeded]]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库只表示本机无库
        pytest.skip(f"读接口鉴权用例需要 backend/.env 的 DATABASE_URL：{exc}")

    tag = f"agentsread-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        _, a_agent, a_deleted, a_headers, a_expired = await _seed_user(
            session, f"{tag}-a"
        )
        _, b_agent, b_deleted, b_headers, _ = await _seed_user(session, f"{tag}-b")
        platform_agent = await _seed_platform_agent(session, f"{tag}-platform")
    seeded = Seeded(
        tag=tag,
        a_agent=a_agent,
        a_deleted_agent=a_deleted,
        b_agent=b_agent,
        b_deleted_agent=b_deleted,
        platform_agent=platform_agent,
        a_headers=a_headers,
        a_expired_headers=a_expired,
        b_headers=b_headers,
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client, seeded
    finally:
        await _cleanup(seeded)


def _agent_ids(payload: dict[str, Any]) -> list[str]:
    return [item["agent_id"] for item in payload["data"]["agents"]]


async def _agent_row(agent_id: UUID) -> tuple[str, Any, str]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT status, deleted_at, name FROM agent WHERE id = :aid"),
                {"aid": agent_id},
            )
        ).first()
    assert row is not None
    return row[0], row[1], row[2]


async def test_anonymous_list_agents_is_401(client_and_seed) -> None:
    client, _ = client_and_seed
    response = await client.get("/api/v1/agents")
    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.missing_token"


async def test_anonymous_agent_detail_is_401(client_and_seed) -> None:
    client, seeded = client_and_seed
    response = await client.get(f"/api/v1/agents/{seeded.a_agent}")
    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.missing_token"


async def test_list_only_returns_caller_owned_agents(client_and_seed) -> None:
    client, seeded = client_and_seed
    response = await client.get("/api/v1/agents", headers=seeded.a_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert _agent_ids(payload) == [str(seeded.a_agent)]
    assert payload["data"]["count"] == 1


async def test_other_users_credential_cannot_see_the_first_users_agent(
    client_and_seed,
) -> None:
    client, seeded = client_and_seed
    response = await client.get("/api/v1/agents", headers=seeded.b_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert _agent_ids(payload) == [str(seeded.b_agent)]
    assert str(seeded.a_agent) not in _agent_ids(payload)


async def test_own_agent_detail_is_200(client_and_seed) -> None:
    client, seeded = client_and_seed
    response = await client.get(
        f"/api/v1/agents/{seeded.a_agent}", headers=seeded.a_headers
    )
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["agent_id"] == str(seeded.a_agent)
    assert payload["api_keys"] == []


async def test_other_users_agent_detail_is_404_not_403(client_and_seed) -> None:
    client, seeded = client_and_seed
    response = await client.get(
        f"/api/v1/agents/{seeded.b_agent}", headers=seeded.a_headers
    )
    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"


async def test_platform_agent_is_invisible_to_users(client_and_seed) -> None:
    client, seeded = client_and_seed
    response = await client.get(
        f"/api/v1/agents/{seeded.platform_agent}", headers=seeded.a_headers
    )
    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"


async def test_soft_deleted_own_agent_is_not_listed_and_detail_is_404(
    client_and_seed,
) -> None:
    """与 `/my/agents` 同口径：软删 agent 默认不列，详情也不放行。"""
    client, seeded = client_and_seed
    listing = await client.get("/api/v1/agents", headers=seeded.a_headers)
    assert listing.status_code == 200, listing.text
    assert str(seeded.a_deleted_agent) not in _agent_ids(listing.json())

    detail = await client.get(
        f"/api/v1/agents/{seeded.a_deleted_agent}", headers=seeded.a_headers
    )
    assert detail.status_code == 404, detail.text
    assert detail.json()["data"]["code"] == "agent.not_owned"


async def test_cross_user_soft_deleted_agent_is_404(client_and_seed) -> None:
    """A 读 B 的 soft-deleted agent：归属过滤先于软删口径，仍是不泄露存在性的 404。"""
    client, seeded = client_and_seed
    response = await client.get(
        f"/api/v1/agents/{seeded.b_deleted_agent}", headers=seeded.a_headers
    )
    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"


async def test_expired_jwt_is_401(client_and_seed) -> None:
    client, seeded = client_and_seed
    response = await client.get("/api/v1/agents", headers=seeded.a_expired_headers)
    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.token_invalid"


async def test_malformed_jwt_is_401(client_and_seed) -> None:
    client, _ = client_and_seed
    response = await client.get(
        "/api/v1/agents", headers={"Authorization": "Bearer not-a-jwt"}
    )
    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.token_invalid"


async def test_my_agents_still_works_for_the_same_user(client_and_seed) -> None:
    """同一条用户通道的既有接口不受影响：`/my/agents` 仍只列自己的活 agent。"""
    client, seeded = client_and_seed
    response = await client.get("/api/v1/my/agents", headers=seeded.a_headers)
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert [item["agent_id"] for item in items] == [str(seeded.a_agent)]


async def test_soft_deleted_agent_cannot_be_reactivated(client_and_seed) -> None:
    """A5：已软删 agent 的 status 改 active 必须 404，库里状态不得变。"""
    client, seeded = client_and_seed
    before = await _agent_row(seeded.a_deleted_agent)

    response = await client.post(
        f"/api/v1/my/agents/{seeded.a_deleted_agent}/status",
        headers=seeded.a_headers,
        json={"status": "active"},
    )

    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"
    assert await _agent_row(seeded.a_deleted_agent) == before


async def test_soft_deleted_agent_cannot_be_patched(client_and_seed) -> None:
    """A5：已软删 agent 的 PATCH 必须 404，名字等字段不得变。"""
    client, seeded = client_and_seed
    before = await _agent_row(seeded.a_deleted_agent)

    response = await client.patch(
        f"/api/v1/my/agents/{seeded.a_deleted_agent}",
        headers=seeded.a_headers,
        json={"name": f"{seeded.tag}-resurrected"},
    )

    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"
    assert await _agent_row(seeded.a_deleted_agent) == before


async def test_live_agent_status_and_patch_still_work(client_and_seed) -> None:
    """A5 的对照组：活 agent 的暂停与改名保持原行为。"""
    client, seeded = client_and_seed

    paused = await client.post(
        f"/api/v1/my/agents/{seeded.a_agent}/status",
        headers=seeded.a_headers,
        json={"status": "paused"},
    )
    assert paused.status_code == 200, paused.text
    assert (await _agent_row(seeded.a_agent))[0] == "paused"

    renamed = await client.patch(
        f"/api/v1/my/agents/{seeded.a_agent}",
        headers=seeded.a_headers,
        json={"name": f"{seeded.tag}-renamed"},
    )
    assert renamed.status_code == 200, renamed.text
    status, deleted_at, name = await _agent_row(seeded.a_agent)
    assert (status, deleted_at, name) == ("paused", None, f"{seeded.tag}-renamed")


async def test_other_users_write_is_404(client_and_seed) -> None:
    """A5：A 改 B 的活 agent 仍为 404，B 改自己的正常。"""
    client, seeded = client_and_seed

    intruder = await client.patch(
        f"/api/v1/my/agents/{seeded.b_agent}",
        headers=seeded.a_headers,
        json={"name": f"{seeded.tag}-hijacked"},
    )
    assert intruder.status_code == 404, intruder.text
    assert intruder.json()["data"]["code"] == "agent.not_owned"

    owner = await client.patch(
        f"/api/v1/my/agents/{seeded.b_agent}",
        headers=seeded.b_headers,
        json={"name": f"{seeded.tag}-b-renamed"},
    )
    assert owner.status_code == 200, owner.text