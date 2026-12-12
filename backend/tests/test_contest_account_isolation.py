"""比赛账户硬隔离：一场比赛一个 agent 一个账户，不复用个人账户。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal

from app.competition.infrastructure import adapters
from app.competition.infrastructure.adapters import TradingAccountAdapter
from app.trading.application.liquidation import LiquidatedPosition, LiquidateOutcome
from app.trading.domain.models import Account, AccountBinding


class FakeRepo:
    def __init__(self) -> None:
        self.accounts: dict[int, Account] = {}
        self.bindings: list[AccountBinding] = []
        self._next = 1
        self.commits = 0

    def add_personal(self, principal_id: int, account_id: int = 99) -> Account:
        account = Account(
            id=account_id,
            principal_id=principal_id,
            initial_capital=Decimal("100000.00"),
            cash=Decimal("100000.00"),
            withdrawable_cash=Decimal("100000.00"),
        )
        self.accounts[account_id] = account
        self._next = max(self._next, account_id + 1)
        return account

    def bind(self, agent_id: int, account_id: int, *, is_default: bool) -> None:
        self.bindings.append(
            AccountBinding(
                id=len(self.bindings) + 1,
                agent_id=agent_id,
                account_id=account_id,
                is_default=is_default,
                source="user",
            )
        )

    async def get_contest_account(
        self, contest_id: int, agent_id: int, *, for_update: bool = False
    ) -> Account | None:
        return next(
            (
                a
                for a in self.accounts.values()
                if a.contest_id == contest_id and a.owner_agent_id == agent_id
            ),
            None,
        )

    async def get_account_by_principal(
        self, principal_id: int, *, for_update: bool = False
    ) -> Account | None:
        return next(
            (
                a
                for a in sorted(self.accounts.values(), key=lambda x: x.id or 0, reverse=True)
                if a.principal_id == principal_id and not a.archived and a.contest_id is None
            ),
            None,
        )

    async def add_account(self, account: Account) -> Account:
        account.id = self._next
        self._next += 1
        self.accounts[account.id] = account
        return account

    async def get_binding(self, agent_id: int, account_id: int) -> AccountBinding | None:
        return next(
            (b for b in self.bindings if b.agent_id == agent_id and b.account_id == account_id),
            None,
        )

    async def list_bindings_by_agent(self, agent_id: int) -> list[AccountBinding]:
        return [b for b in self.bindings if b.agent_id == agent_id]

    async def clear_default_binding(
        self, agent_id: int, *, except_binding_id: int | None = None
    ) -> None:
        for index, binding in enumerate(self.bindings):
            if binding.agent_id != agent_id or binding.id == except_binding_id:
                continue
            self.bindings[index] = replace(binding, is_default=False)

    async def agent_owner_user_id(self, agent_id: int) -> int | None:
        """单测不连 identity 表：owner 回填的正确性由真库用例覆盖。"""
        return None

    async def add_binding(self, binding: AccountBinding) -> AccountBinding:
        binding = replace(binding, id=len(self.bindings) + 1)
        self.bindings.append(binding)
        return binding

    async def commit(self) -> None:
        self.commits += 1


def _adapter(repo: FakeRepo, monkeypatch) -> TradingAccountAdapter:
    @asynccontextmanager
    async def scope() -> AsyncIterator[FakeRepo]:
        yield repo

    monkeypatch.setattr(adapters, "trading_repo_scope", scope)
    return TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]


async def test_contest_account_is_new_and_not_personal(monkeypatch) -> None:
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    adapter = _adapter(repo, monkeypatch)

    account_id = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2, contest_id=5)

    assert account_id != 99
    account = repo.accounts[account_id]
    assert account.source == "contest"
    assert (account.contest_id, account.owner_agent_id) == (5, 2)
    assert account.withdrawable_cash == Decimal("0.00")
    assert account.cash == Decimal("100000.00")
    # 比赛账户自动绑定但**不设默认**（item 376）：默认位只留给个人账户，
    # 操作比赛户必须显式传 account_id，否则下单会悄悄落到刚报名的比赛户。
    binding = repo.bindings[-1]
    assert (binding.account_id, binding.is_default, binding.source) == (account_id, False, "contest")


async def test_same_agent_and_contest_reuses_one_account(monkeypatch) -> None:
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    adapter = _adapter(repo, monkeypatch)

    first = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2, contest_id=5)
    second = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2, contest_id=5)

    assert first == second
    contest_accounts = [a for a in repo.accounts.values() if a.contest_id == 5]
    assert len(contest_accounts) == 1
    assert len(repo.bindings) == 1


async def test_each_agent_gets_its_own_account_in_same_contest(monkeypatch) -> None:
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    adapter = _adapter(repo, monkeypatch)

    first = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2, contest_id=5)
    second = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=3, contest_id=5)

    assert first != second


async def test_contest_binding_keeps_personal_default(monkeypatch) -> None:
    """报名不会抢走默认位：个人户仍是默认，比赛户 is_default=False（item 376）。"""
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    repo.bind(agent_id=2, account_id=99, is_default=True)
    adapter = _adapter(repo, monkeypatch)

    contest_id = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2, contest_id=5)

    personal = next(b for b in repo.bindings if b.account_id == 99)
    contest = next(b for b in repo.bindings if b.account_id == contest_id)
    assert personal.is_default is True
    assert contest.is_default is False


async def test_without_contest_context_keeps_legacy_behavior(monkeypatch) -> None:
    """非比赛调用（缺 contest_id）仍取现有账户，兼容旧路径。"""
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    adapter = _adapter(repo, monkeypatch)

    account_id = await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2)

    assert account_id == 99


def test_sync_withdrawable_keeps_contest_account_at_zero() -> None:
    personal = Account(id=1, principal_id=1, cash=Decimal("1200.00"))
    personal.sync_withdrawable()
    assert personal.withdrawable_cash == Decimal("1200.00")

    contest = Account(id=2, principal_id=1, cash=Decimal("1200.00"), contest_id=5)
    contest.sync_withdrawable()
    assert contest.withdrawable_cash == Decimal("0.00")


async def test_ensure_personal_account_returns_existing(monkeypatch) -> None:
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    adapter = _adapter(repo, monkeypatch)

    assert await adapter.ensure_personal_account(1) == 99
    assert len(repo.accounts) == 1


async def test_ensure_personal_account_skips_contest_account(monkeypatch) -> None:
    """个人账户口径不吃比赛账户：个人充值/汇总不会落进比赛资金池。"""
    repo = FakeRepo()
    repo.add_personal(principal_id=1, account_id=99)
    adapter = _adapter(repo, monkeypatch)
    await adapter.ensure_account(1, Decimal("100000.00"), agent_id=2, contest_id=5)

    assert await adapter.ensure_personal_account(1) == 99


async def test_ensure_personal_account_opens_zero_balance(monkeypatch) -> None:
    repo = FakeRepo()
    adapter = _adapter(repo, monkeypatch)

    account_id = await adapter.ensure_personal_account(1)

    account = repo.accounts[account_id]
    assert (account.source, account.cash, account.initial_capital) == (
        "personal",
        Decimal("0.00"),
        Decimal("0.00"),
    )
    assert account.contest_id is None


async def test_release_contest_account_liquidates_then_archives(monkeypatch) -> None:
    """收口 = 先按最新价折算（撤单 + 持仓折现），再归档（解绑 + 现金回本金池）。"""
    repo = FakeRepo()
    adapter = _adapter(repo, monkeypatch)
    calls: list[tuple[str, object]] = []
    # 第一遍折算返回真实折算结果；归档前二次收口（审计 P2-14）通常没有新敞口，返回空。
    outcomes = [
        LiquidateOutcome(
            converted=Decimal("1200.00"),
            cash_after=Decimal("5000.00"),
            cancelled_orders=2,
            positions=(
                LiquidatedPosition(
                    code="600519",
                    qty=100,
                    price=Decimal("12.00"),
                    value=Decimal("1200.00"),
                    price_source="quote",
                ),
            ),
        ),
        LiquidateOutcome(
            converted=Decimal("0.00"),
            cash_after=Decimal("5000.00"),
            cancelled_orders=0,
        ),
    ]

    class FakeLiquidate:
        def __init__(self, repo: FakeRepo, market: object, **kwargs: object) -> None:
            self.repo = repo
            self.kwargs = kwargs

        async def execute(self, *, account_id: int):
            calls.append(("liquidate", account_id))
            return outcomes.pop(0)

    class FakeArchive:
        def __init__(self, repo: FakeRepo) -> None:
            self.repo = repo

        async def execute(self, *, account_id: int) -> None:
            calls.append(("archive", account_id))

    monkeypatch.setattr(adapters, "LiquidateAccountAtMarket", FakeLiquidate)
    monkeypatch.setattr(adapters, "ArchiveAccount", FakeArchive)

    released = await adapter.release_contest_account(
        7, note="退赛", dedupe_prefix="contest:1:withdraw:2"
    )

    # 折算两遍（归档前二次收口吸收窗口成交，审计 P2-14）→ 归档一遍
    assert calls == [("liquidate", 7), ("liquidate", 7), ("archive", 7)]
    assert released is not None
    assert released.refunded == Decimal("5000.00")
    assert released.converted == Decimal("1200.00")
    assert released.cancelled_orders == 2
    assert released.positions[0]["code"] == "600519"


async def test_release_contest_account_returns_none_when_missing(monkeypatch) -> None:
    """账户不存在：返回 None，不归档（调用方按缺口记）。"""
    repo = FakeRepo()
    adapter = _adapter(repo, monkeypatch)
    archived: list[int] = []

    class FakeLiquidate:
        def __init__(self, repo: FakeRepo, market: object, **kwargs: object) -> None: ...

        async def execute(self, *, account_id: int):
            return None

    class FakeArchive:
        def __init__(self, repo: FakeRepo) -> None: ...

        async def execute(self, *, account_id: int) -> None:
            archived.append(account_id)

    monkeypatch.setattr(adapters, "LiquidateAccountAtMarket", FakeLiquidate)
    monkeypatch.setattr(adapters, "ArchiveAccount", FakeArchive)

    assert await adapter.release_contest_account(7) is None
    assert archived == []
