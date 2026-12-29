"""比赛域资金通道适配器：加减钱与流水同事务、dedupe_key 幂等。"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal

from app.competition.infrastructure import adapters
from app.competition.infrastructure.adapters import TradingAccountAdapter
from app.trading.domain.models import Account, LedgerEntry


class FakeTradingRepo:
    def __init__(self, account: Account) -> None:
        self.account = account
        self.ledger: list[LedgerEntry] = []
        self.commits = 0
        self.rollbacks = 0

    async def get_ledger_by_dedupe(self, dedupe_key: str) -> LedgerEntry | None:
        return next((e for e in self.ledger if e.dedupe_key == dedupe_key), None)

    async def get_account(
        self, account_id: int, *, for_update: bool = False
    ) -> Account | None:
        return self.account if account_id == self.account.id else None

    async def get_account_for_update(self, account_id: int) -> Account | None:
        return self.account if account_id == self.account.id else None

    async def save_account(self, account: Account) -> None:
        self.account = account

    async def add_ledger(self, entry: LedgerEntry) -> None:
        self.ledger.append(entry)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _adapter(repo: FakeTradingRepo, monkeypatch) -> TradingAccountAdapter:
    @asynccontextmanager
    async def scope() -> AsyncIterator[FakeTradingRepo]:
        yield repo

    monkeypatch.setattr(adapters, "trading_repo_scope", scope)
    return TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]


def _account(cash: str = "1000.00") -> Account:
    return Account(
        id=7,
        principal_id=1,
        initial_capital=Decimal(cash),
        cash=Decimal(cash),
        withdrawable_cash=Decimal(cash),
    )


async def test_credit_same_dedupe_key_only_lands_once(monkeypatch) -> None:
    repo = FakeTradingRepo(_account())
    adapter = _adapter(repo, monkeypatch)

    assert await adapter.credit(
        7, Decimal("300.00"), note="contest:1:prize",
        dedupe_key="contest:1:prize:2", ledger_type="contest_prize",
    )
    assert await adapter.credit(
        7, Decimal("300.00"), note="contest:1:prize",
        dedupe_key="contest:1:prize:2", ledger_type="contest_prize",
    )

    assert repo.account.cash == Decimal("1300.00")
    assert len(repo.ledger) == 1
    assert repo.ledger[0].dedupe_key == "contest:1:prize:2"
    assert repo.ledger[0].type.value == "contest_prize"
    assert repo.ledger[0].delta_cash == Decimal("300.00")
    assert repo.ledger[0].balance_after == Decimal("1300.00")


async def test_charge_writes_negative_ledger_and_respects_available_cash(
    monkeypatch,
) -> None:
    repo = FakeTradingRepo(_account("500.00"))
    adapter = _adapter(repo, monkeypatch)

    assert await adapter.charge(
        7, Decimal("100.00"), note="contest:1:entry",
        dedupe_key="contest:1:entry:2", ledger_type="contest_entry",
    )
    assert repo.account.cash == Decimal("400.00")
    assert repo.ledger[0].delta_cash == Decimal("-100.00")
    assert repo.ledger[0].type.value == "contest_entry"

    assert not await adapter.charge(7, Decimal("999.00"), note="contest:1:entry")
    assert repo.account.cash == Decimal("400.00")
    assert len(repo.ledger) == 1


async def test_zero_amount_skips_without_touching_repo(monkeypatch) -> None:
    repo = FakeTradingRepo(_account())
    adapter = _adapter(repo, monkeypatch)

    assert await adapter.credit(7, Decimal(0))
    assert await adapter.charge(7, Decimal(0))
    assert repo.commits == 0
    assert repo.ledger == []
