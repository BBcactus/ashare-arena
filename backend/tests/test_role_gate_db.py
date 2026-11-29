"""角色闸门的真库链路（item 111 / S2）：非交易角色 owner full 也下不了单。

为什么必须真库：`/agent/me` 的 role_kind/capabilities 来自 `role` 表投影，
`place_order` 的闸门来自 `agent.role → role.kind/trading_enabled/capabilities` 的
联表读取；假仓储只验证了分支逻辑，验不了「列名/JSONB 形状/联表条件」这些会静默
失效的地方（本片就踩过 role 列没进 ORM 的反向坑）。

用例自带临时数据（临时 principal / agent / role / 账户 / 绑定），teardown 全清，
不碰种子数据。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.strategy.domain.role_profile import default_profile

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

RESEARCH_CAPS = ["market.read", "account.read", "strategy.read", "strategy.write"]


class GateFixture(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    role_name: str
    account_id: uuid.UUID
    apikey: str


async def _create(tag_suffix: str, *, kind: str) -> GateFixture:
    """造一个绑在 `kind` 角色上的临时 agent + 一个已绑定账户 + apikey。"""
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"item111-{tag_suffix}-{uuid.uuid4().hex[:8]}"
    role_name = f"{tag}-role"
    mandate = {
        "max_position_pct": 0.2,
        "max_gross_pct": 1.0,
        "max_daily_loss_pct": 0.03,
        "max_trades_per_day": 5,
    }
    capabilities = ["*"] if kind == "trading" else RESEARCH_CAPS
    profile = default_profile(kind)
    # 角色长文本描述：`/agent/me` 的 brief/style/horizon/forbidden/allowed_playbooks
    # 走的是 role 表投影（`role_profile`），列名/JSONB 形状只有真库能验。
    brief = {
        "persona": f"{tag} 的人设：只讲结论。",
        "buy_logic": f"{tag} 的买入逻辑：竞价放量高开才买。",
        "sell_logic": f"{tag} 的卖出逻辑：断板即走。",
        "risk_discipline": f"{tag} 的风控纪律：单票两成封顶。",
        "notes": f"{tag} 的注意事项：不碰 ST。",
    }
    allowed_playbooks = ["dragon_head", "first_board"] if kind == "trading" else []
    forbidden = ["chase_limit_up", "averaging_down"]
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
        await session.execute(
            text(
                "INSERT INTO role (name, mandate, allowed_playbooks, forbidden, "
                "brief, style, horizon, source, status, "
                "kind, capabilities, trading_enabled, budget, run_profile, output_contract) "
                "VALUES (:name, CAST(:mandate AS jsonb), CAST(:playbooks AS jsonb), "
                "CAST(:forbidden AS jsonb), CAST(:brief AS jsonb), :style, :horizon, "
                "'user', 'active', "
                ":kind, CAST(:caps AS jsonb), :enabled, CAST(:budget AS jsonb), "
                "CAST(:run_profile AS jsonb), CAST(:output_contract AS jsonb))"
            ),
            {
                "name": role_name,
                "mandate": json.dumps(mandate),
                "playbooks": json.dumps(allowed_playbooks),
                "forbidden": json.dumps(forbidden),
                "brief": json.dumps(brief),
                "style": "激进短线",
                "horizon": "3-5 天",
                "kind": kind,
                "caps": json.dumps(capabilities),
                "enabled": kind == "trading",
                "budget": json.dumps(profile["budget"]),
                "run_profile": json.dumps(profile["run_profile"]),
                "output_contract": json.dumps(profile["output_contract"]),
            },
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
                        "VALUES (:pid, :name, :role, :ns, :owner, 'active') RETURNING id"
                    ),
                    {
                        "pid": agent_principal_id,
                        "name": tag,
                        "role": role_name,
                        "ns": f"agent.{tag}",
                        "owner": owner_user_id,
                    },
                )
            ).scalar_one()
        )
        account_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO capital_account "
                        "(principal_id, name, initial_capital, cash, withdrawable_cash, source) "
                        "VALUES (:pid, :name, 100000, 100000, 100000, 'personal') RETURNING id"
                    ),
                    {"pid": owner_principal_id, "name": tag},
                )
            ).scalar_one()
        )
        await session.execute(
            text(
                "INSERT INTO agent_account_binding "
                "(agent_id, account_id, owner_user_id, is_default, source, created_by) "
                "VALUES (:aid, :acc, :owner, true, 'user', 'test')"
            ),
            {"aid": agent_id, "acc": account_id, "owner": owner_user_id},
        )
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        assert agent is not None
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        await session.commit()

    return GateFixture(
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        role_name=role_name,
        account_id=account_id,
        apikey=plain,
    )


async def _drop(fixture: GateFixture) -> None:
    async with session_scope() as session:
        for sql, params in [
            ("DELETE FROM apikey WHERE principal_id = :pid", {"pid": fixture.agent_principal_id}),
            ("DELETE FROM wake_policy WHERE agent_id = :aid", {"aid": fixture.agent_id}),
            (
                "DELETE FROM agent_account_binding WHERE agent_id = :aid",
                {"aid": fixture.agent_id},
            ),
            ("DELETE FROM agent WHERE id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM role WHERE name = :name", {"name": fixture.role_name}),
            ("DELETE FROM capital_account WHERE id = :acc", {"acc": fixture.account_id}),
            ("DELETE FROM user_account WHERE id = :uid", {"uid": fixture.owner_user_id}),
            (
                "DELETE FROM principal WHERE id IN (:apid, :opid)",
                {"apid": fixture.agent_principal_id, "opid": fixture.owner_principal_id},
            ),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def research_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("research", kind="research")
    try:
        yield created
    finally:
        await _drop(created)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def trading_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("trading", kind="trading")
    try:
        yield created
    finally:
        await _drop(created)


def _headers(fixture: GateFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {fixture.apikey}"}


async def test_agent_me_exposes_role_kind(
    api_client: AsyncClient, research_agent: GateFixture
) -> None:
    response = await api_client.get("/api/v1/agent/me", headers=_headers(research_agent))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["role_kind"] == "research"
    assert data["trading_enabled"] is False
    assert "trading.write" not in data["capabilities"]
    assert data["run_profile"]["run_timeout_seconds"] == 3600
    # item 242：本地工具总闸随 `/agent/me` 下发（缺行 = 放行）
    assert data["local_tools_allowed"] is True


async def test_agent_me_exposes_role_profile(
    api_client: AsyncClient, trading_agent: GateFixture
) -> None:
    """角色描述全链路：role 表 → `role_profile` 投影 → `/agent/me` → listener 可读。

    owner 反馈（2026-11-27）：brief/style/horizon/allowed_playbooks/forbidden 一条都
    没进 prompt。这一段先保证服务端真的把它们吐给 listener；渲染口径由
    `tests/test_listener_prompt.py` 钉住。
    """
    response = await api_client.get("/api/v1/agent/me", headers=_headers(trading_agent))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    tag = trading_agent.role_name.removesuffix("-role")
    assert data["brief"] == {
        "persona": f"{tag} 的人设：只讲结论。",
        "buy_logic": f"{tag} 的买入逻辑：竞价放量高开才买。",
        "sell_logic": f"{tag} 的卖出逻辑：断板即走。",
        "risk_discipline": f"{tag} 的风控纪律：单票两成封顶。",
        "notes": f"{tag} 的注意事项：不碰 ST。",
    }
    assert data["style"] == "激进短线"
    assert data["horizon"] == "3-5 天"
    assert data["allowed_playbooks"] == ["dragon_head", "first_board"]
    assert data["forbidden"] == ["chase_limit_up", "averaging_down"]


async def test_non_trading_role_rest_order_rejected(
    api_client: AsyncClient, research_agent: GateFixture
) -> None:
    """REST 侧同一套判据：换掉 MCP 直接打 REST，也拒 role.trading_disabled。"""
    response = await api_client.post(
        "/api/v1/order",
        headers=_headers(research_agent),
        json={"code": "600000", "side": "buy", "price": 10, "qty": 100, "reason": "test"},
    )

    assert response.status_code == 403, response.text
    # 信封：顶层 code 是 HTTP 状态，领域错误码在 data.code
    assert response.json()["data"]["code"] == "role.trading_disabled", response.text


async def test_trading_role_rest_order_is_not_role_blocked(
    api_client: AsyncClient, trading_agent: GateFixture
) -> None:
    """同一条链路换交易角色：不再被角色闸门拦（后续缺行情/风控另算，不在这条断言里）。"""
    response = await api_client.post(
        "/api/v1/order",
        headers=_headers(trading_agent),
        json={"code": "600000", "side": "buy", "price": 10, "qty": 100, "reason": "test"},
    )

    if response.status_code == 200:  # 行情齐备时真下单成功
        return
    assert response.json().get("data", {}).get("code") != "role.trading_disabled", response.text
