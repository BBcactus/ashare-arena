"""安全整改 A：用户域强制鉴权与 dev 匿名兜底收敛（VULN-01 / VULN-02 / VULN-12）。

覆盖四类断言：
1. dev 兜底显式 opt-in：flag 关闭（dev）与 prod 配置下，匿名访问身份接口一律 401/403；
2. 默认上下文读端点：匿名拒绝，用户 JWT 名下无 agent 时 404（不落到默认/他人 agent），
   带自己的 agent 时只返回自己的数据；
3. 配对码链路：匿名不能签发，用户只能签自己名下未删 agent，owner key 通道正常，
   exchange 一次性/过期/无效照旧；
4. 运维接口（system / roll-t1 / risk 只读）的鉴权口径：owner key 或服务 token 可用，
   agent apikey 403，匿名 401。

真库用例：造两个用户（各一个活 agent + 一个软删 agent）与一个无 agent 用户，
跑完按「子表 → 主表」清理，不碰开发库。
"""

from __future__ import annotations

import asyncio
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
from app.identity.application.agents import (
    Authenticate,
    DeleteAgent,
    ExchangePairingCode,
    IssueApiKey,
    IssuePairingCode,
    hash_secret,
)
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.agent_purge.sql_store import SqlAgentPurge
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, NotFound, Unauthorized
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import now_utc

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
PREFIX = "seca-"


@pytest_asyncio.fixture(autouse=True, loop_scope=LOOP_SCOPE)
async def _clear_auth_throttle() -> AsyncIterator[None]:
    """隔离认证限流状态：本模块大量配对码请求共用测试客户端 IP。

    `auth_throttle` 是跨用例的持久状态；全量套件里前面模块消耗的配额会让
    配对码用例变成 429。清表只重置测试夹具状态，不改任何业务断言。
    """
    async with session_scope() as session:
        await session.execute(text("DELETE FROM auth_throttle"))
        await session.commit()
    yield


@dataclass(frozen=True)
class UserSeed:
    tag: str
    principal_id: UUID
    user_id: UUID
    agent_principal_id: UUID | None
    agent_id: UUID | None
    deleted_agent_id: UUID | None
    headers: dict[str, str]


@dataclass(frozen=True)
class Seed:
    tag: str
    a: UserSeed
    b: UserSeed
    noagent: UserSeed
    a_apikey: str
    a_account_id: UUID
    b_account_id: UUID


async def _insert_principal(session: Any, *, kind: str, name: str) -> UUID:
    return (
        await session.execute(
            text(
                "INSERT INTO principal (kind, display_name) "
                "VALUES (:kind, :name) RETURNING id"
            ),
            {"kind": kind, "name": name},
        )
    ).scalar_one()


async def _insert_user(session: Any, tag: str, principal_id: UUID) -> UUID:
    return (
        await session.execute(
            text(
                "INSERT INTO user_account "
                "(principal_id, username, password_hash, display_name, status) "
                "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
            ),
            {"pid": principal_id, "username": tag, "tag": tag},
        )
    ).scalar_one()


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


async def _insert_account(
    session: Any, *, principal_id: UUID, name: str, cash: str
) -> UUID:
    return (
        await session.execute(
            text(
                "INSERT INTO capital_account "
                "(principal_id, name, initial_capital, cash, withdrawable_cash, source) "
                "VALUES (:pid, :name, :cash, :cash, :cash, 'personal') RETURNING id"
            ),
            {"pid": principal_id, "name": name, "cash": cash},
        )
    ).scalar_one()


async def _bind_account(
    session: Any, *, agent_id: UUID, account_id: UUID, owner: UUID
) -> None:
    await session.execute(
        text(
            "INSERT INTO agent_account_binding "
            "(agent_id, account_id, owner_user_id, is_default, source, created_by) "
            "VALUES (:aid, :acc, :owner, true, 'user', 'seca-test')"
        ),
        {"aid": agent_id, "acc": account_id, "owner": owner},
    )


