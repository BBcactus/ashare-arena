"""item 132 的三条链路：apikey 读本金 / whoami 带打法 / 总仓 PATCH（含审计）。

真库 + 真 app（`conftest.api_client` 同口径）。为什么必须真库：

1. **资金 MCP 401/403**：agent 拿自己的 apikey 调 `/api/v1/my/capital` 走的是
   `require_user`（只认 JWT），被 403 拦下——agent 连自己有多少钱都读不到。修法是新增
   `GET /api/v1/agent/capital`（`AgentIdentityDep`），把 agent principal 映射回 owner
   用户 principal 再读池。这条只有走完「apikey → 鉴权 → 用例 → repository」才看得见，
   假 repository 测不出来。item 236 D1 起这个 403 的错误码是 `auth.forbidden`
   （没权限），不再是 `auth.token_invalid`（凭证坏了）。
2. **whoami 打法字段**：`/agent/me` 以前只回 `playbook_id`（整数），agent 得再调
   `playbook_list` 反查名字。现在回 `playbook` / `additional_playbooks`（带 key 与名字），
   且**只给查看者可见的**。
3. **总仓上限**：`max_gross_pct` 一直在 mandate 里但控制台没有编辑入口；补了入口之后
   PATCH 要能收、越界 422、单票 > 总仓 422、合法值落库并进审计。

用例自带临时数据（临时 principal / agent / 打法），teardown 全清，不碰种子数据。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, text

from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


class Fixture(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    apikey: str
    playbook_id: int
    user_headers: dict[str, str]


async def _create_agent_with_playbook() -> Fixture:
    """造一个「有 owner、绑了一个私有打法」的临时 agent，返回两种凭证。"""
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"item132-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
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
        owner_user_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO user_account "
                        "(principal_id, username, password_hash, display_name, status) "
                        "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                    ),
                    {"pid": owner_principal_id, "username": tag, "tag": tag},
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
                    {"tag": tag},
                )
            ).scalar_one()
        )
        agent_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                        "owner_user_id, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') "
                        "RETURNING id"
                    ),
                    {
                        "pid": agent_principal_id,
                        "name": tag,
                        "ns": f"agent.{tag}",
                        "owner": owner_user_id,
                    },
                )
            ).scalar_one()
        )
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        playbook_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO playbook (key, name, template, source, user_id, visibility) "
                        "VALUES (:key, :name, '{}'::jsonb, 'user', :uid, 'private') "
                        "RETURNING id"
                    ),
                    {"key": f"pb-{tag}", "name": f"打法-{tag}", "uid": str(owner_user_id)},
                )
            ).scalar_one()
        )
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        assert agent is not None
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=f"item132-{tag}", ttl_days=1
        )
        await session.commit()

    token, _expires = encode_token(
        subject=owner_principal_id,
        claims={"uid": str(owner_user_id), "name": tag},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return Fixture(
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        apikey=plain,
        playbook_id=playbook_id,
        user_headers={"Authorization": f"Bearer {token}"},
    )


async def _drop(fixture: Fixture) -> None:
    """按外键反向清干净：apikey → agent → wake_policy → playbook → user_account → principal。"""
    async with session_scope() as session:
        for sql, params in [
            (
                "DELETE FROM apikey WHERE principal_id = :pid",
                {"pid": fixture.agent_principal_id},
            ),
            ("DELETE FROM wake_policy WHERE agent_id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM agent WHERE id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM playbook WHERE id = :pid", {"pid": fixture.playbook_id}),
            (
                "DELETE FROM user_capital WHERE principal_id = :opid",
                {"opid": fixture.owner_principal_id},
            ),
            ("DELETE FROM user_account WHERE id = :uid", {"uid": fixture.owner_user_id}),
            (
                "DELETE FROM principal WHERE id IN (:apid, :opid)",
                {
                    "apid": fixture.agent_principal_id,
                    "opid": fixture.owner_principal_id,
                },
            ),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def fixture(api_client: AsyncClient) -> AsyncIterator[Fixture]:
    created = await _create_agent_with_playbook()
    try:
        yield created
    finally:
        await _drop(created)


def _key_headers(fixture: Fixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {fixture.apikey}"}


# --------------------------------------------------------- 1. apikey 读自己的本金


async def test_apikey_reads_own_capital(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """apikey 身份能读到「我的本金」：200 + 映射到 owner 用户 principal。"""
    response = await api_client.get(
        "/api/v1/agent/capital", headers=_key_headers(fixture)
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["agent_id"] == str(fixture.agent_id)
    # 资金池按**用户** principal 记账，不是 agent principal
    assert data["principal_id"] == str(fixture.owner_principal_id)
    assert data["accounts"]["limit"] == 5
    # 还没分配过本金：回 has_pool=false + 0 值，而不是静默建一个 100 万的池
    assert data["has_pool"] is False
    assert data["total_capital"] == 0.0
    assert data["available_capital"] == 0.0


async def test_apikey_sees_owner_pool_after_allocation(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """owner 分配过本金后，agent 用同一个 apikey 读到的是**同一份**池子。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO user_capital (principal_id, total_capital, available_capital) "
                "VALUES (:pid, 500000, 500000)"
            ),
            {"pid": fixture.owner_principal_id},
        )
        await session.commit()
    try:
        response = await api_client.get(
            "/api/v1/agent/capital", headers=_key_headers(fixture)
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["has_pool"] is True
        assert data["total_capital"] == 500_000.0
        assert data["allocated_capital"] == 0.0
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM user_capital WHERE principal_id = :pid"),
                {"pid": fixture.owner_principal_id},
            )
            await session.commit()


