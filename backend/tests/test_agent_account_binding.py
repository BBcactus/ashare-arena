"""账户绑定用例（切片 R 批次 1）：授权、默认切换、撤销与默认晋升。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.shared.kernel.errors import NotFound
from app.trading.application.binding import (
    BindAccount,
    CreateAccount,
    ListAgentAccounts,
    SetDefaultAccount,
    UnbindAccount,
)
from app.trading.domain.models import Account, AccountBinding


class FakeRepo:
    def __init__(self) -> None:
        self.accounts: dict[int, Account] = {}
        self.bindings: dict[int, AccountBinding] = {}
        self.commits = 0
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    async def get_account(self, account_id: int, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def add_account(self, account: Account) -> Account:
        acc = Account(
            id=self._next(),
            principal_id=account.principal_id,
            initial_capital=account.initial_capital,
            cash=account.cash,
            withdrawable_cash=account.withdrawable_cash,
            source=account.source,
        )
        self.accounts[acc.id] = acc
        return acc

    async def list_bindings_by_agent(self, agent_id: int, *, active_only: bool = True):
        rows = [
            b
            for b in self.bindings.values()
            if b.agent_id == agent_id and (b.revoked_at is None or not active_only)
        ]
        return sorted(rows, key=lambda b: (not b.is_default, -(b.id or 0)))

    async def list_bindings_by_account(self, account_id: int, *, active_only: bool = True):
        rows = [
            b
            for b in self.bindings.values()
            if b.account_id == account_id and (b.revoked_at is None or not active_only)
        ]
        return sorted(rows, key=lambda b: b.id or 0)

    async def get_binding(self, agent_id: int, account_id: int, *, active_only: bool = True):
        for b in self.bindings.values():
            if b.agent_id == agent_id and b.account_id == account_id:
                if active_only and b.revoked_at is not None:
                    return None
                return b
        return None

    async def add_binding(self, binding: AccountBinding) -> AccountBinding:
        created = AccountBinding(
            id=self._next(),
            agent_id=binding.agent_id,
            account_id=binding.account_id,
            owner_user_id=binding.owner_user_id,
            is_default=binding.is_default,
            source=binding.source,
            created_by=binding.created_by,
        )
        self.bindings[created.id] = created
        return created

    async def save_binding(self, binding: AccountBinding) -> None:
        self.bindings[binding.id] = binding

    async def clear_default_binding(self, agent_id: int, *, except_binding_id=None) -> None:
        for key, b in list(self.bindings.items()):
            if b.agent_id != agent_id or b.revoked_at is not None:
                continue
            if except_binding_id is not None and b.id == except_binding_id:
                continue
            if b.is_default:
                self.bindings[key] = AccountBinding(
                    id=b.id,
                    agent_id=b.agent_id,
                    account_id=b.account_id,
                    owner_user_id=b.owner_user_id,
                    is_default=False,
                    source=b.source,
                    created_by=b.created_by,
                )

    async def commit(self) -> None:
        self.commits += 1


def _account(repo: FakeRepo, account_id: int) -> None:
    repo.accounts[account_id] = Account(
        id=account_id,
        principal_id=7,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("100000.00"),
        withdrawable_cash=Decimal("100000.00"),
    )


@pytest.mark.asyncio
async def test_first_binding_becomes_default() -> None:
    repo = FakeRepo()
    _account(repo, 1)

    binding, created = await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert created is True
    assert binding.is_default is True
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_bind_unknown_account_is_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        await BindAccount(FakeRepo()).execute(agent_id=3, account_id=99)
    assert exc.value.code == "account.not_found"


@pytest.mark.asyncio
async def test_second_binding_does_not_steal_default() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    binding, created = await BindAccount(repo).execute(agent_id=3, account_id=2)

    assert created is True
    assert binding.is_default is False
    defaults = [b for b in repo.bindings.values() if b.is_default]
    assert [b.account_id for b in defaults] == [1]


@pytest.mark.asyncio
async def test_bind_same_pair_is_idempotent() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    _, created = await BindAccount(repo).execute(agent_id=3, account_id=1)

    assert created is False
    assert len(repo.bindings) == 1


@pytest.mark.asyncio
async def test_set_default_switches_in_one_call() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)
    await BindAccount(repo).execute(agent_id=3, account_id=2)

    binding = await SetDefaultAccount(repo).execute(agent_id=3, account_id=2)

    assert binding.is_default is True
    assert [b.account_id for b in repo.bindings.values() if b.is_default] == [2]


@pytest.mark.asyncio
async def test_unbind_default_promotes_remaining() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    _account(repo, 2)
    await BindAccount(repo).execute(agent_id=3, account_id=1)
    await BindAccount(repo).execute(agent_id=3, account_id=2)

    revoked, promoted = await UnbindAccount(repo).execute(agent_id=3, account_id=1)

    assert revoked.revoked_at is not None
    assert promoted == 2
    active = [b for b in repo.bindings.values() if b.revoked_at is None]
    assert [b.account_id for b in active] == [2]
    assert active[0].is_default is True


@pytest.mark.asyncio
async def test_unbind_unknown_binding_is_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        await UnbindAccount(FakeRepo()).execute(agent_id=3, account_id=42)
    assert exc.value.code == "binding.not_found"


@pytest.mark.asyncio
async def test_list_agent_accounts_joins_account_rows() -> None:
    repo = FakeRepo()
    _account(repo, 1)
    await BindAccount(repo).execute(agent_id=3, account_id=1)

    pairs = await ListAgentAccounts(repo).execute(3)

    assert [(b.account_id, a.id) for b, a in pairs] == [(1, 1)]


@pytest.mark.asyncio
async def test_create_account_seeds_cash_and_withdrawable() -> None:
    repo = FakeRepo()

    account = await CreateAccount(repo).execute(
        principal_id=9, initial_capital=Decimal("50000.00")
    )

    assert account.cash == Decimal("50000.00")
    assert account.withdrawable_cash == Decimal("50000.00")
    assert repo.commits == 1