async def _seed_user(session: Any, tag: str, *, with_agent: bool = True) -> UserSeed:
    principal_id = await _insert_principal(session, kind="user", name=tag)
    user_id = await _insert_user(session, tag, principal_id)
    agent_id = deleted_agent_id = None
    agent_principal_id = None
    if with_agent:
        agent_principal = await _insert_principal(
            session, kind="agent", name=f"{tag}-agent"
        )
        agent_principal_id = agent_principal
        agent_id = await _insert_agent(
            session,
            principal_id=agent_principal,
            name=f"{tag}-agent",
            namespace=f"agent.{tag}",
            owner=user_id,
        )
        deleted_principal = await _insert_principal(
            session, kind="agent", name=f"{tag}-deleted-agent"
        )
        deleted_agent_id = await _insert_agent(
            session,
            principal_id=deleted_principal,
            name=f"{tag}-deleted-agent",
            namespace=f"agent.{tag}-deleted",
            owner=user_id,
            deleted=True,
        )
    token, _ = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": tag},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return UserSeed(
        tag=tag,
        principal_id=principal_id,
        user_id=user_id,
        agent_principal_id=agent_principal_id,
        agent_id=agent_id,
        deleted_agent_id=deleted_agent_id,
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest_asyncio.fixture(scope="module", loop_scope=LOOP_SCOPE)
async def seed(api_client: AsyncClient) -> AsyncIterator[Seed]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库只表示本机无库
        pytest.skip(f"鉴权用例需要 backend/.env 的 DATABASE_URL：{exc}")

    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        a = await _seed_user(session, f"{tag}-a")
        b = await _seed_user(session, f"{tag}-b")
        noagent = await _seed_user(session, f"{tag}-c", with_agent=False)
        assert a.agent_id is not None and b.agent_id is not None
        a_account = await _insert_account(
            session, principal_id=a.principal_id, name=f"{tag}-a-account", cash="111111"
        )
        b_account = await _insert_account(
            session, principal_id=b.principal_id, name=f"{tag}-b-account", cash="222222"
        )
        await _bind_account(
            session, agent_id=a.agent_id, account_id=a_account, owner=a.user_id
        )
        await _bind_account(
            session, agent_id=b.agent_id, account_id=b_account, owner=b.user_id
        )
        # 自选/对话各造一条：验证「只看自己的」。
        await session.execute(
            text(
                "INSERT INTO watch_item (agent_id, code, name, source) "
                "VALUES (:aid, '000001', 'A自选', 'user')"
            ),
            {"aid": a.agent_id},
        )
        await session.execute(
            text(
                "INSERT INTO watch_item (agent_id, code, name, source) "
                "VALUES (:aid, '600000', 'B自选', 'user')"
            ),
            {"aid": b.agent_id},
        )
        await session.execute(
            text(
                "INSERT INTO chat_message (agent_id, role, content) "
                "VALUES (:aid, 'agent', 'a-own-message')"
            ),
            {"aid": a.agent_id},
        )
        await session.execute(
            text(
                "INSERT INTO chat_message (agent_id, role, content) "
                "VALUES (:aid, 'agent', 'b-secret-message')"
            ),
            {"aid": b.agent_id},
        )
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=a.agent_id, name=f"{tag}-a-key"
        )

    seeded = Seed(
        tag=tag,
        a=a,
        b=b,
        noagent=noagent,
        a_apikey=plain,
        a_account_id=a_account,
        b_account_id=b_account,
    )
    try:
        yield seeded
    finally:
        await _cleanup(seeded)


