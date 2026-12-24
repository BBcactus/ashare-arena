"""用户作用域工具清单（item 286b）：`GET /my/agents/{id}/tools`。

286 的前端「工具」tab 需要 agent 属主自己查可见面；admin 的 `/agents/{id}/tools`
是管理员作用域，不能直接给用户端复用。这里守住四条口径：

1. 非属主一律 404 `agent.not_owned`（与「不存在」同一个响应，不泄露存在性）；
2. 属主拿到全部已注册工具，每项 `name/description/capability/visible`，工具全放开
   （S1）后每项 `visible=true`、`capability` 为空串，与 MCP `tools/list` 同一份全集；
3. `strategy_config_granted` 恒为 true——字段保留给前端旧版本（S4 再删）；
4. 只读：这里没有写入口；能力覆盖仍回显，但不再决定可见性。

真库用例在 DB 不可用时整段 skip（与 `conftest.api_client` 同口径）。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.identity.api.deps import require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount as DomainUser
from tests.identity_fixtures import agent_uuid, principal_uuid, user_uuid

LOOP_SCOPE = "session"
OWNER_ID = user_uuid(999286)
OTHER_ID = user_uuid(999287)
ACTOR = "test-my-agent-tools"


def _user_ctx() -> UserContext:
    return UserContext(
        user=DomainUser(
            id=OWNER_ID,
            principal_id=principal_uuid(999286),
            username=ACTOR,
            display_name=ACTOR,
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=principal_uuid(999286),
    )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def tools_client() -> AsyncIterator[AsyncClient]:
    """真 app + 冒充业主 OWNER_ID 的 `require_user`（函数级，避免泄漏到其它模块）。"""
    from app.main import app
    from app.shared.infra.db import session_scope

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"真库用例需要 backend/.env 的 DATABASE_URL：{exc}")

    app.dependency_overrides[require_user] = _user_ctx
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(require_user, None)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def spawn_agent() -> AsyncIterator[
    Callable[..., Awaitable[int]]
]:
    """造一个临时 agent（含 principal），可指定 owner 与能力覆盖；用完删干净。"""
    from app.shared.infra.db import session_scope

    created: list[tuple[int, int]] = []

    async def _spawn(*, owner: int, override: list[str] | None = None) -> int:
        tag = f"item286b-{uuid.uuid4().hex[:10]}"
        async with session_scope() as session:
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
            agent_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                            "owner_user_id, status, capabilities_override) "
                            "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active', "
                            "CAST(:override AS jsonb)) RETURNING id"
                        ),
                        {
                            "pid": principal_id,
                            "name": tag,
                            "ns": f"agent.{tag}",
                            "owner": owner,
                            "override": (
                                json.dumps(override) if override is not None else None
                            ),
                        },
                    )
                ).scalar_one()
            )
        created.append((agent_id, principal_id))
        return agent_id

    try:
        yield _spawn
    finally:
        async with session_scope() as session:
            for agent_id, principal_id in created:
                await session.execute(
                    text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
                )
                await session.execute(
                    text("DELETE FROM principal WHERE id = :pid"),
                    {"pid": principal_id},
                )


# --------------------------------------------------------------------------- 纯函数


def test_first_line_skips_blank_lines() -> None:
    from app.agent.domain.tool_capabilities import first_line

    assert first_line("\n\n  第一行  \n第二行") == "第一行"
    assert first_line(None) == ""
    assert first_line("") == ""


# --------------------------------------------------------------------------- 真库链路


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_foreign_agent_is_404(
    tools_client: AsyncClient, spawn_agent: Callable[..., Awaitable[int]]
) -> None:
    """别人的 agent → 404 `agent.not_owned`，不是 403、不回显存在性。"""
    agent_id = await spawn_agent(owner=OTHER_ID)

    response = await tools_client.get(f"/api/v1/my/agents/{agent_id}/tools")

    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_missing_agent_is_404_too(tools_client: AsyncClient) -> None:
    """不存在的 id 与「不属于我」同一响应，防止枚举。"""
    response = await tools_client.get(f"/api/v1/my/agents/{agent_uuid(999999999)}/tools")

    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_owned"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_owner_gets_flat_tool_list(
    tools_client: AsyncClient, spawn_agent: Callable[..., Awaitable[int]]
) -> None:
    """属主拿到全部已注册工具，每项四字段，visible 计数自洽；配置面默认关闭。"""
    agent_id = await spawn_agent(owner=OWNER_ID)

    response = await tools_client.get(f"/api/v1/my/agents/{agent_id}/tools")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["agent_id"] == str(agent_id)
    # 字段保留给前端旧版本（S4 再删），工具全放开后恒为 true
    assert data["strategy_config_granted"] is True
    assert data["capabilities_source"] == "role"

    tools: list[dict[str, Any]] = data["tools"]
    assert len(tools) == data["counts"]["registered"]
    assert data["counts"] == {
        "registered": len(tools),
        "visible": len(tools),
        "hidden": 0,
    }

    names = {tool["name"] for tool in tools}
    assert {"quote_get", "role_update", "order_place"} <= names
    for tool in tools:
        assert set(tool) == {"name", "description", "capability", "visible"}
        assert tool["visible"] is True
        assert tool["capability"] == ""  # 可见性分层下线，投影只留空串
        assert "\n" not in tool["description"]  # 只留第一行

    assert sum(1 for tool in tools if tool["visible"]) == data["counts"]["visible"]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_override_is_echoed_but_does_not_hide_tools(
    tools_client: AsyncClient, spawn_agent: Callable[..., Awaitable[int]]
) -> None:
    """能力覆盖仍回显（闸门要用），但不再影响工具可见性：全量可见。"""
    agent_id = await spawn_agent(
        owner=OWNER_ID, override=["market.read", "strategy.config"]
    )

    response = await tools_client.get(f"/api/v1/my/agents/{agent_id}/tools")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["strategy_config_granted"] is True
    assert data["capabilities_source"] == "agent"
    assert data["capabilities"] == ["market.read", "strategy.config"]

    by_name = {tool["name"]: tool for tool in data["tools"]}
    # 覆盖里没有 trading.write，工具仍然全部可见——能不能下单由角色闸门判
    assert by_name["order_place"]["visible"] is True
    assert by_name["role_update"]["visible"] is True
    assert by_name["quote_get"]["visible"] is True


# --------------------------------------------------------------------------- item 621：listener 本机只读状态


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_owner_tools_and_presence_include_listener_local_state(
    tools_client: AsyncClient, spawn_agent: Callable[..., Awaitable[int]]
) -> None:
    """心跳上报的本机自建工具/记忆冲突只读回显；未上报时为空列表、不编造。"""
    from app.shared.infra.db import session_scope

    agent_id = await spawn_agent(owner=OWNER_ID)
    state = {
        "memory_conflicts": ["MEMORY.md"],
        "local_tools": [
            {"name": "tools/pull.py", "size": 12, "updated_at": "2026-12-24T10:00:00+08:00"}
        ],
        "reported_at": "2026-12-24T10:00:00+08:00",
    }
    try:
        response = await tools_client.get(f"/api/v1/my/agents/{agent_id}/tools")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["local_tools"] == []
        assert data["local_tools_reported_at"] is None

        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO bridge_channel "
                    "(agent_id, kind, status, last_seen_at, local_state) "
                    "VALUES (:aid, 'listener', 'connected', now(), CAST(:state AS jsonb))"
                ),
                {"aid": agent_id, "state": json.dumps(state)},
            )

        response = await tools_client.get(f"/api/v1/my/agents/{agent_id}/tools")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["local_tools"] == state["local_tools"]
        assert data["local_tools_reported_at"] is not None

        detail = await tools_client.get(f"/api/v1/my/agents/{agent_id}")
        assert detail.status_code == 200, detail.text
        presence = detail.json()["data"]
        assert presence["memory_conflicts"] == ["MEMORY.md"]
        assert presence["local_tools"] == state["local_tools"]
        assert presence["local_state_reported_at"] is not None
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM bridge_channel WHERE agent_id = :aid"), {"aid": agent_id}
            )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_admin_agent_core_exposes_local_state_and_conflict(
    tools_client: AsyncClient, spawn_agent: Callable[..., Awaitable[int]]
) -> None:
    """Admin 详情同一份只读状态：本机工具、记忆冲突、近 1 小时多 listener 认领审计。"""
    from app.agent.api import admin_agent_routes
    from app.identity.infrastructure.models import Agent as AgentRow
    from app.shared.infra.db import session_scope

    agent_id = await spawn_agent(owner=OWNER_ID)
    state = {
        "memory_conflicts": [],
        "local_tools": [{"name": "tools/a.py", "size": 5, "updated_at": None}],
        "reported_at": "2026-12-24T10:00:00+08:00",
    }
    try:
        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO bridge_channel "
                    "(agent_id, kind, status, last_seen_at, local_state) "
                    "VALUES (:aid, 'listener', 'connected', now(), CAST(:state AS jsonb))"
                ),
                {"aid": agent_id, "state": json.dumps(state)},
            )
            await session.execute(
                text(
                    "INSERT INTO audit_log "
                    "(actor_type, actor_id, action, subject_type, subject_id, result, "
                    "detail, created_at) "
                    "VALUES ('system', 'wake.claim', 'agent.listener_conflict', 'agent', "
                    ":sid, 'success', CAST(:detail AS jsonb), now())"
                ),
                {
                    "sid": str(agent_id),
                    "detail": json.dumps({"listener": "pid1", "peers": ["pid2"]}),
                },
            )

        async with session_scope() as session:
            agent = await session.get(AgentRow, agent_id)
            assert agent is not None
            core = await admin_agent_routes._agent_core(session, [agent])
        entry = core[agent_id]
        assert entry["local_tools"] == state["local_tools"]
        assert entry["memory_conflicts"] == []
        assert entry["local_state_reported_at"] is not None
        assert entry["listener_conflict_at"] is not None
        assert entry["listener_conflict_peers"] == ["pid2"]
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM bridge_channel WHERE agent_id = :aid"), {"aid": agent_id}
            )
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE action = 'agent.listener_conflict' "
                    "AND subject_type = 'agent' AND subject_id = :sid"
                ),
                {"sid": str(agent_id)},
            )
