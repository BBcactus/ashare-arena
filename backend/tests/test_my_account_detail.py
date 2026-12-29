"""用户侧账户详情 `GET /my/accounts/{account_id}`。

覆盖四点口径（任务 2026-11-23）：
1. 归属：别人的账户与不存在的账户**同码** 404 `account.not_found`（防枚举）；
2. 归档：已归档账户照常返回（详情页要显示「已归档」标记），不过滤；
3. 估值：市值按最新行情重估，行情缺失退回持仓快照价并记 `{code}:quote.missing`；
4. 计数：`activity` 四表行数 + 合计（真库用例；worktree 连不上库时 skip）。
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.shared.kernel.errors import DataUnavailable, NotFound
from app.shared.kernel.time import CN_TZ
from app.trading.api import binding_routes
from app.trading.api.binding_routes import my_account_detail
from app.trading.domain.breaker import Breaker
from app.trading.domain.models import Account, AccountBinding, Position, QuoteView

# --------------------------------------------------------------------------- 假件


class FakeRepo:
    """只实现详情用例碰到的仓储方法；`session` 只是给 `_my_principals` 占位。"""

    def __init__(self) -> None:
        self.session = None
        self.accounts: dict[int, Account] = {}
        self.positions: dict[int, list[Position]] = {}
        self.bindings: dict[int, list[AccountBinding]] = {}
        self.activity: dict[int, dict[str, int]] = {}
        # D2：playbook_id → key；agent_id → 主打法 key（缺省 = 没配 / 已删）
        self.playbook_keys: dict[int, str] = {}
        self.agent_playbooks: dict[int, str] = {}
        # item 385：详情/列表会带当日生效的日亏损熔断（缺省 = 没有熔断）
        self.breakers: dict[tuple[int, date], Breaker] = {}

    async def get_account(self, account_id: int, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def get_breaker(self, account_id: int, day, *, kind=None):
        return self.breakers.get((account_id, day))

    async def list_positions(self, account_id: int) -> list[Position]:
        return self.positions.get(account_id, [])

    async def list_bindings_by_account(self, account_id: int, *, active_only: bool = True):
        return self.bindings.get(account_id, [])

    async def list_accounts_by_principal(
        self, principal_id: int, *, include_archived: bool = False
    ) -> list[Account]:
        return [
            account
            for account in self.accounts.values()
            if account.principal_id == principal_id
            and (include_archived or not account.archived)
        ]

    async def list_bindings_by_agent(self, agent_id: int, *, active_only: bool = True):
        return [
            binding
            for bindings in self.bindings.values()
            for binding in bindings
            if binding.agent_id == agent_id
        ]

    async def count_account_activity(self, account_id: int) -> dict[str, int]:
        return self.activity.get(
            account_id,
            {"orders": 0, "trades": 0, "ledger": 0, "positions": 0, "total": 0},
        )

    async def playbook_key_by_id(self, playbook_id: int) -> str | None:
        return self.playbook_keys.get(playbook_id)

    async def agent_playbook_key(self, agent_id: int) -> str | None:
        return self.agent_playbooks.get(agent_id)


class FakeMarket:
    """只有 `quotes` 整体失败时 `_quote_map` 才走逐只兜底并报缺口，和真实适配器一致。"""

    def __init__(
        self, quotes: dict[str, QuoteView] | None = None, *, batch_fails: bool = False
    ) -> None:
        self._quotes = quotes or {}
        self._batch_fails = batch_fails

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        if self._batch_fails:
            raise DataUnavailable("批量行情不可用")
        return {code: self._quotes[code] for code in codes if code in self._quotes}

    async def quote(self, code: str) -> QuoteView:
        if code not in self._quotes:
            raise DataUnavailable(f"{code} 无行情")
        return self._quotes[code]


class FakeContainer:
    def __init__(self, repo: FakeRepo, market: FakeMarket) -> None:
        self.repo = repo
        self.market = market

    @asynccontextmanager
    async def repo_scope(self):
        yield self.repo


def _request(container: FakeContainer) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/my/accounts/1",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
            "app": SimpleNamespace(state=SimpleNamespace(trading=container)),
        }
    )


def _user(principal_id: int = 1):
    return SimpleNamespace(
        principal_id=principal_id,
        user=SimpleNamespace(id=1),
        username="alice",
    )


def _allow(monkeypatch: pytest.MonkeyPatch, principals: set[int]) -> None:
    async def fake_my_principals(session, user):
        return principals

    monkeypatch.setattr(binding_routes, "_my_principals", fake_my_principals)


def _account(
    *,
    account_id: int = 1,
    principal_id: int = 1,
    archived_at: datetime | None = None,
    cash: str = "90000.00",
    playbook_id: int | None = None,
) -> Account:
    return Account(
        id=account_id,
        principal_id=principal_id,
        name=f"账户 #{account_id}",
        initial_capital=Decimal("100000.00"),
        cash=Decimal(cash),
        withdrawable_cash=Decimal(cash),
        archived_at=archived_at,
        playbook_id=playbook_id,
    )


def _quote(code: str, price: str) -> QuoteView:
    return QuoteView(
        code=code,
        name="测试股",
        price=Decimal(price),
        prev_close=Decimal(price),
        limit_up=Decimal(price),
        limit_down=Decimal(price),
        as_of=datetime(2026, 11, 21, 15, 0, tzinfo=CN_TZ),
        ingested_at=datetime(2026, 11, 21, 15, 5, tzinfo=CN_TZ),
        trade_date=datetime(2026, 11, 21).date(),
    )


# --------------------------------------------------------------------------- 路由


@pytest.mark.asyncio
async def test_own_account_returns_detail(monkeypatch) -> None:
    repo = FakeRepo()
    repo.accounts[1] = _account()
    repo.positions[1] = [
        Position(account_id=1, code="600000", qty_total=100, last_price=Decimal("10.00"))
    ]
    repo.bindings[1] = [
        AccountBinding(id=3, agent_id=7, account_id=1, is_default=True)
    ]
    _allow(monkeypatch, {1})

    payload = await my_account_detail(
        _user(1), _request(FakeContainer(repo, FakeMarket(batch_fails=True))), 1
    )
    assert payload["code"] == 0
    data = payload["data"]
    assert data["account_id"] == 1
    assert data["name"] == "账户 #1"
    assert data["principal_id"] == 1
    assert data["archived"] is False
    assert data["archived_at"] is None
    assert data["bound_agent_ids"] == [7]
    assert data["bound_agent_id"] == 7
    assert data["position_count"] == 1
    # 没有行情：退回 last_price 快照，并记缺口
    assert data["market_value"] == 1000.0
    assert data["equity"] == 91000.0
    assert data["total_pnl"] == -9000.0
    assert data["gaps"] == ["600000:quote.missing"]


@pytest.mark.asyncio
async def test_unbound_account_has_null_bound_agent(monkeypatch) -> None:
    repo = FakeRepo()
    repo.accounts[1] = _account()
    _allow(monkeypatch, {1})

    payload = await my_account_detail(
        _user(1), _request(FakeContainer(repo, FakeMarket())), 1
    )

    data = payload["data"]
    assert data["bound_agent_ids"] == []
    assert data["bound_agent_id"] is None
    assert data["position_count"] == 0
    assert data["market_value"] == 0.0


@pytest.mark.asyncio
async def test_position_uses_live_quote_and_skips_gap(monkeypatch) -> None:
    repo = FakeRepo()
    repo.accounts[1] = _account()
    repo.positions[1] = [
        Position(account_id=1, code="600000", qty_total=100, last_price=Decimal("10.00"))
    ]
    _allow(monkeypatch, {1})

    payload = await my_account_detail(
        _user(1),
        _request(FakeContainer(repo, FakeMarket({"600000": _quote("600000", "12.50")}))),
        1,
    )

    data = payload["data"]
    assert data["market_value"] == 1250.0
    assert data["equity"] == 91250.0
    assert data["gaps"] == []


@pytest.mark.asyncio
async def test_other_principals_account_is_404(monkeypatch) -> None:
    repo = FakeRepo()
    repo.accounts[1] = _account(principal_id=99)  # 不属于当前用户
    _allow(monkeypatch, {1})

    with pytest.raises(NotFound) as exc:
        await my_account_detail(
            _user(1), _request(FakeContainer(repo, FakeMarket())), 1
        )
    assert exc.value.code == "account.not_found"
    assert exc.value.http_status == 404


@pytest.mark.asyncio
async def test_missing_account_is_404(monkeypatch) -> None:
    _allow(monkeypatch, {1})

    with pytest.raises(NotFound) as exc:
        await my_account_detail(
            _user(1), _request(FakeContainer(FakeRepo(), FakeMarket())), 404
        )
    assert exc.value.code == "account.not_found"


@pytest.mark.asyncio
async def test_archived_account_is_still_visible(monkeypatch) -> None:
    archived_at = datetime(2026, 11, 20, 9, 30, tzinfo=CN_TZ)
    repo = FakeRepo()
    repo.accounts[1] = _account(archived_at=archived_at, cash="0.00")
    _allow(monkeypatch, {1})

    payload = await my_account_detail(
        _user(1), _request(FakeContainer(repo, FakeMarket())), 1
    )

    data = payload["data"]
    assert data["archived"] is True
    assert data["archived_at"] == archived_at.isoformat()
    # 归档账户本金仍在，权益按 0 现金 + 0 市值算
    assert data["equity"] == 0.0
    assert data["total_pnl"] == -100000.0


@pytest.mark.asyncio
async def test_activity_counts_are_passed_through(monkeypatch) -> None:
    repo = FakeRepo()
    repo.accounts[1] = _account()
    repo.activity[1] = {"orders": 2, "trades": 1, "ledger": 3, "positions": 1, "total": 7}
    _allow(monkeypatch, {1})

    payload = await my_account_detail(
        _user(1), _request(FakeContainer(repo, FakeMarket())), 1
    )

    assert payload["data"]["activity"] == {
        "orders": 2,
        "trades": 1,
        "ledger": 3,
        "positions": 1,
        "total": 7,
    }


@pytest.mark.asyncio
async def test_overview_market_value_uses_position_qty_total(monkeypatch) -> None:
    """回归：`Position` 只有 `qty_total`，没有 `qty`；汇总页曾因此 AttributeError。"""
    repo = FakeRepo()
    repo.accounts[1] = _account()
    repo.positions[1] = [
        Position(account_id=1, code="600000", qty_total=100, last_price=Decimal("10.00"))
    ]

    async def no_agents(session, user, *, include_deleted=False):
        return []

    monkeypatch.setattr(binding_routes, "_own_agents", no_agents)

    payload = await binding_routes.my_overview(
        _user(1), _request(FakeContainer(repo, FakeMarket()))
    )

    assert payload["data"]["market_value"] == 1000.0
    assert payload["data"]["equity"] == 91000.0


@pytest.mark.asyncio
async def test_agent_accounts_market_value_uses_position_qty_total(monkeypatch) -> None:
    """回归：`GET /my/agents/{id}/accounts` 同样按 `qty_total` 估值。"""
    repo = FakeRepo()
    repo.accounts[1] = _account()
    repo.positions[1] = [
        Position(account_id=1, code="600000", qty_total=100, last_price=Decimal("10.00"))
    ]
    repo.bindings[1] = [
        AccountBinding(id=3, agent_id=7, account_id=1, is_default=True)
    ]

    async def owned_agents(session, user, *, include_deleted=True):
        return [SimpleNamespace(id=7, principal_id=1)]

    monkeypatch.setattr(binding_routes, "_own_agents", owned_agents)

    payload = await binding_routes.my_agent_accounts(
        _user(1), _request(FakeContainer(repo, FakeMarket())), 7
    )

    assert payload["data"]["items"][0]["market_value"] == 1000.0


# ------------------------------------------------------------------ 生效打法字段


def _playbook_repo(
    *,
    playbook_id: int | None = None,
    account_key: str | None = None,
    agent_key: str | None = None,
) -> FakeRepo:
    """绑定 agent 7 的账户：可分别配「账户自设」与「agent 主打法」。"""
    repo = FakeRepo()
    repo.accounts[1] = _account(playbook_id=playbook_id)
    repo.bindings[1] = [
        AccountBinding(id=3, agent_id=7, account_id=1, is_default=True)
    ]
    if playbook_id is not None and account_key is not None:
        repo.playbook_keys[playbook_id] = account_key
    if agent_key is not None:
        repo.agent_playbooks[7] = agent_key
    return repo


async def _detail(repo: FakeRepo, monkeypatch: pytest.MonkeyPatch) -> dict:
    _allow(monkeypatch, {1})
    payload = await my_account_detail(
        _user(1), _request(FakeContainer(repo, FakeMarket())), 1
    )
    return payload["data"]


@pytest.mark.asyncio
async def test_detail_exposes_account_playbook(monkeypatch) -> None:
    """账户自设打法 → key 为该打法，source=account（agent 打法不参与）。"""
    repo = _playbook_repo(playbook_id=8, account_key="jieli", agent_key="daban")

    data = await _detail(repo, monkeypatch)

    assert data["playbook_id"] == 8
    assert data["playbook_key"] == "jieli"
    assert data["playbook_source"] == "account"


@pytest.mark.asyncio
async def test_detail_falls_back_to_agent_playbook(monkeypatch) -> None:
    """账户没设、agent 有主打法 → key 为 agent 打法，source=agent_fallback。"""
    repo = _playbook_repo(agent_key="daban")

    data = await _detail(repo, monkeypatch)

    assert data["playbook_id"] is None
    assert data["playbook_key"] == "daban"
    assert data["playbook_source"] == "agent_fallback"


@pytest.mark.asyncio
async def test_detail_has_no_playbook_when_neither_set(monkeypatch) -> None:
    """账户与 agent 都没有主打法 → 三者均为 null（不是「跟随 agent」）。"""
    repo = _playbook_repo()

    data = await _detail(repo, monkeypatch)

    assert data["playbook_id"] is None
    assert data["playbook_key"] is None
    assert data["playbook_source"] is None


@pytest.mark.asyncio
async def test_detail_keeps_dangling_playbook_clean(monkeypatch) -> None:
    """账户打法被删（悬空 id）→ key=null、source 仍是 account，读路径不抛错。"""
    repo = _playbook_repo(playbook_id=999, agent_key="daban")

    data = await _detail(repo, monkeypatch)

    assert data["playbook_id"] == 999
    assert data["playbook_key"] is None
    assert data["playbook_source"] == "account"


@pytest.mark.asyncio
async def test_accounts_list_exposes_effective_playbook(monkeypatch) -> None:
    """列表逐户给出生效打法：账户自设的报 account，未设的回退 agent 主打法。"""
    repo = _playbook_repo(agent_key="daban")
    repo.accounts[2] = _account(account_id=2, playbook_id=9)
    repo.playbook_keys[9] = "jieli"
    _allow(monkeypatch, {1})

    payload = await binding_routes.my_accounts(
        _user(1), _request(FakeContainer(repo, FakeMarket())), include_archived=False
    )

    items = {item["account_id"]: item for item in payload["data"]["items"]}
    assert items[1]["playbook_key"] == "daban"
    assert items[1]["playbook_source"] == "agent_fallback"
    assert items[2]["playbook_key"] == "jieli"
    assert items[2]["playbook_source"] == "account"


# --------------------------------------------------------------------------- 真库计数

async def _repository_or_skip():
    """连真库并用 ORM 造一批行；连不上 / 迁移没应用就 skip（worktree 默认没有 `.env`）。"""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import settings
    from app.trading.infrastructure.sql_repository import SqlTradingRepository

    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            tables = await conn.scalar(
                text(
                    "select to_regclass('oms_position') is not null "
                    "and to_regclass('oms_order') is not null "
                    "and to_regclass('oms_trade') is not null "
                    "and to_regclass('oms_ledger') is not null "
                    "and to_regclass('capital_account') is not null"
                )
            )
            if not tables:
                pytest.skip("真库缺少交易表（迁移没应用）：计数用例跳过")
    except Exception as exc:  # noqa: BLE001 - 连不上是环境问题，skip 而不是红
        await engine.dispose()
        pytest.skip(f"连不上真库（{type(exc).__name__}）：计数用例跳过")

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, session_factory, SqlTradingRepository


@pytest.mark.asyncio
async def test_activity_counts_match_real_rows() -> None:
    from app.identity.infrastructure.models import Principal
    from app.trading.infrastructure.models import (
        CapitalAccount,
        OmsLedger,
        OmsOrder,
        OmsPosition,
        OmsTrade,
    )

    engine, session_factory, repository_cls = await _repository_or_skip()
    try:
        async with session_factory() as session:
            # 用随机 principal 避开开发库里真实的账户，事务结束统一回滚。
            # principal_id 是外键，必须先造主体行，否则真库上直接 IntegrityError
            # （worktree 连不上库时这条用例 skip，所以只有开发库会暴露）。
            principal = Principal(
                kind="user", display_name=f"test-{uuid.uuid4().hex[:8]}"
            )
            session.add(principal)
            await session.flush()

            account = CapitalAccount(
                principal_id=principal.id,
                name=f"测试账户 {uuid.uuid4().hex[:6]}",
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("100000.00"),
            )
            session.add(account)
            await session.flush()

            code = "600000"
            orders = [
                OmsOrder(
                    account_id=account.id,
                    code=code,
                    side="buy",
                    price=Decimal("10.00"),
                    qty=100,
                )
                for _ in range(2)
            ]
            session.add_all(orders)
            await session.flush()

            session.add(
                OmsTrade(
                    order_id=orders[0].id,
                    account_id=account.id,
                    code=code,
                    side="buy",
                    price=Decimal("10.00"),
                    qty=100,
                    amount=Decimal("1000.00"),
                    fee=Decimal("5.00"),
                    commission=Decimal("5.00"),
                    stamp_tax=Decimal("0.00"),
                    transfer_fee=Decimal("0.00"),
                )
            )
            session.add_all(
                [
                    OmsLedger(
                        account_id=account.id,
                        trade_date=datetime(2026, 11, 20).date(),
                        type="fee",
                        delta_cash=Decimal("-5.00"),
                        balance_after=Decimal("99995.00"),
                    )
                    for _ in range(3)
                ]
            )
            session.add(
                OmsPosition(
                    account_id=account.id,
                    code=code,
                    qty_total=100,
                    qty_available=100,
                    cost_price=Decimal("10.0000"),
                    last_price=Decimal("10.000"),
                )
            )
            await session.flush()

            counts = await repository_cls(session).count_account_activity(account.id)

            assert counts == {
                "orders": 2,
                "trades": 1,
                "ledger": 3,
                "positions": 1,
                "total": 7,
            }
            await session.rollback()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("opening,expected", [("100000.00", -5000.0), ("94000.00", 1000.0), (None, None)])
def test_today_pnl_is_equity_minus_day_start(opening, expected) -> None:
    account = _account(cash="90000.00")
    account.day_start_equity = Decimal(opening) if opening is not None else None
    payload = binding_routes._account_payload(account, market_value=Decimal("5000.00"))
    assert payload["today_pnl"] == expected
    assert payload["total_pnl"] == -5000.0


async def test_account_list_exposes_today_pnl_and_open_position_count(monkeypatch) -> None:
    repo = _playbook_repo(agent_key="daban")
    repo.accounts[1].day_start_equity = Decimal("95000.00")
    _allow(monkeypatch, {1})
    payload = await binding_routes.my_accounts(_user(1), _request(FakeContainer(repo, FakeMarket())), include_archived=False)
    item = next(item for item in payload["data"]["items"] if item["account_id"] == 1)
    assert item["position_count"] == 0
    assert item["equity"] == 90000.0
    assert item["today_pnl"] == -5000.0