async def _cleanup(seeded: Seed) -> None:
    users = [seeded.a, seeded.b, seeded.noagent]
    agent_ids = [
        uid
        for user in users
        for uid in (user.agent_id, user.deleted_agent_id)
        if uid is not None
    ]
    principal_ids = [user.principal_id for user in users]
    async with session_scope() as session:
        agent_principals = (
            await session.execute(
                text("SELECT principal_id FROM agent WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": agent_ids},
            )
        ).scalars().all()
        principal_ids.extend(agent_principals)
        await session.execute(
            text("DELETE FROM pairing_code WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": principal_ids},
        )
        await session.execute(
            text("DELETE FROM chat_message WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM watch_item WHERE agent_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        account_ids = (
            await session.execute(
                text("SELECT id FROM capital_account WHERE principal_id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": principal_ids},
            )
        ).scalars().all()
        if account_ids:
            await session.execute(
                text("DELETE FROM agent_account_binding WHERE account_id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": account_ids},
            )
            # roll-t1 用例会给账户写 oms_roll（FK 指向 capital_account），先清子表。
            await session.execute(
                text("DELETE FROM oms_roll WHERE account_id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": account_ids},
            )
            await session.execute(
                text("DELETE FROM capital_account WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": account_ids},
            )
        await session.execute(
            text("DELETE FROM agent WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": agent_ids},
        )
        await session.execute(
            text("DELETE FROM user_account WHERE principal_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": principal_ids},
        )
        await session.execute(
            text("DELETE FROM principal WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": principal_ids},
        )
        await session.commit()


async def _new_owned_agent(
    *, owner_user_id: UUID, name: str, with_history: bool
) -> tuple[UUID, UUID]:
    """造一个归属指定用户的独立 agent，返回 `(agent_id, principal_id)`。

    `with_history=True` 插一条 chat_message：删除时走**软删**分支（保留历史），
    用来验证「软删是终态、旧配对码不能复活」。
    """
    async with session_scope() as session:
        principal_id = await _insert_principal(session, kind="agent", name=name)
        agent_id = await _insert_agent(
            session,
            principal_id=principal_id,
            name=name,
            namespace=f"agent.{name}",
            owner=owner_user_id,
        )
        if with_history:
            await session.execute(
                text(
                    "INSERT INTO chat_message (agent_id, role, content) "
                    "VALUES (:aid, 'agent', 'pairing-history')"
                ),
                {"aid": agent_id},
            )
        await session.commit()
    return agent_id, principal_id


async def _drop_test_agent(agent_id: UUID, principal_id: UUID) -> None:
    """按「子表 → 主表」清掉 `_new_owned_agent` 造的数据。"""
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM pairing_code WHERE agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = :pid"), {"pid": principal_id}
        )
        await session.execute(
            text("DELETE FROM chat_message WHERE agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(
            text("DELETE FROM watch_item WHERE agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(
            text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
        )
        await session.commit()


def _disable_dev_fallback(monkeypatch) -> None:
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    monkeypatch.setattr(settings, "arena_service_token", "")


def _prod_without_fallback(monkeypatch) -> None:
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", True)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    monkeypatch.setattr(settings, "arena_service_token", "")


#: VULN-01/02 报告点名的默认上下文/身份接口：匿名必须被拒。
ANONYMOUS_DENIED_ENDPOINTS: list[tuple[str, str, int]] = [
    ("GET", "/api/v1/agent/me", 401),
    ("GET", "/api/v1/chat/messages", 401),
    ("GET", "/api/v1/activity", 401),
    ("GET", "/api/v1/watchlist", 401),
    ("GET", "/api/v1/portfolio/account", 401),
    ("GET", "/api/v1/strategy/roles", 401),
    ("GET", "/api/v1/strategy/role-templates", 401),
    ("GET", "/api/v1/strategy/playbooks", 401),
    ("GET", "/api/v1/agents/{agent_id}/memory/files", 401),
    ("GET", "/api/v1/agents/{agent_id}/role-card", 401),
    ("GET", "/api/v1/agents/{agent_id}/outputs", 401),
    ("GET", "/api/v1/listener/status", 401),
    ("GET", "/api/v1/chat/acp-sessions", 401),
    ("GET", "/api/v1/wakes", 401),
    ("POST", "/api/v1/turns/batch-probe/cancel", 401),
    ("POST", "/api/v1/agents/{agent_id}/pairing-code", 403),
    ("POST", "/api/v1/agents/{agent_id}/apikeys", 403),
    ("GET", "/api/v1/system/schedule", 401),
    ("POST", "/api/v1/system/schedule/run", 401),
    ("POST", "/api/v1/system/pulse", 401),
    ("POST", "/api/v1/system/expire-plans", 401),
    ("POST", "/api/v1/trading/roll-t1", 401),
    ("GET", "/api/v1/risk/kill-switch", 401),
    ("GET", "/api/v1/risk/protection", 401),
]


@module_loop
@pytest.mark.parametrize(("method", "path", "status"), ANONYMOUS_DENIED_ENDPOINTS)
async def test_anonymous_denied_when_dev_fallback_off(
    api_client: AsyncClient, seed: Seed, monkeypatch, method: str, path: str, status: int
) -> None:
    _disable_dev_fallback(monkeypatch)
    monkeypatch.setattr(settings, "dev_principal_id", seed.a.agent_principal_id)
    url = path.format(agent_id=seed.a.agent_id)
    response = await api_client.request(method, url)
    assert response.status_code == status, response.text
    assert str(seed.a.agent_id) not in response.text


@module_loop
@pytest.mark.parametrize(("method", "path", "status"), ANONYMOUS_DENIED_ENDPOINTS)
async def test_anonymous_denied_in_prod_even_if_flag_on(
    api_client: AsyncClient, seed: Seed, monkeypatch, method: str, path: str, status: int
) -> None:
    """非 dev 环境即使误开 DEV_ANONYMOUS_FALLBACK 也不启用匿名兜底。"""
    _prod_without_fallback(monkeypatch)
    monkeypatch.setattr(settings, "dev_principal_id", seed.a.agent_principal_id)
    url = path.format(agent_id=seed.a.agent_id)
    response = await api_client.request(method, url)
    assert response.status_code == status, response.text
    assert str(seed.a.agent_id) not in response.text


# ------------------------------------------------ 用户 JWT：无 agent / 只看自己


NO_AGENT_404_ENDPOINTS: list[tuple[str, str]] = [
    ("GET", "/api/v1/agent/me"),
    ("GET", "/api/v1/chat/messages"),
    ("GET", "/api/v1/activity"),
    ("GET", "/api/v1/watchlist"),
    ("GET", "/api/v1/portfolio/account"),
    ("GET", "/api/v1/agents/{agent_id}/memory/files"),
    ("GET", "/api/v1/agents/{agent_id}/role-card"),
    ("GET", "/api/v1/agents/{agent_id}/outputs"),
    ("GET", "/api/v1/listener/status"),
    ("GET", "/api/v1/chat/acp-sessions"),
    ("GET", "/api/v1/wakes"),
    ("POST", "/api/v1/turns/batch-probe/cancel"),
]


@module_loop
@pytest.mark.parametrize(("method", "path"), NO_AGENT_404_ENDPOINTS)
async def test_user_without_agent_gets_404_not_default_context(
    api_client: AsyncClient, seed: Seed, monkeypatch, method: str, path: str
) -> None:
    """登录了但名下没有 agent：不得落到默认 agent / 别人 agent，一律 404。"""
    _disable_dev_fallback(monkeypatch)
    url = path.format(agent_id=seed.a.agent_id)
    response = await api_client.request(method, url, headers=seed.noagent.headers)
    assert response.status_code == 404, response.text


@module_loop
async def test_strategy_catalog_allows_login_user_without_agent(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    """`/strategy/*` 的产品口径：登录用户（即使没 agent）可读目录，匿名仍 401。"""
    _disable_dev_fallback(monkeypatch)
    for path in ("/api/v1/strategy/roles", "/api/v1/strategy/playbooks"):
        response = await api_client.get(path, headers=seed.noagent.headers)
        assert response.status_code == 200, response.text


@module_loop
async def test_user_jwt_only_sees_own_agent_data(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    _disable_dev_fallback(monkeypatch)
    a_id = seed.a.agent_id
    b_id = seed.b.agent_id
    assert a_id is not None and b_id is not None

    # agent/me 只回自己的 agent。
    me = await api_client.get("/api/v1/agent/me", headers=seed.a.headers)
    assert me.status_code == 200, me.text
    assert me.json()["data"]["agent_id"] == str(a_id)

    # 自选/对话只回自己的数据。
    watch = await api_client.get("/api/v1/watchlist", headers=seed.a.headers)
    assert watch.status_code == 200, watch.text
    codes = {item["code"] for item in watch.json()["data"]["fact"]["items"]}
    assert "000001" in codes and "600000" not in codes

    chat = await api_client.get("/api/v1/chat/messages", headers=seed.a.headers)
    assert chat.status_code == 200, chat.text
    contents = {item["content"] for item in chat.json()["data"]["fact"]["items"]}
    assert "a-own-message" in contents
    assert "b-secret-message" not in contents

    # 账户只解析自己绑定的那个，不落到别人的账户。
    account = await api_client.get("/api/v1/portfolio/account", headers=seed.a.headers)
    assert account.status_code == 200, account.text
    fact = account.json()["data"]["fact"]
    assert fact["account_id"] == str(seed.a_account_id)
    assert str(seed.b_account_id) != fact["account_id"]
    assert fact["cash"].startswith("111111")

    # 唤醒队列只能查自己的；显式查 B 的队列 404。
    wakes = await api_client.get("/api/v1/wakes", headers=seed.a.headers)
    assert wakes.status_code == 200, wakes.text
    other_wakes = await api_client.get(
        f"/api/v1/wakes?agent_id={b_id}", headers=seed.a.headers
    )
    assert other_wakes.status_code == 404, other_wakes.text

    # 路径 agent_id 越权：memory / outputs 一律 404（不泄露存在性）。
    for path in (
        f"/api/v1/agents/{b_id}/memory/files",
        f"/api/v1/agents/{b_id}/outputs",
    ):
        response = await api_client.get(path, headers=seed.a.headers)
        assert response.status_code == 404, response.text
    for path in (
        f"/api/v1/agents/{a_id}/memory/files",
        f"/api/v1/agents/{a_id}/outputs",
    ):
        response = await api_client.get(path, headers=seed.a.headers)
        assert response.status_code == 200, response.text

    # JWT 显式选他人 agent 也不能把身份切过去。
    picked = await api_client.get(
        "/api/v1/agent/me",
        headers={**seed.a.headers, "X-Arena-Agent": str(b_id)},
    )
    assert picked.status_code == 404, picked.text


@module_loop
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/activity"),
        ("GET", "/api/v1/listener/status"),
        ("GET", "/api/v1/chat/acp-sessions"),
        ("GET", "/api/v1/wakes"),
        ("POST", "/api/v1/turns/batch-probe/cancel"),
    ],
)
async def test_user_jwt_with_own_agent_can_read_default_context_endpoints(
    api_client: AsyncClient, seed: Seed, monkeypatch, method: str, path: str
) -> None:
    _disable_dev_fallback(monkeypatch)
    response = await api_client.request(method, path, headers=seed.a.headers)
    assert response.status_code == 200, response.text


@module_loop
async def test_agent_apikey_cannot_read_other_agent_paths(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    _disable_dev_fallback(monkeypatch)
    headers = {"Authorization": f"Bearer {seed.a_apikey}"}
    b_id = seed.b.agent_id
    assert b_id is not None
    for path in (
        f"/api/v1/agents/{b_id}/memory/files",
        f"/api/v1/agents/{b_id}/outputs",
    ):
        response = await api_client.get(path, headers=headers)
        assert response.status_code == 404, response.text
    me = await api_client.get("/api/v1/agent/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["data"]["agent_id"] == str(seed.a.agent_id)


# --------------------------------------------------------------- VULN-12 配对码


@module_loop
async def test_anonymous_cannot_issue_pairing_code(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    _disable_dev_fallback(monkeypatch)
    a_id = seed.a.agent_id
    assert a_id is not None
    owner_channel = await api_client.post(f"/api/v1/agents/{a_id}/pairing-code")
    assert owner_channel.status_code == 403, owner_channel.text
    user_channel = await api_client.post(f"/api/v1/my/agents/{a_id}/pairing-code")
    assert user_channel.status_code == 401, user_channel.text


@module_loop
async def test_user_can_only_issue_pairing_code_for_own_live_agent(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    _disable_dev_fallback(monkeypatch)
    a_id = seed.a.agent_id
    b_id = seed.b.agent_id
    deleted_id = seed.a.deleted_agent_id
    assert a_id is not None and b_id is not None and deleted_id is not None

    own = await api_client.post(
        f"/api/v1/my/agents/{a_id}/pairing-code", headers=seed.a.headers
    )
    assert own.status_code == 200, own.text
    assert own.json()["data"]["code"].startswith("pair_")

    other = await api_client.post(
        f"/api/v1/my/agents/{b_id}/pairing-code", headers=seed.a.headers
    )
    assert other.status_code == 404, other.text

    deleted = await api_client.post(
        f"/api/v1/my/agents/{deleted_id}/pairing-code", headers=seed.a.headers
    )
    assert deleted.status_code == 404, deleted.text


@module_loop
async def test_owner_key_can_issue_pairing_code(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    owner_key = "z" * 32
    monkeypatch.setattr(settings, "zt_owner_key", owner_key)
    a_id = seed.a.agent_id
    assert a_id is not None
    response = await api_client.post(
        f"/api/v1/agents/{a_id}/pairing-code",
        headers={"X-ZT-Key": owner_key},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["code"].startswith("pair_")


@module_loop
async def test_pairing_exchange_is_one_time_and_rejects_invalid_or_expired(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    owner_key = "z" * 32
    monkeypatch.setattr(settings, "zt_owner_key", owner_key)
    a_id = seed.a.agent_id
    assert a_id is not None
    headers = {"X-ZT-Key": owner_key}

    issued = await api_client.post(
        f"/api/v1/agents/{a_id}/pairing-code", headers=headers
    )
    assert issued.status_code == 200, issued.text
    code = issued.json()["data"]["code"]

    exchanged = await api_client.post("/api/v1/pairing/exchange", json={"code": code})
    assert exchanged.status_code == 200, exchanged.text
    assert exchanged.json()["data"]["apikey"].startswith("zt_")
    key_id = str(exchanged.json()["data"]["key_id"])
    async with session_scope() as session:
        audited = (
            await session.execute(
                text(
                    "SELECT count(*) FROM audit_log "
                    "WHERE action = 'agent.apikey.exchange' AND subject_id = :sid"
                ),
                {"sid": key_id},
            )
        ).scalar_one()
    assert audited == 1

    reused = await api_client.post("/api/v1/pairing/exchange", json={"code": code})
    assert reused.status_code == 403, reused.text

    invalid = await api_client.post(
        "/api/v1/pairing/exchange", json={"code": "pair_not-a-real-code"}
    )
    assert invalid.status_code == 404, invalid.text

    expiring = await api_client.post(
        f"/api/v1/agents/{a_id}/pairing-code?ttl_hours=1", headers=headers
    )
    assert expiring.status_code == 200, expiring.text
    expired_code = expiring.json()["data"]["code"]
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE pairing_code SET expires_at = now() - interval '1 hour' "
                "WHERE code_hash = :h"
            ),
            {"h": hash_secret(expired_code)},
        )
        await session.commit()
    expired = await api_client.post(
        "/api/v1/pairing/exchange", json={"code": expired_code}
    )
    assert expired.status_code == 403, expired.text


@module_loop
async def test_pairing_exchange_concurrent_only_one_wins(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    """并发兑换：6 路同时抢一条码，恰好 1 路成功，其余显式 403；只发一把 key。

    修的是 TOCTOU：「查 used_at → 建 key → 置 used_at」三步不是原子的，6 路都能过检查。
    现在第二路的 `UPDATE ... WHERE used_at IS NULL` 拿不到行，必须明确拒绝。
    """
    _disable_dev_fallback(monkeypatch)
    owner_key = "z" * 32
    monkeypatch.setattr(settings, "zt_owner_key", owner_key)
    tag = f"{PREFIX}race-{uuid.uuid4().hex[:10]}"
    agent_id, principal_id = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=tag, with_history=False
    )
    try:
        issued = await api_client.post(
            f"/api/v1/agents/{agent_id}/pairing-code",
            headers={"X-ZT-Key": owner_key},
        )
        assert issued.status_code == 200, issued.text
        code = issued.json()["data"]["code"]

        responses = await asyncio.gather(
            *[
                api_client.post("/api/v1/pairing/exchange", json={"code": code})
                for _ in range(6)
            ]
        )
        statuses = sorted(r.status_code for r in responses)
        assert statuses == [200, 403, 403, 403, 403, 403], [
            (r.status_code, r.text) for r in responses
        ]
        for rejected in (r for r in responses if r.status_code == 403):
            assert "已使用" in rejected.json()["message"], rejected.text

        winner = next(r for r in responses if r.status_code == 200)
        apikey = winner.json()["data"]["apikey"]
        assert apikey.startswith("zt_")
        # 正常链路不回退：赢家拿到的 key 能直接用。
        me = await api_client.get(
            "/api/v1/agent/me", headers={"Authorization": f"Bearer {apikey}"}
        )
        assert me.status_code == 200, me.text
        assert me.json()["data"]["agent_id"] == str(agent_id)

        async with session_scope() as session:
            used_at = (
                await session.execute(
                    text("SELECT used_at FROM pairing_code WHERE code_hash = :h"),
                    {"h": hash_secret(code)},
                )
            ).scalar_one()
            key_count = (
                await session.execute(
                    text("SELECT count(*) FROM apikey WHERE principal_id = :pid"),
                    {"pid": principal_id},
                )
            ).scalar_one()
        assert used_at is not None, "兑换成功后 used_at 必须落库，不能只在内存里"
        assert key_count == 1, f"并发兑换泄出多把 apikey：{key_count}"
    finally:
        await _drop_test_agent(agent_id, principal_id)


@module_loop
async def test_soft_deleted_agent_rejects_pairing_and_delete_invalidates_old_code(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    """软删是终态：不能再签码；删除时未兑换的旧码一并作废，不能把 agent 换回来。"""
    _disable_dev_fallback(monkeypatch)
    tag = f"{PREFIX}soft-{uuid.uuid4().hex[:10]}"
    agent_id, principal_id = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=tag, with_history=True
    )
    try:
        issued = await api_client.post(
            f"/api/v1/my/agents/{agent_id}/pairing-code", headers=seed.a.headers
        )
        assert issued.status_code == 200, issued.text
        old_code = issued.json()["data"]["code"]

        deleted = await api_client.delete(
            f"/api/v1/my/agents/{agent_id}", headers=seed.a.headers
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"]["mode"] == "soft"

        reissue = await api_client.post(
            f"/api/v1/my/agents/{agent_id}/pairing-code", headers=seed.a.headers
        )
        assert reissue.status_code == 404, reissue.text

        exchange = await api_client.post(
            "/api/v1/pairing/exchange", json={"code": old_code}
        )
        # 删除时运行时清理会连 pairing_code 行一起删（`purge_runtime`），显式作废是
        # 防御性双保险。两条路都算「旧码已失效」，但绝不能 200。
        assert exchange.status_code in {403, 404}, exchange.text
        if exchange.status_code == 403:
            assert "已使用" in exchange.json()["message"], exchange.text
        else:
            assert "无效" in exchange.json()["message"], exchange.text

        async with session_scope() as session:
            row = (
                await session.execute(
                    text("SELECT used_at FROM pairing_code WHERE code_hash = :h"),
                    {"h": hash_secret(old_code)},
                )
            ).first()
        # 行还在就必须已作废（used_at 非空）；行被 purge 删掉同样不可再兑换。
        assert row is None or row[0] is not None, "配对码行仍在但未作废"
    finally:
        await _drop_test_agent(agent_id, principal_id)


# ------------------------------------------------------- 删除 vs 签发凭据（并发）


class _PausingKeyRepo(SqlIdentityRepository):
    """在「新建 apikey 之后、提交之前」暂停，复现删除的吊销/清理读不到这把新 key 的窗口。"""

    def __init__(
        self,
        session: Any,
        *,
        key_created: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._key_created = key_created
        self._release = release

    async def create_api_key(self, **kwargs: Any):
        key = await super().create_api_key(**kwargs)
        self._key_created.set()
        await self._release.wait()
        return key


@module_loop
async def test_delete_vs_owner_issue_key_race_never_leaves_usable_key(
    seed: Seed, monkeypatch
) -> None:
    """删除 vs owner 发 key：删除提交后不能留下任何能 `Authenticate` 的 key。

    交错点：发 key 已建好（未提交）；删除此时读吊销清单与 `purge_runtime` 的
    `DELETE apikey` 都看不到未提交的插入，删除先提交，之后新 key 才落库——旧实现
    会留下「软删 agent 名下 active key」。`IssueApiKey` 与删除的 agent 行锁把它
    串行化：删除必须等发 key 提交，之后的吊销清单与清理必然包含这把 key。
    """
    _disable_dev_fallback(monkeypatch)
    tag = f"{PREFIX}race-key-{uuid.uuid4().hex[:10]}"
    agent_id, principal_id = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=tag, with_history=True
    )
    key_created = asyncio.Event()
    release = asyncio.Event()
    try:
        async def _issue():
            async with session_scope() as session:
                repo = _PausingKeyRepo(session, key_created=key_created, release=release)
                return await IssueApiKey(repo).execute(agent_id=agent_id)

        async def _delete():
            async with session_scope() as session:
                return await DeleteAgent(
                    SqlIdentityRepository(session), SqlAgentPurge(session)
                ).execute(agent_id=agent_id)

        issue_task = asyncio.create_task(_issue())
        waiter = asyncio.create_task(key_created.wait())
        done, _ = await asyncio.wait(
            {waiter, issue_task}, timeout=10, return_when=asyncio.FIRST_COMPLETED
        )
        waiter.cancel()
        if issue_task in done:
            await issue_task  # 提前失败时把真实异常抛出来，别变成超时
        assert key_created.is_set(), "发 key 没有走到建 key"

        delete_task = asyncio.create_task(_delete())
        # 删除卡在 agent 行锁上：旧实现会在这里把删除跑完（吊销清单看不到未提交 key）。
        await asyncio.sleep(0.3)
        assert not delete_task.done(), "删除没有被发 key 持有的 agent 行锁串行化"

        release.set()
        plain_key, _key = await asyncio.wait_for(issue_task, timeout=10)
        result = await asyncio.wait_for(delete_task, timeout=10)
        assert result.mode == "soft"

        async with session_scope() as session:
            deleted_at = (
                await session.execute(
                    text("SELECT deleted_at FROM agent WHERE id = :aid"),
                    {"aid": agent_id},
                )
            ).scalar_one()
            active_keys = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM apikey "
                        "WHERE principal_id = :pid AND status = 'active'"
                    ),
                    {"pid": principal_id},
                )
            ).scalar_one()
        assert deleted_at is not None
        assert active_keys == 0, "删除提交后仍有 active key，发 key/删除没有串行化"

        # 兜底一层：即使有残留 key 行，软删 agent 也不能再认证。
        async with session_scope() as session:
            assert await Authenticate(SqlIdentityRepository(session)).execute(plain_key) is None
    finally:
        release.set()
        await _drop_test_agent(agent_id, principal_id)


@module_loop
async def test_delete_vs_exchange_race_never_leaves_usable_key(
    seed: Seed, monkeypatch
) -> None:
    """删除与配对码兑换交错：删除提交后不能留下任何能 `Authenticate` 的 key。

    兑换在同事务里先占码再建 key；删除必须先在 agent 行锁上排队，不能靠「兑换占码
    行锁恰好挡住 invalidate」这种隐性顺序。即使有残留，`Authenticate` 也拒绝
    `deleted_at` 非空的 agent。
    """
    _disable_dev_fallback(monkeypatch)
    tag = f"{PREFIX}race-del-{uuid.uuid4().hex[:10]}"
    agent_id, principal_id = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=tag, with_history=True
    )
    key_created = asyncio.Event()
    release = asyncio.Event()
    try:
        async with session_scope() as session:
            code, _pairing = await IssuePairingCode(SqlIdentityRepository(session)).execute(
                agent_id=agent_id
            )

        async def _exchange():
            async with session_scope() as session:
                repo = _PausingKeyRepo(
                    session, key_created=key_created, release=release
                )
                return await ExchangePairingCode(repo).execute(code=code)

        async def _delete():
            async with session_scope() as session:
                return await DeleteAgent(
                    SqlIdentityRepository(session), SqlAgentPurge(session)
                ).execute(agent_id=agent_id)

        exchange_task = asyncio.create_task(_exchange())
        waiter = asyncio.create_task(key_created.wait())
        done, _ = await asyncio.wait(
            {waiter, exchange_task}, timeout=10, return_when=asyncio.FIRST_COMPLETED
        )
        waiter.cancel()
        if exchange_task in done:
            await exchange_task  # 提前失败时把真实异常抛出来，别变成超时
        assert key_created.is_set(), "兑换没有走到建 key"

        delete_task = asyncio.create_task(_delete())
        # 删除必须卡在 agent 行锁上，不能先吊销完再放兑换提交。
        await asyncio.sleep(0.2)
        assert not delete_task.done(), "删除没有被兑换的 agent 行锁串行化"

        release.set()
        plain_key, _key, _agent = await asyncio.wait_for(exchange_task, timeout=10)
        result = await asyncio.wait_for(delete_task, timeout=10)
        assert result.mode == "soft"

        async with session_scope() as session:
            deleted_at = (
                await session.execute(
                    text("SELECT deleted_at FROM agent WHERE id = :aid"),
                    {"aid": agent_id},
                )
            ).scalar_one()
            active_keys = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM apikey "
                        "WHERE principal_id = :pid AND status = 'active'"
                    ),
                    {"pid": principal_id},
                )
            ).scalar_one()
        assert deleted_at is not None
        assert active_keys == 0, "删除提交后仍有 active key，兑换/吊销没有串行化"

        # 兜底一层：即使有残留 key 行，软删 agent 也不能再认证。
        async with session_scope() as session:
            assert await Authenticate(SqlIdentityRepository(session)).execute(plain_key) is None
    finally:
        release.set()
        await _drop_test_agent(agent_id, principal_id)


@module_loop
async def test_terminal_agents_reject_credentials_and_issuance(seed: Seed) -> None:
    """终态口径（与 #344 的 `agent_access_block_reason` 合并形态一致）：

    - 软删（`deleted_at` + `status=disabled` 同时置位）：`Authenticate` 抛 401 `agent.deleted`
      ——**deleted 优先**，同时命中时错误码必须稳定，不能飘成 `agent.disabled`；
    - 仅停用（`status=disabled`、`deleted_at` 为空）：`Authenticate` 抛 401 `agent.disabled`；
    - 签发路径统一走 `_ensure_agent_can_issue_credential`：软删 404 `agent.not_owned`、
      停用 409 `agent.disabled`（owner 发 key、签配对码、配对码兑换三处同一口径）；
    - `paused` 不在闸内：暂停只停唤醒，key 照常可用。
    """
    tag = f"{PREFIX}terminal-{uuid.uuid4().hex[:10]}"
    agent_id, principal_id = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=tag, with_history=False
    )
    paused_id, paused_principal = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=f"{tag}-p", with_history=False
    )
    try:
        async with session_scope() as session:
            old_plain, _old_key = await IssueApiKey(SqlIdentityRepository(session)).execute(
                agent_id=agent_id
            )
        # 暂停只停唤醒：同一把 key 照常认证（对照 paused 不在闸内）。
        async with session_scope() as session:
            await SqlIdentityRepository(session).set_agent_status(paused_id, "paused")
            await session.commit()
        async with session_scope() as session:
            paused_plain, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(
                agent_id=paused_id
            )
        async with session_scope() as session:
            identity = await Authenticate(SqlIdentityRepository(session)).execute(paused_plain)
            assert identity is not None and str(identity.agent.id) == str(paused_id)

        # 仅停用（deleted_at 为空）：401 agent.disabled，签发 409。
        async with session_scope() as session:
            await SqlIdentityRepository(session).set_agent_status(agent_id, "disabled")
            await session.commit()
        async with session_scope() as session:
            with pytest.raises(Unauthorized) as disabled_auth:
                await Authenticate(SqlIdentityRepository(session)).execute(old_plain)
            assert disabled_auth.value.code == "agent.disabled"
        async with session_scope() as session:
            with pytest.raises(Conflict) as disabled_issue:
                await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=agent_id)
            assert disabled_issue.value.code == "agent.disabled"
        async with session_scope() as session:
            with pytest.raises(Conflict) as disabled_pairing:
                await IssuePairingCode(SqlIdentityRepository(session)).execute(
                    agent_id=agent_id
                )
            assert disabled_pairing.value.code == "agent.disabled"

        # 软删（status 也是 disabled）：deleted 优先，认证 401 agent.deleted、签发 404。
        async with session_scope() as session:
            await SqlIdentityRepository(session).mark_agent_deleted(agent_id, now_utc())
            await session.commit()
        async with session_scope() as session:
            with pytest.raises(Unauthorized) as deleted_auth:
                await Authenticate(SqlIdentityRepository(session)).execute(old_plain)
            assert deleted_auth.value.code == "agent.deleted"
        async with session_scope() as session:
            with pytest.raises(NotFound) as deleted_issue:
                await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=agent_id)
            assert deleted_issue.value.code == "agent.not_owned"
        async with session_scope() as session:
            with pytest.raises(NotFound) as deleted_pairing:
                await IssuePairingCode(SqlIdentityRepository(session)).execute(
                    agent_id=agent_id
                )
            assert deleted_pairing.value.code == "agent.not_owned"
    finally:
        await _drop_test_agent(agent_id, principal_id)
        await _drop_test_agent(paused_id, paused_principal)


