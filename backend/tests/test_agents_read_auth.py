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
from httpx import AsyncClient
from sqlalchemy import bindparam, text

from app.core.config import settings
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


async def _insert_capital_account(
    session: Any, *, principal_id: UUID, name: str, cash: str
) -> UUID:
    """给 agent principal 建一个现金账户（竞赛奖金账户同形）。"""
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO capital_account "
                    "(principal_id, name, initial_capital, cash, withdrawable_cash, source) "
                    "VALUES (:pid, :name, :cash, :cash, :cash, 'personal') RETURNING id"
                ),
                {"pid": principal_id, "name": name, "cash": cash},
            )
        ).scalar_one()
    )


async def _insert_note(session: Any, *, agent_id: UUID, claim: str) -> int:
    """写一条 note，让 DELETE 走软删分支（note 在 HISTORY_TABLES 里）。"""
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO note (agent_id, subject, claim, evidence, confidence, as_of) "
                    "VALUES (:aid, 'probe', :claim, 'probe', 0.9, now()) RETURNING id"
                ),
                {"aid": agent_id, "claim": claim},
            )
        ).scalar_one()
    )


async def _insert_chat_message(
    session: Any, *, agent_id: UUID, role: str, content: str
) -> int:
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO chat_message (agent_id, role, content) "
                    "VALUES (:aid, :role, :content) RETURNING id"
                ),
                {"aid": agent_id, "role": role, "content": content},
            )
        ).scalar_one()
    )


async def _insert_room(session: Any, *, owner_user_id: UUID, name: str) -> int:
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO chat_room (owner_user_id, name) "
                    "VALUES (:uid, :name) RETURNING id"
                ),
                {"uid": owner_user_id, "name": name},
            )
        ).scalar_one()
    )


async def _insert_room_member(session: Any, *, room_id: int, agent_id: UUID) -> None:
    await session.execute(
        text(
            "INSERT INTO chat_room_member (room_id, agent_id) "
            "VALUES (:rid, :aid) ON CONFLICT DO NOTHING"
        ),
        {"rid": room_id, "aid": agent_id},
    )


async def _insert_room_message(
    session: Any, *, room_id: int, sender_type: str, sender_id: UUID | None, content: str
) -> int:
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO chat_room_message "
                    "(room_id, sender_type, sender_id, content) "
                    "VALUES (:rid, :sender_type, :sid, :content) RETURNING id"
                ),
                {
                    "rid": room_id,
                    "sender_type": sender_type,
                    "sid": sender_id,
                    "content": content,
                },
            )
        ).scalar_one()
    )


async def _user_principal_id(username: str) -> UUID:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT principal_id FROM user_account WHERE username = :u"),
                {"u": username},
            )
        ).scalar_one()


async def _user_account_id(username: str) -> UUID:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT id FROM user_account WHERE username = :u"),
                {"u": username},
            )
        ).scalar_one()


