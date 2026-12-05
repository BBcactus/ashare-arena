"""跨 agent 只读（S6）：同 owner 下互相读账户，写路径完全不动。

- `scope=self`（默认）行为不变：别人的账户一律 404 `account.not_found`；
- `scope=owner` + 同一个 `owner_user_id` → 读他人账户放行，并落
  `account.cross_agent_read` 审计（只读、不影响主流程）；
- `scope=owner` 也**跨不过 owner**：不同 owner 的账户依旧 404；
- 写路径 `orders.resolve_account` 根本不接收 scope，别人的账户依旧拒单。
"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
from starlette.testclient import TestClient

from app.core.config import Settings
from app.identity.api.deps import require_agent
from app.main import app
from app.shared.kernel.errors import NotFound
from app.trading.application import orders as order_uc
from app.trading.domain.models import Account, AccountBinding
from tests.identity_fixtures import account_uuid, agent_uuid, principal_uuid, user_uuid

URL = "/api/v1/portfolio/account"
LIST_URL = "/api/v1/portfolio/accounts"

OWNER = user_uuid(1)  # 读方 agent 的 owner
OTHER_OWNER = user_uuid(2)  # 另一个 owner


class FakeRepo:
    def __init__(self, accounts: list[Account], bindings: list[AccountBinding]) -> None:
        self.accounts = {a.id: a for a in accounts}
        self.bindings = bindings
        self.audits: list = []

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def get_account_by_principal(self, principal_id: UUID, *, for_update: bool = False):
        return next(
            (a for a in self.accounts.values() if a.principal_id == principal_id), None
        )

    async def list_bindings_by_agent(self, agent_id: UUID, *, active_only: bool = True):
        rows = [
            b
            for b in self.bindings
            if b.agent_id == agent_id and (b.revoked_at is None or not active_only)
        ]
        return sorted(rows, key=lambda b: (not b.is_default, -(b.id or 0)))

    async def list_bindings_by_owner(self, owner_user_id: UUID, *, active_only: bool = True):
        return [
            b
            for b in self.bindings
            if b.owner_user_id == owner_user_id
            and (b.revoked_at is None or not active_only)
        ]

    async def get_binding(self, agent_id: UUID, account_id: UUID, *, active_only: bool = True):
        for b in self.bindings:
            if b.agent_id == agent_id and b.account_id == account_id:
                if active_only and b.revoked_at is not None:
                    return None
                return b
        return None

    async def list_positions(self, account_id: UUID):
        return []

    async def list_triggers_by_account(self, account_id, *, statuses=None, limit: int = 100):
        return []

    async def agent_playbook_key(self, agent_id: UUID):
        """D2：账户没设主打法时 portfolio 会回退查 agent 主打法；这里没有打法。"""

    async def add_audit(self, record):
        self.audits.append(record)


class FakeContainer:
    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo
        self.settings = Settings(dev_principal_id=principal_uuid(1))
        self.market = object()

    @asynccontextmanager
    async def repo_scope(self):
        yield self.repo


# 读方 agent（#7，owner=OWNER）绑 #1；同 owner 的另一个 agent（#8）绑 #2；
# 另一个 owner 的 agent（#9）绑 #3。
IDENTITY = SimpleNamespace(
    principal=SimpleNamespace(id=principal_uuid(1)),
    agent=SimpleNamespace(id=agent_uuid(7), owner_user_id=OWNER),
)


def _account(account_id: UUID, principal_id: UUID, cash: str, name: str) -> Account:
    return Account(
        id=account_id,
        principal_id=principal_id,
        cash=Decimal(cash),
        withdrawable_cash=Decimal(cash),
        initial_capital=Decimal(cash),
        name=name,
    )


def _repo() -> FakeRepo:
    return FakeRepo(
        accounts=[
            _account(account_uuid(1), principal_uuid(1), "1000.00", "自己的户"),
            _account(account_uuid(2), principal_uuid(1), "2000.00", "同 owner 别人的户"),
            _account(account_uuid(3), principal_uuid(2), "3000.00", "另一个 owner 的户"),
        ],
        bindings=[
            AccountBinding(
                agent_id=agent_uuid(7), account_id=account_uuid(1), id=1,
                owner_user_id=OWNER, is_default=True,
            ),
            AccountBinding(
                agent_id=agent_uuid(8), account_id=account_uuid(2), id=2, owner_user_id=OWNER
            ),
            AccountBinding(
                agent_id=agent_uuid(9), account_id=account_uuid(3), id=3, owner_user_id=OTHER_OWNER
            ),
        ],
    )


@contextmanager
def _client(repo: FakeRepo):
    had_trading = hasattr(app.state, "trading")
    previous = getattr(app.state, "trading", None)
    app.state.trading = FakeContainer(repo)
    app.dependency_overrides[require_agent] = lambda: IDENTITY
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_agent, None)
        if had_trading:
            app.state.trading = previous
        else:
            del app.state.trading


# ---------------------------------------------------------------- self 默认不变


def test_self_scope_does_not_read_other_agent_account():
    """默认（self）读同 owner 下别人的账户 → 仍然 404，行为不能变。"""
    repo = _repo()
    with _client(repo) as client:
        response = client.get(URL, params={"account_id": str(account_uuid(2))})

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "account.not_found"
    assert repo.audits == []


# ---------------------------------------------------------------- owner 读他人账户


def test_owner_scope_reads_same_owner_other_agent_account():
    """`scope=owner` + 同 owner → 读他人账户成功，并落跨 agent 只读审计。"""
    repo = _repo()
    with _client(repo) as client:
        response = client.get(
            URL, params={"account_id": str(account_uuid(2)), "scope": "owner"}
        )

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    assert fact["id"] == str(account_uuid(2))
    assert fact["cash"] == "2000.00"
    assert len(repo.audits) == 1
    audit = repo.audits[0]
    assert audit.action == "account.cross_agent_read"
    assert audit.detail["reader_agent_id"] == str(agent_uuid(7))
    assert audit.detail["target_agent_id"] == str(agent_uuid(8))
    assert audit.detail["account_id"] == str(account_uuid(2))
    assert audit.detail["tool"] == "account_query"


def test_owner_scope_cannot_cross_owner():
    """`scope=owner` 也跨不过 owner 边界：另一个 owner 的账户依旧 404，且不落审计。"""
    repo = _repo()
    with _client(repo) as client:
        response = client.get(
            URL, params={"account_id": str(account_uuid(3)), "scope": "owner"}
        )

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "account.not_found"
    assert repo.audits == []


def test_owner_scope_lists_own_and_same_owner_accounts_without_duplicates():
    """`/portfolio/accounts?scope=owner` 列出自己 + 同 owner 其他 agent 的账户，跨 owner 不出现。"""
    repo = _repo()
    with _client(repo) as client:
        response = client.get(LIST_URL, params={"scope": "owner"})

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    ids = [item["account_id"] for item in fact["items"]]
    assert ids == [str(account_uuid(1)), str(account_uuid(2))]  # 去重、按默认户优先
    assert str(account_uuid(3)) not in ids
    # 只对「别人的户」落审计，自己的户不落。
    audited_accounts = {a.detail["account_id"] for a in repo.audits}
    assert audited_accounts == {str(account_uuid(2))}


# ---------------------------------------------------------------- 写路径不受 scope 影响


@pytest.mark.asyncio
async def test_write_path_resolve_account_rejects_other_agent_regardless_of_scope():
    """写路径 `resolve_account` 根本不接收 scope：别人的账户一律 NotFound（两道闸门不动）。"""
    repo = _repo()
    settings = Settings(dev_principal_id=principal_uuid(1))

    with pytest.raises(NotFound):
        await order_uc.resolve_account(
            repo,
            settings,
            principal_uuid(1),
            agent_id=agent_uuid(7),
            account_id=account_uuid(2),  # 同 owner 别人的户
        )
    # 写路径不落跨 agent 只读审计（只读才落）。
    assert repo.audits == []


def test_write_route_rejects_unknown_scope_query_param():
    """下单路由不接受 `scope` 参数 → 422（scope 只存在于读路径）。"""
    repo = _repo()
    with _client(repo) as client:
        response = client.post(
            "/api/v1/order",
            params={"scope": "owner"},
            json={"code": "600000", "side": "buy", "price": "10.00", "qty": 100, "reason": "x"},
        )

    assert response.status_code == 422