# ------------------------------------------------------- HTTP 入口的软删守卫


@module_loop
async def test_http_guard_rejects_soft_deleted_agent_key_and_issuance(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    """真实 app + 真库：软删守卫在 HTTP 入口也必须独立咬住。

    覆盖两个入口、三条断言，且对「去掉 `deleted_at` 判断」变异敏感：

    1. `GET /agent/me`（Authenticate）：软删后残留 active key 必须 401 `agent.deleted`；
    2. 同上，但 agent 只置 `deleted_at`、`status` 仍 `active`——证明拦住它的是 deleted
       判断本身，不是 `status=disabled` 兜底；
    3. `POST /agents/{id}/apikeys`（IssueApiKey，owner 通道）：软删后 404
       `agent.not_owned`，且不新增 key 行。
    """
    _disable_dev_fallback(monkeypatch)
    owner_key = "y" * 32
    monkeypatch.setattr(settings, "zt_owner_key", owner_key)
    tag = f"{PREFIX}http-guard-{uuid.uuid4().hex[:10]}"
    agent_id, principal_id = await _new_owned_agent(
        owner_user_id=seed.a.user_id, name=tag, with_history=False
    )
    try:
        async with session_scope() as session:
            plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
                agent_id=agent_id
            )
        # ① 删除提交后的自然终态（deleted_at + status=disabled），残留 active key 仍在。
        async with session_scope() as session:
            await SqlIdentityRepository(session).mark_agent_deleted(agent_id, now_utc())
            await session.commit()

        me = await api_client.get(
            "/api/v1/agent/me", headers={"Authorization": f"Bearer {plain}"}
        )
        assert me.status_code == 401, me.text
        assert me.json()["data"]["code"] == "agent.deleted", me.text

        # ② deleted-only：status 改回 active，只有 deleted_at 挡路。
        async with session_scope() as session:
            await session.execute(
                text("UPDATE agent SET status = 'active' WHERE id = :aid"),
                {"aid": agent_id},
            )
            await session.commit()
        me_deleted_only = await api_client.get(
            "/api/v1/agent/me", headers={"Authorization": f"Bearer {plain}"}
        )
        assert me_deleted_only.status_code == 401, me_deleted_only.text
        assert me_deleted_only.json()["data"]["code"] == "agent.deleted", me_deleted_only.text

        # ③ owner 签发入口同样拒绝；不能给软删 agent 续新 key。
        issued = await api_client.post(
            f"/api/v1/agents/{agent_id}/apikeys",
            headers={"X-ZT-Key": owner_key},
            json={"name": "residual"},
        )
        assert issued.status_code == 404, issued.text
        assert issued.json()["data"]["code"] == "agent.not_owned", issued.text
        async with session_scope() as session:
            key_count = (
                await session.execute(
                    text("SELECT count(*) FROM apikey WHERE principal_id = :pid"),
                    {"pid": principal_id},
                )
            ).scalar_one()
        assert key_count == 1, f"软删后仍签发了新 key：{key_count}"
    finally:
        await _drop_test_agent(agent_id, principal_id)


