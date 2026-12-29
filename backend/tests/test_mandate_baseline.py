"""09:20 日初基准的边界（item 385）：已归档账户 / 零权益 / 日初缺失。

误熔断的链路是「归档清零 → 旧基准保留 → 巡检拿 0 权益对旧基准算亏 100%」。
这里钉住两件事：09:20 不再给归档账户续基准；权益非正时清掉旧基准（记 gap，不填 0）。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from app.shared.kernel.time import CN_TZ
from app.trading.application.mandate import record_day_start_equity
from app.trading.domain.models import Account, Position

NOW = datetime(2026, 12, 2, 9, 20, tzinfo=CN_TZ)
TODAY = NOW.date()
YESTERDAY = datetime(2026, 12, 1, 9, 20, tzinfo=CN_TZ).date()


class _FakeRepo:
    def __init__(self, accounts: list[Account], positions: dict[int, list[Position]] | None = None):
        self.accounts = accounts
        self.positions = positions or {}
        self.saved: list[Account] = []
        self.commits = 0

    async def list_accounts(self) -> list[Account]:
        return self.accounts

    async def list_positions(self, account_id: int) -> list[Position]:
        return self.positions.get(account_id, [])

    async def save_account(self, account: Account) -> Account:
        self.saved.append(account)
        return account

    async def save_day_start_equity(
        self, account_id, *, equity, trade_date
    ) -> None:
        account = next((a for a in self.accounts if a.id == account_id), None)
        if account is not None:
            account.day_start_equity = equity
            account.day_start_date = trade_date
            self.saved.append(account)

    async def commit(self) -> None:
        self.commits += 1


def _account(
    account_id: int,
    *,
    cash: str,
    start: str | None = None,
    archived: bool = False,
) -> Account:
    return Account(
        id=account_id,
        principal_id=1,
        name=f"账户{account_id}",
        initial_capital=Decimal("100000.00"),
        cash=Decimal(cash),
        day_start_equity=Decimal(start) if start else None,
        day_start_date=YESTERDAY if start else None,
        archived_at=datetime(2026, 11, 20, 9, 0, tzinfo=CN_TZ) if archived else None,
    )


@pytest.mark.asyncio
async def test_archived_account_is_skipped_and_baseline_untouched():
    archived = _account(1, cash="0.00", start="99000.00", archived=True)
    repo = _FakeRepo([archived])

    report = await record_day_start_equity(repo, now=NOW)

    assert report["accounts"] == [{"account_id": 1, "status": "skipped", "reason": "archived"}]
    assert repo.saved == []  # 不写、也不清归档账户的旧基准
    assert archived.day_start_equity == Decimal("99000.00")


@pytest.mark.asyncio
async def test_zero_equity_clears_stale_baseline_instead_of_keeping_it():
    """复现 id5：日初 99000、现金 0。旧实现保留 99000，巡检随后判亏 100%。"""
    zeroed = _account(2, cash="0.00", start="99000.00")
    repo = _FakeRepo([zeroed])

    report = await record_day_start_equity(repo, now=NOW)

    assert report["accounts"][0]["gap"] == "equity_not_positive"
    assert report["accounts"][0]["baseline_cleared"] is True
    assert zeroed.day_start_equity is None
    assert zeroed.day_start_date is None
    assert repo.saved == [zeroed]


@pytest.mark.asyncio
async def test_positive_equity_records_today_baseline():
    healthy = _account(3, cash="99000.00")
    repo = _FakeRepo([healthy])

    report = await record_day_start_equity(repo, now=NOW)

    assert report["accounts"] == [
        {"account_id": 3, "status": "recorded", "equity": "99000.00"}
    ]
    assert healthy.day_start_equity == Decimal("99000.00")
    assert healthy.day_start_date == TODAY


@pytest.mark.asyncio
async def test_missing_baseline_with_unpriced_position_records_gap():
    """日初缺失 + 持仓没价：记 gap，不拿 0 当权益写基准。"""
    repo = _FakeRepo(
        [_account(4, cash="50000.00")],
        positions={
            4: [
                Position(
                    account_id=4,
                    code="600000",
                    qty_total=100,
                    qty_available=100,
                    last_price=Decimal(0),
                )
            ]
        },
    )

    report = await record_day_start_equity(repo, now=NOW)

    assert report["accounts"][0]["gap"] == "unpriced:600000"
    assert repo.saved == []
