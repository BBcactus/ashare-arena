"""REST/MCP 端到端真库回归（执行链 S3）：改单 / 批量撤的 HTTP 契约、错误 detail、权限。

- REST 走真实 ASGI 路由 + 真实仓储（`PUT /api/v1/order/{id}`、`POST /api/v1/order/cancel-all`）；
- MCP 工具用桥接 `_request` 直连同一个 `api_client`（真路由转发，不 mock 后端），验证
  `order_replace` / `order_cancel_all` 的 body 能过 Pydantic 契约、错误 `detail` 渲染进 gap；
- 权限：另一个 agent 改/撤别人的单按 404 防枚举（`order.not_found` / `account.not_found`）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.agent.api import mcp_server
from app.core.config import settings
from app.main import app
from app.marketdata.infrastructure.models import Security as SecurityRow
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import CN_TZ
from app.trading.application import orders as orders_module
from app.trading.domain.models import QuoteView
from tests.test_role_gate_db import GateFixture, _create, _drop
from tests.test_trading_order_flow import FakeMarket, _book

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

CODE = "600000"


async def _security_exists() -> bool:
    async with session_scope() as session:
        return bool(
            (
                await session.execute(
                    text("select 1 from securities where code = :code"), {"code": CODE}
                )
            ).scalar_one_or_none()
        )


async def _seed_security() -> bool:
    if await _security_exists():
        return False
    async with session_scope() as session:
        session.add(SecurityRow(code=CODE, name="浦发银行", market="SH", board="main"))
    return True


async def _cleanup_fixture(fixture: GateFixture) -> None:
    async with session_scope() as session:
        for table in ("oms_trade", "oms_ledger", "oms_order_trigger", "oms_order", "oms_position"):
            await session.execute(
                text(f"delete from {table} where account_id = :acc"),
                {"acc": fixture.account_id},
            )
        await session.execute(
            text(
                "delete from event where payload->>'account_id' = :acc "
                "or payload->>'agent_id' = :aid"
            ),
            {"acc": str(fixture.account_id), "aid": str(fixture.agent_id)},
        )
        await session.execute(
            text("delete from audit_log where actor_id = :aid"),
            {"aid": str(fixture.agent_id)},
        )
    await _drop(fixture)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def trading_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("replace", kind="trading")
    inserted_security = await _seed_security()
    try:
        yield created
    finally:
        await _cleanup_fixture(created)
        if inserted_security:
            async with session_scope() as session:
                await session.execute(
                    text("DELETE FROM securities WHERE code = :code"), {"code": CODE}
                )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def other_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("replace-other", kind="trading")
    try:
        yield created
    finally:
        await _cleanup_fixture(created)


def _owner_headers(fixture: GateFixture) -> dict[str, str]:
    token, _expires = encode_token(
        subject=fixture.owner_principal_id,
        claims={"uid": str(fixture.owner_user_id), "name": "owner"},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {
        "Authorization": f"Bearer {token}",
        "X-Arena-Agent": str(fixture.agent_id),
    }


def _fresh_quote() -> QuoteView:
    now = datetime.now(CN_TZ)
    return QuoteView(
        code=CODE,
        name="浦发银行",
        price=Decimal("10.00"),
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=now,
        ingested_at=now,
        trade_date=now.date(),
    )


def _pin_continuous(monkeypatch) -> None:
    real_order_window = orders_module.order_window
    fixed_now = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(
        orders_module, "order_window", lambda now: real_order_window(fixed_now)
    )
    monkeypatch.setattr(settings, "matcher_force_session", True)


async def _place_via_rest(api_client: AsyncClient, fixture: GateFixture) -> int:
    response = await api_client.post(
        "/api/v1/order",
        headers=_owner_headers(fixture),
        json={
            "code": CODE,
            "side": "buy",
            "price": 10,
            "qty": 100,
            "reason": "API 端到端下单",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["fact"]["id"]


async def _fact(api_client: AsyncClient, fixture: GateFixture, order_id: int) -> dict:
    response = await api_client.get(
        f"/api/v1/order/{order_id}", headers=_owner_headers(fixture)
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["fact"]


async def test_rest_replace_cancel_all_error_detail_and_permissions(
    api_client: AsyncClient,
    trading_agent: GateFixture,
    other_agent: GateFixture,
    monkeypatch,
) -> None:
    _pin_continuous(monkeypatch)
    monkeypatch.setattr(app.state.trading, "market", FakeMarket(_fresh_quote(), _book()))
    old_id = await _place_via_rest(api_client, trading_agent)

    # 价格越界：422 + 结构化 band detail
    bad = await api_client.put(
        f"/api/v1/order/{old_id}",
        headers=_owner_headers(trading_agent),
        json={"price": 12, "qty": 100, "reason": "越界改单"},
    )
    assert bad.status_code == 422, bad.text
    data = bad.json()["data"]
    assert data["code"] == "risk.price_out_of_cage"
    assert data["detail"]["limit_up"] == "11.00"
    assert data["detail"]["limit_down"] == "9.00"

    # 正常改单：PUT /order/{id}
    changed = await api_client.put(
        f"/api/v1/order/{old_id}",
        headers=_owner_headers(trading_agent),
        json={"price": 10.2, "qty": 200, "reason": "改单 API"},
    )
    assert changed.status_code == 200, changed.text
    fact = changed.json()["data"]["fact"]
    new_id = fact["new_order_id"]
    assert fact["old_order_id"] == old_id
    assert Decimal(str(fact["price"])) == Decimal("10.2")
    assert fact["qty"] == 200
    assert fact["cancelled_reason"] == "replace"
    assert Decimal(str(fact["frozen_delta"])) > 0

    old_fact = await _fact(api_client, trading_agent, old_id)
    new_fact = await _fact(api_client, trading_agent, new_id)
    assert old_fact["status"] == "cancelled"
    assert old_fact["reason"] == "replace"
    assert old_fact["replaced_by_order_id"] == new_id
    assert new_fact["status"] == "submitted"
    assert new_fact["replaces_order_id"] == old_id
    assert new_fact["origin"] == "replace"
    assert new_fact["queue_ahead"] is None

    # 权限：别的 agent 改不了、也批量撤不了别人的单（404 防枚举）
    foreign = await api_client.put(
        f"/api/v1/order/{new_id}",
        headers=_owner_headers(other_agent),
        json={"price": 10.1, "qty": 200},
    )
    assert foreign.status_code == 404, foreign.text
    assert foreign.json()["data"]["code"] == "order.not_found"
    foreign_cancel = await api_client.post(
        "/api/v1/order/cancel-all",
        headers=_owner_headers(other_agent),
        json={"account_id": str(trading_agent.account_id)},
    )
    assert foreign_cancel.status_code == 404, foreign_cancel.text
    assert foreign_cancel.json()["data"]["code"] == "account.not_found"

    # 批量撤：POST /order/cancel-all（静态路径不被 /order/{order_id} 吞掉）
    cancelled = await api_client.post(
        "/api/v1/order/cancel-all",
        headers=_owner_headers(trading_agent),
        json={},
    )
    assert cancelled.status_code == 200, cancelled.text
    cancel_fact = cancelled.json()["data"]["fact"]
    assert [item["order_id"] for item in cancel_fact["cancelled"]] == [new_id]
    assert cancel_fact["total"] == 2
    assert cancel_fact["skipped"] == [
        {"order_id": old_id, "code": CODE, "reason": "order.state_changed"}
    ]
    assert cancel_fact["partial"] is False
    assert (await _fact(api_client, trading_agent, new_id))["status"] == "cancelled"

    # 已撤单改单：409 order.state_changed 带 detail
    changed_again = await api_client.put(
        f"/api/v1/order/{new_id}",
        headers=_owner_headers(trading_agent),
        json={"price": 10.1, "qty": 200},
    )
    assert changed_again.status_code == 409, changed_again.text
    state = changed_again.json()["data"]
    assert state["code"] == "order.state_changed"
    assert state["detail"]["order_id"] == new_id


async def test_mcp_tools_end_to_end_via_real_rest(
    api_client: AsyncClient,
    trading_agent: GateFixture,
    monkeypatch,
) -> None:
    """MCP 工具 → 桥接 `_request` → 真实 REST 路由/DB：body 契约、错误 detail 渲染。"""
    _pin_continuous(monkeypatch)
    monkeypatch.setattr(app.state.trading, "market", FakeMarket(_fresh_quote(), _book()))
    old_id = await _place_via_rest(api_client, trading_agent)
    headers = _owner_headers(trading_agent)

    async def bridge(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = await api_client.request(method, path, headers=headers, **kwargs)
        payload = response.json()
        if response.status_code >= 400:
            data = payload.get("data")
            code = data.get("code") if isinstance(data, dict) else None
            detail = data.get("detail") if isinstance(data, dict) else None
            raise mcp_server.ArenaError(
                payload.get("message") or response.text, code=code, detail=detail
            )
        data = payload.get("data")
        if isinstance(data, dict) and "fact" in data:
            return data
        return {
            "fact": data,
            "gap": None,
            "evidence": f"REST {method} {path}",
            "as_of": None,
        }

    monkeypatch.setattr(mcp_server, "_request", bridge)

    # 正常改单
    replaced = await mcp_server.order_replace(
        order_id=old_id, price=10.2, qty=200, reason="MCP 端到端改单"
    )
    assert replaced["gap"] is None, replaced
    new_id = replaced["fact"]["new_order_id"]
    assert replaced["fact"]["cancelled_reason"] == "replace"

    # 错误 detail：已撤单再改 → gap 里同时有 [code]、下一步 hint 与紧凑 JSON 细节
    cancelled = await mcp_server.order_cancel_all()
    assert cancelled["gap"] is None, cancelled
    assert [item["order_id"] for item in cancelled["fact"]["cancelled"]] == [new_id]

    failed = await mcp_server.order_replace(order_id=new_id, price=10.1, qty=200)
    assert failed["fact"] is None
    gap = failed["gap"]
    assert gap.startswith("[order.state_changed]")
    assert "｜下一步：" in gap
    assert "｜细节：" in gap
    assert f'"order_id":{new_id}' in gap
    assert '"status":"cancelled"' in gap

    # 批量撤空账户 / 已全是终态：不报错，skipped 带原因
    again = await mcp_server.order_cancel_all()
    assert again["gap"] is None
    assert again["fact"]["cancelled"] == []
    skipped = again["fact"]["skipped"]
    assert {item["order_id"] for item in skipped} == {old_id, new_id}
    assert {item["reason"] for item in skipped} == {"order.state_changed"}