# ------------------------------------------------------- 运维接口（system / risk）


OPS_ENDPOINTS: list[tuple[str, str]] = [
    ("GET", "/api/v1/system/schedule"),
    ("POST", "/api/v1/system/schedule/run"),
    ("POST", "/api/v1/system/pulse"),
    ("POST", "/api/v1/system/expire-plans"),
    ("POST", "/api/v1/trading/roll-t1"),
]


@module_loop
@pytest.mark.parametrize(("method", "path"), OPS_ENDPOINTS)
async def test_ops_endpoints_owner_or_service_only(
    api_client: AsyncClient, seed: Seed, monkeypatch, method: str, path: str
) -> None:
    """运维接口：匿名 401、agent apikey 403、owner key / 服务 token 可用。"""
    _disable_dev_fallback(monkeypatch)

    anon = await api_client.request(method, path)
    assert anon.status_code == 401, anon.text

    agent_key = await api_client.request(
        method, path, headers={"Authorization": f"Bearer {seed.a_apikey}"}
    )
    assert agent_key.status_code == 403, agent_key.text

    owner_key = "z" * 32
    monkeypatch.setattr(settings, "zt_owner_key", owner_key)
    by_owner = await api_client.request(method, path, headers={"X-ZT-Key": owner_key})
    assert by_owner.status_code == 200, by_owner.text


