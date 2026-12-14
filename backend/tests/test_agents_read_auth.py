"""`GET /agents` 与 `GET /agents/{id}` 的身份鉴权（roadmap #23）。

两条读接口此前没有任何身份依赖：匿名能列出全库 agent，详情还带 `principal_id` /
`mandate` / `api_keys` 元数据。这里守住四件事：

1. 匿名一律 401（用户通道没有 dev 兜底，`api_auth_required` 不影响这条）；
2. 用户 JWT 只读自己名下的 agent（`owner_user_id` 过滤在 SQL 里）；
3. 别人的 agent id 一律 404 `agent.not_owned`，不泄露存在性；
4. 平台公共 agent（`owner_user_id IS NULL`）同样不在任何用户名下。

真库用例：造两个用户、各自的 agent 与一个平台 agent，跑完删干净。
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
    b_agent: UUID
    platform_agent: UUID
    a_headers: dict[str, str]
    b_headers: dict[str, str]


async def _seed_user(session: Any, tag: str) -> tuple[UUID, UUID, dict[str, str]]:
    """建一个用户（principal + user_account）与它名下的一个 agent。"""
    principal_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
    )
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
    agent_principal_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": f"{tag}-agent"},
            )
        ).scalar_one()
    )
    agent_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": f"{tag}-agent",
                    "ns": f"agent.{tag}",
                    "owner": user_id,
                },
            )
        ).scalar_one()
    )
    token, _ = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": tag},
        secret=SIGNING_KEY,
        ttl_hours=1,
    )
    return user_id, agent_id, {"Authorization": f"Bearer {token}"}


async def _seed_platform_agent(session: Any, tag: str) -> UUID:
    """平台公共 agent：`owner_user_id IS NULL`，不属于任何用户。"""
    principal_id = (
        (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
    )
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
    )


async def _cleanup(seeded: Seeded) -> None:
    async with session_scope() as session:
        for agent_id in (seeded.a_agent, seeded.b_agent, seeded.platform_agent):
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
            f"{seeded.tag}-b-agent",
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
        _, a_agent, a_headers = await _seed_user(session, f"{tag}-a")
        _, b_agent, b_headers = await _seed_user(session, f"{tag}-b")
        platform_agent = await _seed_platform_agent(session, f"{tag}-platform")
    seeded = Seeded(
        tag=tag,
        a_agent=a_agent,
        b_agent=b_agent,
        platform_agent=platform_agent,
        a_headers=a_headers,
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


async def test_my_agents_still_works_for_the_same_user(client_and_seed) -> None:
    """同一条用户通道的既有接口不受影响：`/my/agents` 仍返回自己的 agent。"""
    client, seeded = client_and_seed
    response = await client.get("/api/v1/my/agents", headers=seeded.a_headers)
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert [item["agent_id"] for item in items] == [str(seeded.a_agent)]