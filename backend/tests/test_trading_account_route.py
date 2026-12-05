"""`GET /api/v1/portfolio/account` 的账户解析口径（默认 / 显式 / 他人）。

路由把 `account_id` 透传给 `portfolio.get_account` → `orders.resolve_account`：
- 不传 → 走该 agent 的**个人**默认户（item 159/376；比赛户永不兜底，没有个人户就 422
  `account.required`）；
- 传了绑定过的账户 → 返回该账户（下单面板的可用资金必须与账户详情一致）；
- 传了未绑定的账户 → 404 `account.not_found`，与 `/portfolio/ledger` 等同目录路由同口径。

另含 `GET /api/v1/portfolio/accounts`（账户维度列表）：只列自己绑的，别人的压根不出现。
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
from app.trading.domain.models import Account, AccountBinding
from tests.identity_fixtures import account_uuid, agent_uuid, principal_uuid

URL = "/api/v1/portfolio/account"
LIST_URL = "/api/v1/portfolio/accounts"


class FakeRepo:
    def __init__(self, accounts: list[Account], bindings: list[AccountBinding]) -> None:
        self.accounts = {a.id: a for a in accounts}
        self.bindings = bindings

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def list_triggers_by_account(self, account_id, *, statuses=None, limit: int = 100):
        return []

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

    async def get_binding(self, agent_id: UUID, account_id: UUID, *, active_only: bool = True):
        for b in self.bindings:
            if b.agent_id == agent_id and b.account_id == account_id:
                if active_only and b.revoked_at is not None:
                    return None
                return b
        return None

    async def list_positions(self, account_id: UUID):
        return []

    async def agent_playbook_key(self, agent_id: UUID):
        """D2：账户没设主打法时 portfolio 会回退查 agent 主打法；这里没有打法。"""


class FakeContainer:
    """只带 `get_account` 用到的依赖：无持仓时不会碰行情。"""

    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo
        self.settings = Settings(dev_principal_id=principal_uuid(1))
        self.market = object()

    @asynccontextmanager
    async def repo_scope(self):
        yield self.repo


IDENTITY = SimpleNamespace(
    principal=SimpleNamespace(id=principal_uuid(1)),
    agent=SimpleNamespace(id=agent_uuid(7), owner_user_id=None),
)


def _account(
    account_id: UUID,
    principal_id: UUID,
    cash: str,
    name: str,
    *,
    source: str = "personal",
    contest_id: int | None = None,
) -> Account:
    return Account(
        id=account_id,
        principal_id=principal_id,
        cash=Decimal(cash),
        withdrawable_cash=Decimal(cash),
        initial_capital=Decimal(cash),
        name=name,
        source=source,
        contest_id=contest_id,
    )


@contextmanager
def _client(repo: FakeRepo):
    """把假仓储挂到 app.state，并替换 agent 身份依赖（每个用例独立一份，互不污染）。"""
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


@pytest.fixture
def client():
    repo = FakeRepo(
        accounts=[
            _account(account_uuid(1), principal_uuid(1), "1000.00", "默认户"),
            _account(account_uuid(2), principal_uuid(1), "2500.00", "第二户"),
            _account(account_uuid(3), principal_uuid(2), "9999.00", "别人的户"),
        ],
        bindings=[
            AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(1), id=1, is_default=True),
            AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(2), id=2),
        ],
    )
    with _client(repo) as test_client:
        yield test_client


def test_default_account_when_account_id_omitted(client: TestClient):
    """不传 `account_id` → 仍走默认绑定（行为不能变）。"""
    response = client.get(URL)

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    assert fact["id"] == str(account_uuid(1))
    assert fact["cash"] == "1000.00"


def test_explicit_bound_account(client: TestClient):
    """传绑定过的账户 → 返回该账户自己的资金。"""
    response = client.get(URL, params={"account_id": str(account_uuid(2))})

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    assert fact["id"] == str(account_uuid(2))
    assert fact["cash"] == "2500.00"


def test_other_agents_account_is_404(client: TestClient):
    """传未绑定的账户 → 404 `account.not_found`（与其它按账户查询的路由同口径）。"""
    response = client.get(URL, params={"account_id": str(account_uuid(3))})

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "account.not_found"


# ---------------------------------------------------------------- 默认户口径（item 159）


def _default_repo() -> FakeRepo:
    """个人户 #1 绑定更晚、且 `is_default=False`；比赛户 #2 是 `is_default=True`。

    仓库按 `is_default` 倒序给绑定，`bindings[0]` 会是比赛户——正好能证明「默认户
    个人优先」不是靠数据顺序碰巧成立。
    """
    return FakeRepo(
        accounts=[
            _account(account_uuid(1), principal_uuid(1), "200000.00", "个人户"),
            _account(account_uuid(2), principal_uuid(1), "100000.00", "比赛户", source="contest", contest_id=1),
        ],
        bindings=[
            AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(2), id=1, is_default=True),
            AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(1), id=2),
        ],
    )


def test_default_account_prefers_personal_even_when_contest_is_default():
    """不传 account_id → 落在**个人户**（不是仓库给的第一条绑定）。"""
    with _client(_default_repo()) as client:
        response = client.get(URL)

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    assert fact["id"] == str(account_uuid(1))
    assert fact["source"] == "personal"


def test_no_personal_account_requires_explicit_account_id():
    """只绑了比赛户 → 不传 account_id 报 422 `account.required`，不再落到比赛户（item 376）。

    比赛账户仍可交易，但必须显式传 account_id；隐式兜底会把没打算换户的下单/查询
    送进比赛账户，甚至送进刚报名的另一场。
    """
    repo = FakeRepo(
        accounts=[_account(account_uuid(2), principal_uuid(1), "100000.00", "比赛户", source="contest", contest_id=1)],
        bindings=[AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(2), id=1)],
    )
    with _client(repo) as client:
        default_response = client.get(URL)
        explicit_response = client.get(URL, params={"account_id": str(account_uuid(2))})

    assert default_response.status_code == 422
    body = default_response.json()["data"]
    assert body["code"] == "account.required"
    assert body["detail"]["account_ids"] == [str(account_uuid(2))]
    # 显式传就能用，比赛账户本身没有被禁用
    assert explicit_response.status_code == 200
    fact = explicit_response.json()["data"]["fact"]
    assert fact["id"] == str(account_uuid(2))
    assert fact["source"] == "contest"


def test_accounts_list_marks_no_default_when_only_contest_accounts():
    """列表接口不能因为「没有个人户」而 500：全部 is_default=False，让 agent 自己选。"""
    repo = FakeRepo(
        accounts=[_account(account_uuid(2), principal_uuid(1), "100000.00", "比赛户", source="contest", contest_id=1)],
        bindings=[AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(2), id=1)],
    )
    with _client(repo) as client:
        response = client.get(LIST_URL)

    assert response.status_code == 200
    items = response.json()["data"]["fact"]["items"]
    assert [item["account_id"] for item in items] == [str(account_uuid(2))]
    assert items[0]["is_default"] is False


# ---------------------------------------------------------------- 账户维度列表


def test_accounts_route_only_lists_own_bindings():
    """`/portfolio/accounts` 只列自己绑的：别人的账户**压根不出现**（不是 403）。"""
    repo = _default_repo()
    repo.accounts[account_uuid(3)] = _account(account_uuid(3), principal_uuid(2), "9999.00", "别人的户")
    with _client(repo) as client:
        response = client.get(LIST_URL)

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    assert fact["count"] == 2
    assert {item["account_id"] for item in fact["items"]} == {str(account_uuid(1)), str(account_uuid(2))}
    assert all(item["account_id"] != str(account_uuid(3)) for item in fact["items"])


def test_accounts_route_marks_default_and_reads_source_contest_id():
    """`is_default` 标在个人户上；比赛户带 `contest_id`，资金/持仓数一并给出。"""
    with _client(_default_repo()) as client:
        response = client.get(LIST_URL)

    items = {item["account_id"]: item for item in response.json()["data"]["fact"]["items"]}
    assert items[str(account_uuid(1))]["is_default"] is True
    assert items[str(account_uuid(1))]["source"] == "personal"
    assert items[str(account_uuid(1))]["contest_id"] is None
    assert items[str(account_uuid(1))]["cash"] == "200000.00"
    assert items[str(account_uuid(1))]["equity"] == "200000.00"
    assert items[str(account_uuid(1))]["position_count"] == 0
    assert items[str(account_uuid(2))]["is_default"] is False
    assert items[str(account_uuid(2))]["source"] == "contest"
    assert items[str(account_uuid(2))]["contest_id"] == 1


def test_accounts_route_requires_binding():
    """没绑过任何账户 → 404 `account.not_bound`（不是空列表：空列表会被当成「没有账户」）。"""
    repo = FakeRepo(
        accounts=[_account(account_uuid(1), principal_uuid(1), "1000.00", "个人户")],
        bindings=[],
    )
    with _client(repo) as client:
        response = client.get(LIST_URL)

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "account.not_bound"


# ---------------------------------------------------------------- 响应回显账户维度


def test_position_response_echoes_account_dimension():
    """持仓响应回显 account_id/account_name/source：agent 每笔都知道自己在哪个户上。"""
    with _client(_default_repo()) as client:
        response = client.get("/api/v1/portfolio/position")

    assert response.status_code == 200
    fact = response.json()["data"]["fact"]
    assert fact["account_id"] == str(account_uuid(1))
    assert fact["account_name"] == "个人户"
    assert fact["source"] == "personal"
    assert fact["items"] == []
    assert fact["count"] == 0


def test_account_response_echoes_account_name():
    """资金响应带 `account_name`（与 account_id/source 一起构成账户维度回显）。"""
    with _client(_default_repo()) as client:
        response = client.get(URL)

    fact = response.json()["data"]["fact"]
    assert fact["account_id"] == str(account_uuid(1))
    assert fact["account_name"] == "个人户"
    assert fact["source"] == "personal"
