"""`GET /api/v1/admin/accounts/{id}/triggers`：后台只读条件单/保护单。

口径与同目录 positions/orders/trades 一致：admin 按账户 id 直接取户（不受绑定约束），
账户不存在 404 `account.not_found`，状态白名单非法 422 `trigger.status_invalid`；
**只读**——后台不做代撤，撤销仍走 agent 通道 `/trigger/{id}/cancel`。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.core.config import Settings
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.trading_rules import Side
from app.trading.api import admin_account_routes
from app.trading.application import portfolio as portfolio_uc
from app.trading.domain.models import Account
from app.trading.domain.trigger import OrderTrigger, TriggerKind, TriggerStatus
from tests.identity_fixtures import account_uuid

ACCOUNT_ID = account_uuid(1)
AGENT_ID = account_uuid(7)


def _account() -> Account:
    return Account(
        id=ACCOUNT_ID,
        principal_id=account_uuid(1),
        name="保护单账户",
        currency="CNY",
        initial_capital=Decimal(1000000),
        cash=Decimal(1000000),
        frozen_cash=Decimal(0),
        source="admin",
    )


def _trigger() -> OrderTrigger:
    return OrderTrigger(
        id=11,
        account_id=ACCOUNT_ID,
        agent_id=AGENT_ID,
        code="600000",
        side=Side.SELL,
        kind=TriggerKind.OCO_STOP,
        status=TriggerStatus.ARMED,
        qty=1000,
        reserved_qty=1000,
        trigger_spec={"field": "price", "op": "lte", "value": "9.50"},
        action_spec={"side": "sell", "order_type": "market", "qty": 1000},
        oco_group=UUID("22222222-2222-2222-2222-222222222222"),
        reason="保护 600000 持仓",
    )


class FakeRepo:
    def __init__(self, *, with_account: bool = True, with_trigger: bool = True) -> None:
        self.account = _account() if with_account else None
        self.triggers = [_trigger()] if with_trigger else []

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        return self.account if self.account is not None and self.account.id == account_id else None

    async def list_triggers_by_account(self, account_id, *, statuses=None, limit: int = 100):
        rows = [t for t in self.triggers if account_id == t.account_id]
        if statuses:
            wanted = {str(s) for s in statuses}
            rows = [t for t in rows if str(t.status) in wanted]
        return rows[:limit]


def _container(repo: FakeRepo) -> SimpleNamespace:
    @asynccontextmanager
    async def repo_scope():
        yield repo

    return SimpleNamespace(
        repo_scope=repo_scope,
        settings=Settings(dev_principal_id=account_uuid(1)),
        market=object(),
    )


async def _call(repo: FakeRepo, *, status: list[str] | None = None, limit: int = 100):
    return await admin_account_routes.admin_account_triggers(
        request=SimpleNamespace(),
        account_id=ACCOUNT_ID,
        admin=SimpleNamespace(),
        status=status,
        limit=limit,
    )


async def test_lists_triggers_of_target_account(monkeypatch):
    monkeypatch.setattr(admin_account_routes, "_container", lambda _request: _container(FakeRepo()))

    envelope = await _call(FakeRepo())

    fact = envelope["data"]["fact"]
    assert fact["account_id"] == str(ACCOUNT_ID)
    assert fact["count"] == 1
    item = fact["items"][0]
    assert item["trigger_id"] == 11
    assert item["status"] == "armed"
    assert item["stop_price"] == "9.50"  # lte 投影成 stop_price
    assert item["take_profit_price"] is None
    assert item["oco_group"] is not None


async def test_filters_by_status(monkeypatch):
    monkeypatch.setattr(admin_account_routes, "_container", lambda _request: _container(FakeRepo()))

    envelope = await _call(FakeRepo(), status=["filled"])

    assert envelope["data"]["fact"]["count"] == 0


async def test_rejects_unknown_status(monkeypatch):
    called = False

    def _boom(_request):
        nonlocal called
        called = True
        return _container(FakeRepo())

    monkeypatch.setattr(admin_account_routes, "_container", _boom)

    with pytest.raises(InvalidArgument) as exc:
        await _call(FakeRepo(), status=["waiting"])
    assert exc.value.code == "trigger.status_invalid"
    # 状态校验在取容器之前，非法请求不会碰库。
    assert called is False


async def test_missing_account_is_404(monkeypatch):
    repo = FakeRepo(with_account=False)
    monkeypatch.setattr(admin_account_routes, "_container", lambda _request: _container(repo))

    with pytest.raises(NotFound) as exc:
        await _call(repo)
    assert exc.value.code == "account.not_found"


async def test_portfolio_list_triggers_accepts_preset_account():
    """`account=` 直通分支：admin 侧已校验归属时不走 agent 绑定解析。"""
    repo = FakeRepo()

    result = await portfolio_uc.list_triggers(
        repo, Settings(dev_principal_id=account_uuid(1)), account=_account()
    )

    assert result.fact["count"] == 1
    assert result.fact["items"][0]["trigger_id"] == 11
    assert result.fact["account_name"] == "保护单账户"
