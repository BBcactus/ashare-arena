"""自动执行总开关（item 136，`agent.autoexec_enabled`）。

闸门关系：`autoexec_enabled`（总开关）→ `access`（held/full）→ 交易时段 → 账户 mandate。
item 480 起没有 auto_level 档位与每日笔数，本文件只钉住总开关：

- false + held（平台唤醒）→ 拒 `risk.autoexec_disabled`，连连续竞价都不看；
- false + full（owner 显式指令）→ 放行；
- true + held + 连续竞价 → 放行（时段由 session_window 管）；
- 撤单不经过下单用例，关着也永远放行。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import CN_TZ
from app.trading.application.autoexec_gate import CODE_AUTOEXEC_DISABLED
from app.trading.application.orders import PlaceOrderCommand, cancel_order, place_order
from tests.identity_fixtures import agent_uuid
from tests.test_trading_order_flow import (
    FakeMarket,
    _bind,
    _quote,
    _settings,
    _setup,
)

AGENT_ID = agent_uuid(2)

NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)  # 周四 10:00，连续竞价
TODAY = date(2026, 11, 19)


def _cmd(*, agent_id: UUID = AGENT_ID, access: str = "held") -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code="600000",
        side="buy",
        price=Decimal("10.00"),
        qty=100,
        agent_id=agent_id,
        session_access=access,
        session_id="run-1" if access == "held" else None,
    )


def _repo(*, enabled: bool):
    repo, _ = _setup()
    _bind(repo, AGENT_ID)
    repo.agent_autoexec[AGENT_ID] = enabled
    return repo, FakeMarket(replace(_quote(), as_of=NOW, trade_date=TODAY))


@pytest.mark.asyncio
async def test_disabled_held_rejected_with_autoexec_code():
    repo, market = _repo(enabled=False)

    with pytest.raises(Forbidden) as exc:
        await place_order(repo, market, _settings(), _cmd(), now=NOW)

    assert exc.value.code == CODE_AUTOEXEC_DISABLED
    assert repo.orders == {}
    rejected = [a for a in repo.audits if a.action == "place_order" and a.result == "rejected"]
    assert rejected and rejected[-1].detail["error"] == CODE_AUTOEXEC_DISABLED


@pytest.mark.asyncio
async def test_disabled_owner_full_is_allowed():
    """owner 显式指令（full）不受总开关影响：关掉自动执行 ≠ agent 完全不能用。"""
    repo, market = _repo(enabled=False)

    result = await place_order(
        repo, market, _settings(), _cmd(access="full"), now=NOW
    )

    assert result.fact["status"] == "submitted"
    assert len(repo.orders) == 1


@pytest.mark.asyncio
async def test_enabled_held_l2_in_continuous_session_is_allowed():
    repo, market = _repo(enabled=True)

    result = await place_order(repo, market, _settings(), _cmd(), now=NOW)

    assert result.fact["status"] == "submitted"
    assert len(repo.orders) == 1


@pytest.mark.asyncio
async def test_cancel_is_never_blocked_by_autoexec_switch():
    """关掉自动执行后撤单仍可做——风控告警下的止损手段不能被总开关拦住。"""
    repo, market = _repo(enabled=True)
    result = await place_order(repo, market, _settings(), _cmd(access="full"), now=NOW)
    order_id = result.fact["id"]

    repo.agent_autoexec[AGENT_ID] = False
    await cancel_order(repo, _settings(), order_id, agent_id=AGENT_ID, now=NOW)

    assert repo.orders[order_id].status.value == "cancelled"
