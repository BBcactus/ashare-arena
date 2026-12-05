"""联网开关（片 D）：每 agent 一行配置的真库链路。

为什么必须真库：`allow_web` 读的是 `config` 表 `(key='agent.allow_web', scope=<agent id>)`
那一行，缺行回落 **true**。假 session 验不了列名 / scope 取值 / 唯一约束 / 审计落库
这些会静默失效的地方。

用例自带临时 agent，配置行改完**按这个 agent 的 scope 删掉**（共享 PG 上不能留下脏数据）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.shared.infra.db import session_scope
from tests.test_role_gate_db import GateFixture, _create, _drop, _headers

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

CONFIG_KEY = "agent.allow_web"


async def _read_row(scope: str) -> str | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT value::text FROM config WHERE key = :k AND scope = :s"),
                {"k": CONFIG_KEY, "s": scope},
            )
        ).scalar_one_or_none()
    return row


async def _write_row(scope: str, value: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO config (key, scope, value, value_type, description, updated_by) "
                "VALUES (:k, :s, CAST(:v AS jsonb), 'bool', 'test', 'test') "
                "ON CONFLICT (key, scope) DO UPDATE SET value = CAST(:v AS jsonb)"
            ),
            {"k": CONFIG_KEY, "s": scope, "v": value},
        )
        await session.commit()


async def _delete_row(scope: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM config WHERE key = :k AND scope = :s"),
            {"k": CONFIG_KEY, "s": scope},
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def gated_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("webgate", kind="trading")
    scope = str(created.agent_id)
    try:
        yield created
    finally:
        await _delete_row(scope)
        await _drop(created)


async def _me(client: AsyncClient, fixture: GateFixture) -> dict:
    response = await client.get("/api/v1/agent/me", headers=_headers(fixture))
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_agent_me_allows_when_row_missing(
    api_client: AsyncClient, gated_agent: GateFixture
) -> None:
    """新 agent 没有配置行 = 开（片 D 的默认值）。"""
    assert (await _me(api_client, gated_agent))["allow_web"] is True


async def test_agent_me_reflects_this_agents_row(
    api_client: AsyncClient, gated_agent: GateFixture
) -> None:
    scope = str(gated_agent.agent_id)
    await _write_row(scope, "false")
    assert (await _me(api_client, gated_agent))["allow_web"] is False

    await _write_row(scope, "true")
    data = await _me(api_client, gated_agent)
    assert data["allow_web"] is True
    # 出网与本机能力是两个开关：打开 web 不影响本地工具闸
    assert data["local_tools_allowed"] is True


async def test_other_agents_row_does_not_leak(
    api_client: AsyncClient, gated_agent: GateFixture
) -> None:
    """别人的 scope 写了 false 也不该把本 agent 关掉。"""
    await _write_row("someone-else", "false")
    try:
        assert (await _me(api_client, gated_agent))["allow_web"] is True
    finally:
        await _delete_row("someone-else")


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def owner_client(gated_agent: GateFixture) -> AsyncIterator[AsyncClient]:
    """以这个临时 agent 的**属主**身份访问用户通道（设置面板读/写的是 `/my/agents/{id}`）。"""
    from app.identity.api.deps import require_user
    from app.identity.application.users import UserContext
    from app.identity.domain.models import UserAccount as DomainUser
    from app.main import app

    owner = UserContext(
        user=DomainUser(
            id=gated_agent.owner_user_id,
            principal_id=gated_agent.owner_principal_id,
            username="webgate-owner",
            display_name="webgate-owner",
            status="active",
        ),
        principal_id=gated_agent.owner_principal_id,
    )
    app.dependency_overrides[require_user] = lambda: owner
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(require_user, None)


async def test_my_agent_detail_exposes_allow_web(
    owner_client: AsyncClient, gated_agent: GateFixture
) -> None:
    """设置面板要显示「联网开/关」：详情接口带 `allow_web`，跟 `/agent/me` 同一口径。"""
    scope = str(gated_agent.agent_id)
    await _write_row(scope, "false")
    detail = await owner_client.get(f"/api/v1/my/agents/{gated_agent.agent_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["allow_web"] is False

    await _write_row(scope, "true")
    flipped = await owner_client.get(f"/api/v1/my/agents/{gated_agent.agent_id}")
    assert flipped.json()["data"]["allow_web"] is True


async def test_owner_can_flip_web_access_and_it_is_audited(
    owner_client: AsyncClient, gated_agent: GateFixture
) -> None:
    """写入口：PUT /my/agents/{id}/web-access → config 行 + 审计，`/agent/me` 立刻变。"""
    agent_id = str(gated_agent.agent_id)

    off = await owner_client.put(
        f"/api/v1/my/agents/{agent_id}/web-access", json={"allow_web": False}
    )
    assert off.status_code == 200, off.text
    assert off.json()["data"]["allow_web"] is False
    assert await _read_row(agent_id) == "false"

    async with session_scope() as session:
        audited = (
            await session.execute(
                text(
                    "SELECT detail FROM audit_log "
                    "WHERE action = 'my.agent.web_access' AND subject_id = :s"
                ),
                {"s": agent_id},
            )
        ).scalar_one_or_none()
    assert audited is not None
    assert audited["before"] is True
    assert audited["after"] is False

    on = await owner_client.put(
        f"/api/v1/my/agents/{agent_id}/web-access", json={"allow_web": True}
    )
    assert on.status_code == 200, on.text
    assert await _read_row(agent_id) == "true"


async def test_web_access_write_rejects_bad_body(
    owner_client: AsyncClient, gated_agent: GateFixture
) -> None:
    response = await owner_client.put(
        f"/api/v1/my/agents/{gated_agent.agent_id}/web-access",
        json={"allow_web": "true"},
    )
    assert response.status_code == 422
