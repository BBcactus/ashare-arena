"""D4 真库链路：角色 fail-closed 闸门 + 申请-批准（agent REST → owner REST → 角色生效）。

为什么必须真库：

1. **fail-closed**：`agent_role_gate` 走 `agent.role → role.name` 的联表读取，假仓储验不了
   「角色行真的不存在时」的行为；这条一旦回退成 `None`，越权单会静默放行。
2. **申请-批准**：`agent_config_request` 的部分唯一索引、owner 归属过滤、批准时同事务改
   `agent.role`，以及改完之后 `/agent/me` 与下单闸门按新角色判——只有走完
   「apikey → 用例 → 仓储 → 真表」才看得见。

用例自带临时数据（临时 principal / agent / role / 账户），teardown 全清，不碰种子数据。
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

from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from tests.test_role_gate_db import GateFixture, _create, _drop, _headers

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


class ApprovalFixture(NamedTuple):
    agent: GateFixture
    target_role: str
    user_headers: dict[str, str]


def _user_headers(fixture: GateFixture) -> dict[str, str]:
    token, _expires = encode_token(
        subject=fixture.owner_principal_id,
        claims={"uid": str(fixture.owner_user_id), "name": "owner"},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}"}


async def _insert_trading_role(name: str) -> None:
    """建一个交易角色（白名单外的目标角色）：批准后闸门应放行买入。"""
    profile = {
        "budget": {"daily_wakes": 0, "daily_tokens": 0},
        "run_profile": {},
        "output_contract": {},
    }
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO role (name, mandate, allowed_playbooks, forbidden, brief, "
                "style, horizon, source, status, kind, capabilities, trading_enabled, "
                "budget, run_profile, output_contract) "
                "VALUES (:name, CAST(:mandate AS jsonb), '[]'::jsonb, '[]'::jsonb, "
                "'{}'::jsonb, '稳健', '5d', 'user', 'active', 'trading', "
                "CAST(:caps AS jsonb), true, CAST(:budget AS jsonb), "
                "CAST(:run_profile AS jsonb), CAST(:output_contract AS jsonb))"
            ),
            {
                "name": name,
                "mandate": json.dumps(
                    {
                        "max_position_pct": 0.2,
                        "max_gross_pct": 1.0,
                        "max_daily_loss_pct": 0.03,
                        "max_trades_per_day": 5,
                    }
                ),
                "caps": json.dumps(["*"]),
                "budget": json.dumps(profile["budget"]),
                "run_profile": json.dumps(profile["run_profile"]),
                "output_contract": json.dumps(profile["output_contract"]),
            },
        )
        await session.commit()


async def _drop_config_requests(agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM agent_config_request WHERE agent_id = :aid"),
            {"aid": agent_id},
        )
        await session.execute(
            text("DELETE FROM event WHERE subject_id = :sid"),
            {"sid": str(agent_id)},
        )
        await session.commit()


async def _drop_role(name: str) -> None:
    async with session_scope() as session:
        await session.execute(text("DELETE FROM role WHERE name = :name"), {"name": name})
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def trading_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    """交易角色 agent（本模块自带：别的模块的 fixture 不会跨文件可见）。"""
    created = await _create("d4-trading", kind="trading")
    try:
        yield created
    finally:
        await _drop(created)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def approval(api_client: AsyncClient) -> AsyncIterator[ApprovalFixture]:
    agent = await _create("d4", kind="research")
    target_role = f"{agent.role_name}-trading"
    await _insert_trading_role(target_role)
    try:
        yield ApprovalFixture(
            agent=agent, target_role=target_role, user_headers=_user_headers(agent)
        )
    finally:
        await _drop_config_requests(agent.agent_id)
        await _drop_role(target_role)
        await _drop(agent)


async def test_missing_role_blocks_buy_but_not_sell(
    api_client: AsyncClient, trading_agent: GateFixture
) -> None:
    """角色行被删（`agent.role` 悬空）：买入拒 role.not_found，卖出不被这条拦。

    fail-closed 只挡开仓：趋势跟随时角色没了就一律拒单，会把持仓锁死在里面。
    """
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET role = :role WHERE id = :aid"),
            {"role": f"gone-{uuid.uuid4().hex[:8]}", "aid": trading_agent.agent_id},
        )
        await session.commit()

    buy = await api_client.post(
        "/api/v1/order",
        headers=_headers(trading_agent),
        json={"code": "600000", "side": "buy", "price": 10, "qty": 100, "reason": "test"},
    )
    assert buy.status_code == 403, buy.text
    assert buy.json()["data"]["code"] == "role.not_found", buy.text

    sell = await api_client.post(
        "/api/v1/order",
        headers=_headers(trading_agent),
        json={"code": "600000", "side": "sell", "price": 10, "qty": 100, "reason": "test"},
    )
    if sell.status_code >= 400:
        assert sell.json().get("data", {}).get("code") != "role.not_found", sell.text


async def test_request_approve_then_gate_uses_new_role(
    api_client: AsyncClient, approval: ApprovalFixture
) -> None:
    """全链路：agent 申请 → owner 看到待批 → 批准 → 角色生效、/agent/me 与闸门跟着变。"""
    agent_headers = _headers(approval.agent)

    created = await api_client.post(
        "/api/v1/agent/config-requests",
        headers=agent_headers,
        json={"kind": "role", "target": approval.target_role, "reason": "研究角色需要开仓能力"},
    )
    assert created.status_code == 200, created.text
    body = created.json()["data"]
    assert body["status"] == "pending"
    assert body["created"] is True
    request_id = body["id"]

    # 重复申请同一个目标：幂等返回原单
    again = await api_client.post(
        "/api/v1/agent/config-requests",
        headers=agent_headers,
        json={"kind": "role", "target": approval.target_role, "reason": "还是需要开仓"},
    )
    assert again.status_code == 200, again.text
    assert again.json()["data"]["id"] == request_id
    assert again.json()["data"]["created"] is False

    pending = await api_client.get(
        "/api/v1/my/config-requests",
        headers=approval.user_headers,
        params={"status": "pending"},
    )
    assert pending.status_code == 200, pending.text
    items = pending.json()["data"]["fact"]["requests"]
    assert [item["id"] for item in items] == [request_id]

    approved = await api_client.post(
        f"/api/v1/my/config-requests/{request_id}/approve",
        headers=approval.user_headers,
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["agent"]["role"] == approval.target_role

    me = await api_client.get("/api/v1/agent/me", headers=agent_headers)
    assert me.status_code == 200, me.text
    assert me.json()["data"]["role"] == approval.target_role
    assert me.json()["data"]["role_kind"] == "trading"

    # 闸门按新角色判：买入不再被角色拦（后续缺行情/风控另算）
    buy = await api_client.post(
        "/api/v1/order",
        headers=agent_headers,
        json={"code": "600000", "side": "buy", "price": 10, "qty": 100, "reason": "test"},
    )
    if buy.status_code >= 400:
        assert buy.json().get("data", {}).get("code") not in {
            "role.trading_disabled",
            "role.not_found",
        }, buy.text


async def test_reject_keeps_role(
    api_client: AsyncClient, approval: ApprovalFixture
) -> None:
    agent_headers = _headers(approval.agent)
    created = await api_client.post(
        "/api/v1/agent/config-requests",
        headers=agent_headers,
        json={"kind": "role", "target": approval.target_role, "reason": "想试试交易"},
    )
    request_id = created.json()["data"]["id"]

    rejected = await api_client.post(
        f"/api/v1/my/config-requests/{request_id}/reject",
        headers=approval.user_headers,
        json={"note": "先按研究角色再跑两周"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["data"]["request"]["status"] == "rejected"

    me = await api_client.get("/api/v1/agent/me", headers=agent_headers)
    assert me.json()["data"]["role"] == approval.agent.role_name
