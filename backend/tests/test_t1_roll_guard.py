"""T+1 解锁：账户被并发删掉时跳过而不是把整轮撮合打挂（2026-12-04 现场）。

`roll_t1` 先 `list_accounts()` 再逐账户插 `oms_roll`；中间账户被删（/me/accounts
删除、退赛回流、测试数据清理）时插入会撞 fk_oms_roll_account_id_capital_account，
matcher 记一条 `matcher round failed`，整轮撮合失败。
"""
from __future__ import annotations

from datetime import date, datetime
from uuid import UUID, uuid4

from app.shared.kernel.trading_rules import Side
from app.trading.application.matching import roll_t1
from app.trading.domain.models import Account, money

NOW = datetime(2026, 12, 4, 9, 20)


class _FakeRepo:
    def __init__(self, alive: dict[UUID, bool]) -> None:
        self.alive = alive
        self.rolls: list[tuple[UUID, date, str]] = []
        self.commits = 0

    def _account(self, account_id: UUID) -> Account:
        return Account(
            id=account_id,
            principal_id=uuid4(),
            name="guard-test",
            initial_capital=money("100000"),
            cash=money("100000"),
            frozen_cash=money("0"),
            withdrawable_cash=money("100000"),
            currency="CNY",
            source="personal",
        )

    async def list_accounts(self) -> list[Account]:
        return [self._account(aid) for aid in self.alive]

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        return self._account(account_id) if self.alive.get(account_id) else None

    async def get_roll(self, account_id: UUID, trade_date: date):
        return None

    async def try_lock_account(self, account_id: UUID) -> bool:
        return True

    async def count_trades(
        self, account_id, trade_date, *, side: Side | None = None, before=None
    ) -> int:
        return 0

    async def buy_qty_by_code(self, account_id, trade_date) -> dict[str, int]:
        return {}

    async def list_positions(self, account_id):
        return []

    async def save_position(self, position) -> None:  # pragma: no cover - 本用例没有持仓
        raise AssertionError("不该走到这里")

    async def update_position_available(self, account_id, code, qty_available) -> None:
        raise AssertionError("不该走到这里")

    async def add_roll(self, roll):
        assert self.alive.get(roll.account_id), "给已删除的账户插 oms_roll 会撞 FK"
        self.rolls.append((roll.account_id, roll.trade_date, roll.status))
        return roll

    async def commit(self) -> None:
        self.commits += 1


async def test_roll_t1_skips_account_deleted_mid_round() -> None:
    alive, gone = uuid4(), uuid4()
    repo = _FakeRepo({alive: True, gone: False})

    results = await roll_t1(repo, None, now=NOW, force_session=True)  # type: ignore[arg-type]

    assert results == [{"account_id": alive, "status": "done"}]
    assert [roll[0] for roll in repo.rolls] == [alive]
    assert repo.commits == 1