async def test_capital_writes_stay_owner_only(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """挪本金/开户仍是 owner 的活：apikey 打 `/my/*` 被拦（不 500，也不会静默成功）。

    item 132 第 2 条的现状就钉在这里：**开户没有 agent 入口不是 bug 是口径**——
    本金属于用户，agent 只是执行身份。账户要 owner 在 `/capital` 或管理员在
    `/admin/accounts` 开。

    item 236 D1：拦下来的错误码必须是 `auth.forbidden`（「该 agent 没有用户通道
    权限」），**不能**是 `auth.token_invalid`——apikey 是有效的，报「登录凭证无效」
    会把 agent/owner 引去重签 key 或重新登录。
    """
    for path, body in [
        ("/api/v1/my/accounts", {"name": "probe", "amount": "1000"}),
        ("/api/v1/my/accounts/1/allocate", {"amount": "1000"}),
        ("/api/v1/my/accounts/1/withdraw", {"amount": "1000"}),
    ]:
        response = await api_client.post(
            path, headers=_key_headers(fixture), json=body
        )
        assert response.status_code == 403, f"{path} -> {response.text}"
        payload = response.json()
        assert payload["data"]["code"] == "auth.forbidden", f"{path} -> {payload}"
        assert "没有用户通道权限" in payload["message"], payload


# --------------------------------------------------------- 2. whoami 带打法字段


async def test_whoami_returns_playbook_key_and_name(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """`/agent/me` 回主打法的 id + key + 名字，附加打法列表同口径（item 132）。"""
    patch = await api_client.patch(
        f"/api/v1/my/agents/{fixture.agent_id}",
        headers=fixture.user_headers,
        json={"playbook_id": fixture.playbook_id, "additional_playbook_ids": []},
    )
    assert patch.status_code == 200, patch.text

    response = await api_client.get(
        "/api/v1/agent/me", headers=_key_headers(fixture)
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["playbook_id"] == fixture.playbook_id
    # 老键（只有 id）与富化后的键同时存在，老客户端不受影响
    assert data["additional_playbook_ids"] == []
    assert data["additional_playbooks"] == []
    playbook = data["playbook"]
    assert playbook["id"] == fixture.playbook_id
    assert playbook["key"].startswith("pb-item132-")
    assert playbook["name"].startswith("打法-item132-")


async def test_whoami_playbook_is_null_when_unset(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """没指定打法时 `playbook` 是 null（不是空对象），agent 能直接判空。"""
    response = await api_client.get(
        "/api/v1/agent/me", headers=_key_headers(fixture)
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["playbook_id"] is None
    assert data["playbook"] is None


# --------------------------------------------------------- 3. 总仓 PATCH


async def test_patch_max_gross_pct_writes_and_audits(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """合法值写入 + 回读一致 + 审计里留下 before/after（限权字段要能追到人）。"""
    response = await api_client.patch(
        f"/api/v1/my/agents/{fixture.agent_id}",
        headers=fixture.user_headers,
        json={"max_gross_pct": 0.35},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["mandate"]["max_gross_pct"] == 0.35

    # 回读：详情接口读的是同一条 mandate
    detail = await api_client.get(
        f"/api/v1/my/agents/{fixture.agent_id}", headers=fixture.user_headers
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["mandate"]["max_gross_pct"] == 0.35

    async with session_scope() as session:
        row = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "my.agent.update",
                    AuditLog.subject_id == str(fixture.agent_id),
                )
                .order_by(AuditLog.id.desc())
            )
        ).scalars().first()
    assert row is not None
    assert row.detail["mandate"]["max_gross_pct"]["after"] == 0.35


@pytest.mark.parametrize("value", [0, -0.1, 1.5, 100])
async def test_patch_max_gross_pct_out_of_range_is_422(
    api_client: AsyncClient, fixture: Fixture, value: float
) -> None:
    """比例口径 (0, 1]：0 / 负数 / 超过 1 一律 422（不是静默截断）。"""
    response = await api_client.patch(
        f"/api/v1/my/agents/{fixture.agent_id}",
        headers=fixture.user_headers,
        json={"max_gross_pct": value},
    )
    assert response.status_code == 422, response.text


async def test_patch_position_above_gross_is_rejected(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    """单票 > 总仓是自相矛盾的组合：422 `agent.mandate_inconsistent`，不写库。"""
    # 先把单票压到 10%（默认总仓 100%，这个组合合法），再尝试把总仓收到 5%
    assert (
        await api_client.patch(
            f"/api/v1/my/agents/{fixture.agent_id}",
            headers=fixture.user_headers,
            json={"max_position_pct": 0.1},
        )
    ).status_code == 200

    response = await api_client.patch(
        f"/api/v1/my/agents/{fixture.agent_id}",
        headers=fixture.user_headers,
        json={"max_gross_pct": 0.05},
    )

    assert response.status_code == 422, response.text
    detail: dict[str, Any] = response.json()["data"]
    assert detail["code"] == "agent.mandate_inconsistent"
