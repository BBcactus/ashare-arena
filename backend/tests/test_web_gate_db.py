"""`/agent/me` 下发出网总闸（S3）：真库链路。

为什么必须真库：`allow_web` 读的是 `config` 表里 `(key='agent.allow_web', scope='global')`
那一行，缺行回落 false。假 session 验不了列名 / scope 取值 / 唯一约束这些会静默失效的
地方（本地工具闸那次就是靠真库才发现列没进 ORM）。

用例自带临时 agent，配置行改完**恢复原值**（共享 PG 上不能留下别人的数据）。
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


async def _read_row() -> str | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT value::text FROM config WHERE key = :k AND scope = 'global'"),
                {"k": CONFIG_KEY},
            )
        ).scalar_one_or_none()
    return row


async def _write_row(value: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO config (key, scope, value, value_type, description, updated_by) "
                "VALUES (:k, 'global', CAST(:v AS jsonb), 'bool', 'test', 'test') "
                "ON CONFLICT (key, scope) DO UPDATE SET value = CAST(:v AS jsonb)"
            ),
            {"k": CONFIG_KEY, "v": value},
        )
        await session.commit()


async def _restore_row(previous: str | None) -> None:
    if previous is None:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM config WHERE key = :k AND scope = 'global'"),
                {"k": CONFIG_KEY},
            )
            await session.commit()
        return
    await _write_row(previous)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def gated_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("webgate", kind="trading")
    previous = await _read_row()
    try:
        yield created
    finally:
        await _restore_row(previous)
        await _drop(created)


async def _me(client: AsyncClient, fixture: GateFixture) -> dict:
    response = await client.get("/api/v1/agent/me", headers=_headers(fixture))
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_agent_me_exposes_allow_web_denied_by_default(
    api_client: AsyncClient, gated_agent: GateFixture
) -> None:
    await _write_row("false")
    assert (await _me(api_client, gated_agent))["allow_web"] is False


async def test_agent_me_reflects_config_center_flip(
    api_client: AsyncClient, gated_agent: GateFixture
) -> None:
    """配置中心打开后，listener 下一轮拉到 true（不需要重启服务）。"""
    await _write_row("true")
    data = await _me(api_client, gated_agent)
    assert data["allow_web"] is True
    # 出网与本机能力是两个开关：打开 web 不影响本地工具闸
    assert data["local_tools_allowed"] is True


async def test_agent_me_allow_web_false_when_row_missing(
    api_client: AsyncClient, gated_agent: GateFixture
) -> None:
    """缺行 = 关闭（不是「老服务端的放行」口径）。"""
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM config WHERE key = :k AND scope = 'global'"),
            {"k": CONFIG_KEY},
        )
        await session.commit()
    assert (await _me(api_client, gated_agent))["allow_web"] is False


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def owner_client(gated_agent: GateFixture) -> AsyncIterator[AsyncClient]:
    """以这个临时 agent 的**属主**身份访问用户通道（设置面板读的是 `/my/agents/{id}`）。"""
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
    """设置面板要显示「出网开/关」：详情接口带 `allow_web`，跟配置中心同一口径。

    只读：这里是全局开关（`agent/domain/web_gate.py`），用户端没有写入口。
    """
    await _write_row("false")
    detail = await owner_client.get(f"/api/v1/my/agents/{gated_agent.agent_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["allow_web"] is False

    await _write_row("true")
    flipped = await owner_client.get(f"/api/v1/my/agents/{gated_agent.agent_id}")
    assert flipped.json()["data"]["allow_web"] is True