async def _agent_principal_id(agent_id: UUID) -> UUID:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT principal_id FROM agent WHERE id = :aid"),
                {"aid": agent_id},
            )
        ).scalar_one()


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
    """按「子表 → 主表」清掉本用例造的数据（含软删/聊天/账户）。"""
    agent_ids = [
        seeded.a_agent,
        seeded.a_deleted_agent,
        seeded.b_agent,
        seeded.b_deleted_agent,
        seeded.platform_agent,
    ]
    usernames = [f"{seeded.tag}-a", f"{seeded.tag}-b"]
    principal_names = [
        f"{seeded.tag}-a",
        f"{seeded.tag}-b",
        f"{seeded.tag}-a-agent",
        f"{seeded.tag}-a-deleted-agent",
        f"{seeded.tag}-b-agent",
        f"{seeded.tag}-b-deleted-agent",
        f"{seeded.tag}-platform",
    ]

    async with session_scope() as session:
        user_ids = (
            await session.execute(
                text(
                    "SELECT id FROM user_account WHERE username IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": usernames},
            )
        ).scalars().all()
        agent_principals = (
            await session.execute(
                text(
                    "SELECT principal_id FROM agent WHERE id IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": agent_ids},
            )
        ).scalars().all()
        user_principals = (
            await session.execute(
                text(
                    "SELECT principal_id FROM user_account WHERE id IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": user_ids},
            )
        ).scalars().all()
        principal_ids = list({*agent_principals, *user_principals})

        if user_ids:
            room_ids = (
                await session.execute(
                    text(
                        "SELECT id FROM chat_room WHERE owner_user_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": user_ids},
                )
            ).scalars().all()
            if room_ids:
                await session.execute(
                    text(
                        "DELETE FROM chat_room_message WHERE room_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": room_ids},
                )
                await session.execute(
                    text(
                        "DELETE FROM chat_room_member WHERE room_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": room_ids},
                )
                await session.execute(
                    text(
                        "DELETE FROM chat_room WHERE id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": room_ids},
                )
        await session.execute(
            text("DELETE FROM chat_room_member WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM chat_message WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM note WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM agent_account_binding WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        if principal_ids:
            await session.execute(
                text(
                    "DELETE FROM capital_account WHERE principal_id IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": principal_ids},
            )
        await session.execute(
            text("DELETE FROM agent WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM user_account WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": user_ids},
        )
        await session.execute(
            text("DELETE FROM principal WHERE display_name IN :names").bindparams(
                bindparam("names", expanding=True)
            ),
            {"names": principal_names},
        )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def client_and_seed(
    api_client: AsyncClient,
) -> AsyncIterator[tuple[AsyncClient, Seeded]]:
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
        yield api_client, seeded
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


# ---------------------------------------------------- B1 软删 agent 的资金账户


async def test_soft_deleted_agent_account_stays_visible(client_and_seed) -> None:
    """删除 agent 不等于删除它的现金账户：`/my/accounts` 与详情都仍可达。"""
    client, seeded = client_and_seed
    principal_id = await _agent_principal_id(seeded.a_deleted_agent)
    async with session_scope() as session:
        account_id = await _insert_capital_account(
            session,
            principal_id=principal_id,
            name=f"{seeded.tag}-deleted-wallet",
            cash="9999.00",
        )

    listing = await client.get("/api/v1/my/accounts", headers=seeded.a_headers)
    assert listing.status_code == 200, listing.text
    items = listing.json()["data"]["items"]
    wallet = next(item for item in items if item["account_id"] == str(account_id))
    assert wallet["cash"] == 9999.0

    detail = await client.get(
        f"/api/v1/my/accounts/{account_id}", headers=seeded.a_headers
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["cash"] == 9999.0

    overview = await client.get("/api/v1/my/overview", headers=seeded.a_headers)
    assert overview.status_code == 200, overview.text
    summary = overview.json()["data"]
    assert summary["cash"] == 9999.0
    assert summary["agents"]["total"] == 1  # agent 计数仍只算活 agent

    # 配额口径：账户仍在用户名下且可操作，就仍占「最多 5 个」名额；
    # 想释放名额只能归档/删除账户，不能靠删 agent 绕过。
    from app.trading.infrastructure.sql_repository import SqlTradingRepository

    user_principal = await _user_principal_id(f"{seeded.tag}-a")
    async with session_scope() as session:
        active = await SqlTradingRepository(session).count_active_personal_accounts(
            user_principal
        )
    assert active == 1


async def test_delete_agent_keeps_its_account_visible(client_and_seed) -> None:
    """真实 `DELETE /my/agents/{id}`（有 note → 软删）前后，账户不消失、现金不变。"""
    client, seeded = client_and_seed
    principal_id = await _agent_principal_id(seeded.a_agent)
    async with session_scope() as session:
        account_id = await _insert_capital_account(
            session,
            principal_id=principal_id,
            name=f"{seeded.tag}-live-wallet",
            cash="12345.00",
        )
        await _insert_note(session, agent_id=seeded.a_agent, claim="force soft delete")

    before = await client.get("/api/v1/my/accounts", headers=seeded.a_headers)
    assert before.status_code == 200, before.text
    assert str(account_id) in {
        item["account_id"] for item in before.json()["data"]["items"]
    }

    deleted = await client.delete(
        f"/api/v1/my/agents/{seeded.a_agent}", headers=seeded.a_headers
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["mode"] == "soft"

    after = await client.get("/api/v1/my/accounts", headers=seeded.a_headers)
    assert after.status_code == 200, after.text
    wallet = next(
        item
        for item in after.json()["data"]["items"]
        if item["account_id"] == str(account_id)
    )
    assert wallet["cash"] == 12345.0

    detail = await client.get(
        f"/api/v1/my/accounts/{account_id}", headers=seeded.a_headers
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["cash"] == 12345.0
    assert (await _agent_row(seeded.a_agent))[1] is not None


# ------------------------------------------------ B2 软删 agent 的聊天历史


async def test_deleted_agent_dm_history_stays_readable(client_and_seed) -> None:
    """私聊历史：inbox 仍列出、`GET /chat/messages` 仍能以软删 agent 打开。"""
    client, seeded = client_and_seed
    async with session_scope() as session:
        await _insert_chat_message(
            session,
            agent_id=seeded.a_deleted_agent,
            role="agent",
            content=f"{seeded.tag}-old-dm",
        )

    inbox = await client.get("/api/v1/agent/inbox", headers=seeded.a_headers)
    assert inbox.status_code == 200, inbox.text
    dm = next(
        item
        for item in inbox.json()["data"]["fact"]["items"]
        if item["agent_id"] == str(seeded.a_deleted_agent)
    )
    assert dm["last_message"]["content"] == f"{seeded.tag}-old-dm"

    history = await client.get(
        "/api/v1/chat/messages",
        headers={**seeded.a_headers, "X-Arena-Agent": str(seeded.a_deleted_agent)},
    )
    assert history.status_code == 200, history.text
    assert f"{seeded.tag}-old-dm" in {
        item["content"] for item in history.json()["data"]["fact"]["items"]
    }


async def test_deleted_agent_group_author_keeps_its_name(client_and_seed) -> None:
    """群聊：软删成员仍显示删除前的名字，不回落到 `agent#<uuid>`。"""
    client, seeded = client_and_seed
    user_id = await _user_account_id(f"{seeded.tag}-a")
    async with session_scope() as session:
        room_id = await _insert_room(
            session, owner_user_id=user_id, name=f"{seeded.tag}-room"
        )
        await _insert_room_member(
            session, room_id=room_id, agent_id=seeded.a_deleted_agent
        )
        await _insert_room_message(
            session,
            room_id=room_id,
            sender_type="agent",
            sender_id=seeded.a_deleted_agent,
            content=f"{seeded.tag}-old-room-message",
        )

    rooms = await client.get("/api/v1/rooms", headers=seeded.a_headers)
    assert rooms.status_code == 200, rooms.text
    room = next(
        item for item in rooms.json()["data"]["fact"]["items"] if item["id"] == room_id
    )
    assert room["last_message"]["sender_label"] == f"{seeded.tag}-a-deleted-agent"

    detail = await client.get(f"/api/v1/rooms/{room_id}", headers=seeded.a_headers)
    assert detail.status_code == 200, detail.text
    member_ids = {item["agent_id"] for item in detail.json()["data"]["fact"]["members"]}
    assert str(seeded.a_deleted_agent) in member_ids

    messages = await client.get(
        f"/api/v1/rooms/{room_id}/messages", headers=seeded.a_headers
    )
    assert messages.status_code == 200, messages.text
    assert messages.json()["data"]["fact"]["items"][0]["sender_id"] == str(
        seeded.a_deleted_agent
    )


# ------------------------------------------- B3 写入口参数化（软删一律 404）


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("put", "/api/v1/my/agents/{aid}/web-access", {"json": {"allow_web": True}}),
        ("post", "/api/v1/my/agents/{aid}/pairing-code", {"json": {}}),
        ("post", "/api/v1/my/agents/{aid}/apikeys", {"json": {}}),
        ("post", "/api/v1/my/agents/{aid}/unbind", {}),
        (
            "post",
            "/api/v1/my/agents/{aid}/accounts",
            {"json": {"account_id": str(uuid.uuid4())}},
        ),
        (
            "post",
            "/api/v1/my/agents/{aid}/calendar/entries",
            {
                "json": {
                    "title": "probe",
                    "due_at": "2030-01-01T10:00:00+08:00",
                    "wake": False,
                }
            },
        ),
        ("post", "/api/v1/my/agents/{aid}/agenda/1/done", {"json": {}}),
        ("delete", "/api/v1/my/agents/{aid}/calendar/entries/1", {}),
    ],
)
async def test_soft_deleted_agent_write_matrix_is_404(
    client_and_seed, method: str, path: str, kwargs: dict[str, Any]
) -> None:
    """A5 的代表性矩阵：各类 owner 写入口对软删 agent 都 404，且不改 agent 行。"""
    client, seeded = client_and_seed
    before = await _agent_row(seeded.a_deleted_agent)
    response = await client.request(
        method,
        path.format(aid=seeded.a_deleted_agent),
        headers=seeded.a_headers,
        **kwargs,
    )
    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"
    assert await _agent_row(seeded.a_deleted_agent) == before