@module_loop
async def test_ops_endpoints_accept_service_token(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    _disable_dev_fallback(monkeypatch)
    token = "s" * 32
    monkeypatch.setattr(settings, "arena_service_token", token)
    response = await api_client.get(
        "/api/v1/system/schedule", headers={"X-Arena-Service-Token": token}
    )
    assert response.status_code == 200, response.text


@module_loop
@pytest.mark.parametrize(
    "path", ["/api/v1/risk/kill-switch", "/api/v1/risk/protection"]
)
async def test_risk_reads_require_agent_identity(
    api_client: AsyncClient, seed: Seed, monkeypatch, path: str
) -> None:
    _disable_dev_fallback(monkeypatch)
    anon = await api_client.get(path)
    assert anon.status_code == 401, anon.text
    agent = await api_client.get(
        path, headers={"Authorization": f"Bearer {seed.a_apikey}"}
    )
    assert agent.status_code == 200, agent.text


@module_loop
async def test_dev_fallback_flag_on_keeps_local_convenience(
    api_client: AsyncClient, seed: Seed, monkeypatch
) -> None:
    """本地显式 opt-in 仍可用：匿名拿到默认 agent，owner 通道可自助签 apikey。"""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", True)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    monkeypatch.setattr(settings, "dev_principal_id", seed.a.agent_principal_id)

    me = await api_client.get("/api/v1/agent/me")
    assert me.status_code == 200, me.text
    assert me.json()["data"]["agent_id"] == str(seed.a.agent_id)

    a_id = seed.a.agent_id
    assert a_id is not None
    issued = await api_client.post(
        f"/api/v1/agents/{a_id}/apikeys", json={"name": "seca-dev"}
    )
    assert issued.status_code == 200, issued.text
    assert issued.json()["data"]["apikey"].startswith("zt_")
