"""protect 动作限价的 API 级边界（PR #320 评审修复轮 I1）。

只看纯函数不够：`_action_for` 的 `InvalidOperation` 以前从 `place_order` 漏出去，
REST 兜底成 500 且没有拒单事件。这里走真实 ASGI 路由 + 真实仓储，只把行情与
交易窗口钉住（行情用假桩、窗口固定为连续竞价），验证：

- `stop_action` / `take_action` 的 `limit.price=1e100` → **4xx** `trigger.price_invalid`，
  不是 500；
- 拒单事件恰好 +1，订单/触发单/成交/冻结现金零变化。

身份夹具复用 `test_role_gate_db` 的建户/清户工具（同 `test_agent_config_request_db`
的既有做法），不碰种子数据。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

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


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def trading_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("protectprice", kind="trading")
    had_security = await _security_exists()
    try:
        yield created
    finally:
        await _drop(created)
        async with session_scope() as session:
            if not had_security:
                await session.execute(
                    text("DELETE FROM securities WHERE code = :code"), {"code": CODE}
                )
            await session.execute(
                text(
                    "DELETE FROM event WHERE type = 'trading.order_rejected' "
                    "AND payload->>'agent_id' = :aid"
                ),
                {"aid": str(created.agent_id)},
            )
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE action = 'place_order' "
                    "AND actor_id = :aid"
                ),
                {"aid": str(created.agent_id)},
            )
            await session.commit()


async def _security_exists() -> bool:
    async with session_scope() as session:
        return bool(
            (
                await session.execute(
                    text("select 1 from securities where code = :code"), {"code": CODE}
                )
            ).scalar_one_or_none()
        )


async def _seed_security() -> None:
    if await _security_exists():
        return
    async with session_scope() as session:
        session.add(SecurityRow(code=CODE, name="浦发银行", market="SH", board="main"))


async def _account_state(account_id: uuid.UUID) -> dict[str, object]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select cash, frozen_cash from capital_account where id = :id"
                ),
                {"id": account_id},
            )
        ).mappings().one()
        counts = {}
        for table in ("oms_order", "oms_order_trigger", "oms_trade"):
            counts[table] = (
                await session.execute(
                    text(f"select count(*) from {table} where account_id = :id"),
                    {"id": account_id},
                )
            ).scalar_one()
    return {
        "cash": row["cash"],
        "frozen_cash": row["frozen_cash"],
        **counts,
    }


async def _rejected_count(agent_id: uuid.UUID) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "select count(*) from event where type = 'trading.order_rejected' "
                    "and payload->>'agent_id' = :aid"
                ),
                {"aid": str(agent_id)},
            )
        ).scalar_one()


def _owner_headers(fixture: GateFixture) -> dict[str, str]:
    """owner JWT + `X-Arena-Agent` = full 会话，绕过 held 的 autoexec 总开关。

    apikey 通道是 held 权限，会先被 `agent.autoexec_enabled` 拦住，测不到
    protect 的静态校验；本用例只关心价格校验，故走 owner 通道。
    """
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


def _fresh_quote(
    *,
    price: str = "10.00",
    prev_close: str = "10.00",
    limit_up: str = "11.00",
    limit_down: str = "9.00",
) -> QuoteView:
    now = datetime.now(CN_TZ)
    return QuoteView(
        code=CODE,
        name="浦发银行",
        price=Decimal(price),
        prev_close=Decimal(prev_close),
        limit_up=Decimal(limit_up),
        limit_down=Decimal(limit_down),
        as_of=now,
        ingested_at=now,
        trade_date=now.date(),
    )


def _pin_continuous_session(monkeypatch) -> None:
    """把交易窗口钉在连续竞价，避免测试在午休/收盘后跑出别的拒因。"""
    real_order_window = orders_module.order_window
    fixed_now = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(
        orders_module, "order_window", lambda now: real_order_window(fixed_now)
    )
    monkeypatch.setattr(settings, "matcher_force_session", True)


@pytest.mark.parametrize("action_field", ["stop_action", "take_action"])
async def test_extreme_action_price_returns_4xx_not_500(
    api_client: AsyncClient,
    trading_agent: GateFixture,
    monkeypatch,
    action_field: str,
) -> None:
    _pin_continuous_session(monkeypatch)
    monkeypatch.setattr(app.state.trading, "market", FakeMarket(_fresh_quote(), _book()))
    await _seed_security()

    before = await _account_state(trading_agent.account_id)
    rejected_before = await _rejected_count(trading_agent.agent_id)

    response = await api_client.post(
        "/api/v1/order",
        headers=_owner_headers(trading_agent),
        json={
            "code": CODE,
            "side": "buy",
            "price": 10,
            "qty": 100,
            "reason": "protect action 极端价",
            "protect": {
                "stop_loss_price": "9.50",
                action_field: {"type": "limit", "price": "1e100"},
            },
        },
    )

    assert response.status_code == 422, response.text
    data = response.json()["data"]
    assert data["code"] == "trigger.price_invalid", response.text
    assert data["detail"]["field"] == f"{action_field}.price"
    # REST 经 pydantic Decimal 解析，原值会规范成 "1E+100"；按数值比较。
    assert Decimal(data["detail"]["value"]) == Decimal("1e100")

    after = await _account_state(trading_agent.account_id)
    assert after == before, "拒单不得产生订单/触发单/成交或改动资金"
    assert before["frozen_cash"] == Decimal("0.00")
    assert before["oms_order"] == 0
    assert await _rejected_count(trading_agent.agent_id) == rejected_before + 1


async def test_quote_that_quantizes_to_zero_returns_quote_missing(
    api_client: AsyncClient,
    trading_agent: GateFixture,
    monkeypatch,
) -> None:
    """现价 0.004 量化到分是 0.00：pct 腿也应 422 `quote.missing`，不是 500。"""
    _pin_continuous_session(monkeypatch)
    monkeypatch.setattr(
        app.state.trading,
        "market",
        FakeMarket(
            _fresh_quote(
                price="0.004",
                prev_close="0.01",
                limit_up="0.011",
                limit_down="0.009",
            ),
            _book(),
        ),
    )
    await _seed_security()

    before = await _account_state(trading_agent.account_id)
    rejected_before = await _rejected_count(trading_agent.agent_id)

    response = await api_client.post(
        "/api/v1/order",
        headers=_owner_headers(trading_agent),
        json={
            "code": CODE,
            "side": "buy",
            "price": 0.01,
            "qty": 100,
            "reason": "量化现价为 0",
            "protect": {"stop_loss_pct": "-5"},
        },
    )

    assert response.status_code == 422, response.text
    assert response.json()["data"]["code"] == "quote.missing", response.text
    assert await _account_state(trading_agent.account_id) == before
    assert await _rejected_count(trading_agent.agent_id) == rejected_before + 1