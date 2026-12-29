"""用户本金池用例测试：分配 / 上限 / 转出 / 归档回流 / 管理员充值 / 幂等 / 比赛账户禁追加。

用 FakeRepo 直接测应用层，不依赖数据库；账户与池都是同进程对象，锁语义由真实仓储负责。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Conflict, NotFound
from app.trading.application.binding import ArchiveAccount
from app.trading.application.capital import (
    AdminGrantCapital,
    AllocateCapital,
    EnsureUserCapital,
    ListUserCapitals,
    OpenPersonalAccount,
    WithdrawCapital,
    refund_archived_account,
)
from app.trading.domain.capital import (
    DEFAULT_USER_CAPITAL,
    MAX_ACCOUNT_CASH,
    MAX_ACTIVE_ACCOUNTS,
    CapitalPoolRow,
    CapitalTransferKind,
)
from app.trading.domain.models import ZERO, Account, money
from app.trading.domain.ports import ContestTradeGate
from tests.identity_fixtures import account_uuid


class FakeRepo:
    """只实现本金池用例碰到的仓储方法。principal 1 = 用户，principal 2 = 该用户的 agent。"""

    def __init__(self) -> None:
        self.pools: dict[int, object] = {}
        self.accounts: dict[int, Account] = {}
        self.transfers: list = []
        self.ledger: list = []
        self.bindings: dict[int, list] = {}
        self.contest_gates: dict[int, ContestTradeGate] = {}
        self.breakers: dict[tuple[int, object], object] = {}
        self.commits = 0
        self._account_seq = 0

    async def get_breaker(self, account_id: int, day, *, kind=None):
        """item 385：`/my/accounts` 会带当日生效的日亏损熔断，缺省没有。"""
        return self.breakers.get((account_id, day))

    # ---- 本金池
    async def ensure_user_capital(self, principal_id, *, total, available):
        from app.trading.domain.capital import UserCapitalPool

        self.pools.setdefault(
            principal_id,
            UserCapitalPool(
                id=len(self.pools) + 1,
                principal_id=principal_id,
                total_capital=money(total),
                available_capital=money(available),
            ),
        )

    async def get_user_capital(self, principal_id, *, for_update=False):
        return self.pools.get(principal_id)

    async def save_user_capital(self, pool):
        self.pools[pool.principal_id] = pool

    async def add_capital_transfer(self, record):
        record.id = len(self.transfers) + 1
        self.transfers.append(record)
        return record

    async def get_capital_transfer_by_dedupe(self, dedupe_key):
        return next(
            (t for t in self.transfers if t.dedupe_key and t.dedupe_key == dedupe_key),
            None,
        )

    async def list_capital_transfers(self, principal_id, *, limit=50):
        rows = [t for t in self.transfers if t.principal_id == principal_id]
        return list(reversed(rows))[:limit]

    async def resolve_user_principal(self, principal_id):
        if principal_id == 1:
            return 1
        if principal_id == 2:
            return 1
        return None

    async def count_active_personal_accounts(self, principal_id):
        return sum(
            1
            for account in self.accounts.values()
            if account.source == "personal"
            and not account.archived
            and account.principal_id in (1, 2)
        )

    # ---- 归档闸门（item 88 P1-5）：本文件账户没有持仓/在途委托，闸门直接放行
    async def list_positions(self, account_id):
        return []

    async def list_orders(self, account_id, *, statuses=None, limit=100):
        return []

    # ---- 归档锁（PR #292 对抗评审 P2-2）：假仓储单线程，锁恒成功
    async def try_lock_account(self, account_id) -> bool:
        return True

    async def get_account_for_update(self, account_id):
        return self.accounts.get(account_id)

    async def update_account_archived_at(self, account_id, archived_at) -> None:
        account = self.accounts.get(account_id)
        if account is not None:
            account.archived_at = archived_at

    async def list_user_capitals(self, search=""):
        return [
            CapitalPoolRow(
                principal_id=pool.principal_id,
                display_name="alice",
                total_capital=pool.total_capital,
                available_capital=pool.available_capital,
                active_accounts=await self.count_active_personal_accounts(
                    pool.principal_id
                ),
            )
            for pool in self.pools.values()
            if not search or search in "alice"
        ]

    # ---- 账户
    async def get_account(self, account_id, *, for_update=False):
        return self.accounts.get(account_id)

    async def add_account(self, account):
        self._account_seq += 1
        account.id = self._account_seq
        if not account.name:
            account.name = f"账户 #{account.id}"
        self.accounts[account.id] = account
        return account

    async def save_account(self, account):
        self.accounts[account.id] = account

    async def add_ledger(self, entry):
        self.ledger.append(entry)

    async def list_bindings_by_account(self, account_id):
        return self.bindings.get(account_id, [])

    async def contest_trade_gate(self, contest_id):
        return self.contest_gates.get(contest_id)

    async def save_binding(self, binding):  # pragma: no cover - 本测试无绑定
        return None

    async def commit(self):
        self.commits += 1

    async def rollback(self):  # pragma: no cover
        return None


def _account(
    repo: FakeRepo,
    *,
    cash="0.00",
    principal_id=1,
    source="personal",
    contest_id: int | None = None,
) -> Account:
    account = Account(
        id=account_uuid(len(repo.accounts) + 1),
        principal_id=principal_id,
        initial_capital=money(cash),
        cash=money(cash),
        withdrawable_cash=money(cash),
        source=source,
        contest_id=contest_id,
    )
    repo.accounts[account.id] = account
    return account


def _set_contest(
    repo: FakeRepo,
    *,
    contest_id: int = 7,
    status: str = "running",
    start_offset: int = 0,
    days: int = 30,
    settled_at: datetime | None = None,
) -> None:
    """给假仓储塞一条比赛投影；phase 由 `ContestTradeGate.phase` 按日期算。"""
    start = date.today() + timedelta(days=start_offset)
    repo.contest_gates[contest_id] = ContestTradeGate(
        contest_id=contest_id,
        name="本金闸门用例赛",
        status=status,
        start_date=start,
        end_date=start + timedelta(days=days),
        settled_at=settled_at,
    )


async def test_ensure_creates_default_pool_once() -> None:
    repo = FakeRepo()
    first = await EnsureUserCapital(repo).execute(1)
    second = await EnsureUserCapital(repo).execute(1)
    assert first.total_capital == Decimal("1000000.00")
    assert first.available_capital == Decimal("1000000.00")
    assert second.available_capital == Decimal("1000000.00")
    assert len(repo.pools) == 1


async def test_allocate_deducts_pool_and_records_ledger() -> None:
    repo = FakeRepo()
    account = _account(repo)

    transfer, updated = await AllocateCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(250000)
    )

    assert updated.cash == Decimal("250000.00")
    assert updated.initial_capital == Decimal("250000.00")
    assert updated.withdrawable_cash == Decimal("250000.00")
    assert repo.pools[1].available_capital == Decimal("750000.00")
    assert repo.pools[1].total_capital == Decimal("1000000.00")
    assert transfer.kind is CapitalTransferKind.ALLOCATE
    assert transfer.pool_balance_after == Decimal("750000.00")
    assert repo.ledger[-1].type == "capital_in"
    assert repo.ledger[-1].delta_cash == Decimal("250000.00")
    assert repo.ledger[-1].dedupe_key == f"capital:{transfer.id}"


async def test_allocate_rejects_when_pool_short() -> None:
    repo = FakeRepo()
    account = _account(repo)
    with pytest.raises(Conflict) as exc:
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal("1000000.01")
        )
    assert exc.value.code == "capital.insufficient"
    assert account.cash == ZERO
    assert repo.pools[1].available_capital == Decimal("1000000.00")


async def test_allocate_rejects_over_single_account_cap() -> None:
    repo = FakeRepo()
    account = _account(repo, cash="950000.00")
    with pytest.raises(Conflict) as exc:
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal("50000.01")
        )
    assert exc.value.code == "capital.account_limit"
    assert account.cash == Decimal("950000.00")


async def test_allocate_rejects_foreign_account() -> None:
    repo = FakeRepo()
    account = _account(repo, principal_id=99)  # 不属于 principal 1
    with pytest.raises(NotFound):
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(1)
        )


async def test_allocate_rejects_contest_topup_while_running() -> None:
    """赛中追加本金：直接拒，且钱只能在原账户里（item 374）。"""
    repo = FakeRepo()
    account = _account(repo, cash="100000.00", source="contest", contest_id=7)
    _set_contest(repo, status="running")

    with pytest.raises(Conflict) as exc:
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(50000)
        )

    assert exc.value.code == "contest.topup_forbidden"
    assert exc.value.message == "比赛账户在赛期内不可追加本金"
    assert exc.value.detail["contest_id"] == 7
    assert exc.value.detail["phase"] == "running"
    assert account.cash == Decimal("100000.00")
    assert repo.transfers == []
    assert repo.ledger == []
    assert repo.pools[1].available_capital == DEFAULT_USER_CAPITAL


async def test_allocate_rejects_contest_topup_before_start() -> None:
    """报名后未开赛也拒——从建户那一刻起就只有初始注资这一笔。"""
    repo = FakeRepo()
    account = _account(repo, cash="100000.00", source="contest", contest_id=7)
    _set_contest(repo, status="applying", start_offset=3)

    with pytest.raises(Conflict) as exc:
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(1)
        )

    assert exc.value.code == "contest.topup_forbidden"
    assert exc.value.detail["phase"] == "applying"
    assert exc.value.detail["status"] == "applying"
    assert account.cash == Decimal("100000.00")


async def test_allocate_rejects_contest_topup_after_finish() -> None:
    """结算/归档后也不放行追加：出金走归档回流，入金没有口子。"""
    repo = FakeRepo()
    account = _account(repo, cash="100000.00", source="contest", contest_id=7)
    _set_contest(repo, status="finished", start_offset=-40, days=30)

    with pytest.raises(Conflict) as exc:
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(1)
        )

    assert exc.value.code == "contest.topup_forbidden"
    assert exc.value.detail["phase"] == "finished"


async def test_allocate_contest_topup_fails_closed_when_contest_missing() -> None:
    repo = FakeRepo()
    account = _account(repo, cash="100000.00", source="contest", contest_id=7)

    with pytest.raises(Conflict) as exc:
        await AllocateCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(1)
        )

    assert exc.value.code == "contest.not_found"
    assert exc.value.detail["contest_id"] == 7
    assert account.cash == Decimal("100000.00")


async def test_allocate_allows_contest_initial_funding() -> None:
    """报名建户的首次注资是唯一放行的比赛账户入金。"""
    repo = FakeRepo()
    account = _account(repo, source="contest", contest_id=7)
    _set_contest(repo, status="applying", start_offset=3)

    _, updated = await AllocateCapital(repo).execute(
        principal_id=1,
        account_id=account.id,
        amount=Decimal(100000),
        note="contest:7:capital",
        dedupe_key="contest:7:capital:agent-1",
        initial_funding=True,
    )

    assert updated.cash == Decimal("100000.00")
    assert updated.initial_capital == Decimal("100000.00")
    assert repo.pools[1].available_capital == Decimal("900000.00")


async def test_open_personal_account_enforces_five_account_limit() -> None:
    repo = FakeRepo()
    for index in range(MAX_ACTIVE_ACCOUNTS):
        await OpenPersonalAccount(repo).execute(
            principal_id=1, name=f"账户{index}", amount=Decimal(100)
        )
    with pytest.raises(Conflict) as exc:
        await OpenPersonalAccount(repo).execute(
            principal_id=1, name="第六个", amount=Decimal(100)
        )
    assert exc.value.code == "capital.too_many_accounts"
    assert repo.pools[1].available_capital == Decimal("1000000.00") - Decimal("500.00")


async def test_open_personal_account_rejects_bad_name() -> None:
    repo = FakeRepo()
    with pytest.raises(Conflict) as exc:
        await OpenPersonalAccount(repo).execute(
            principal_id=1, name="x" * 33, amount=Decimal(100)
        )
    assert exc.value.code == "account.bad_name"


async def test_withdraw_returns_capital_and_keeps_profit() -> None:
    repo = FakeRepo()
    account = _account(repo)
    await AllocateCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(100000)
    )
    # 模拟交易浮盈 1000：现金高于初始本金，转出时不自动带走收益
    account.cash = Decimal("101000.00")
    account.sync_withdrawable()
    await repo.save_account(account)

    transfer, updated = await WithdrawCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(40000)
    )

    assert updated.cash == Decimal("61000.00")
    assert updated.initial_capital == Decimal("60000.00")  # 本金按转出额减少
    assert repo.pools[1].available_capital == Decimal("940000.00")
    assert transfer.kind is CapitalTransferKind.WITHDRAW
    assert repo.ledger[-1].type == "capital_out"
    assert repo.ledger[-1].delta_cash == Decimal("-40000.00")


async def test_withdraw_rejects_more_than_available_cash() -> None:
    repo = FakeRepo()
    account = _account(repo)
    await AllocateCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(1000)
    )
    account.frozen_cash = Decimal("600.00")
    account.sync_withdrawable()
    await repo.save_account(account)
    with pytest.raises(Conflict) as exc:
        await WithdrawCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(500)
        )
    assert exc.value.code == "capital.insufficient_cash"


async def test_withdraw_rejects_contest_account() -> None:
    repo = FakeRepo()
    account = Account(
        id=1,
        principal_id=1,
        initial_capital=ZERO,
        cash=ZERO,
        withdrawable_cash=ZERO,
        source="contest",
        contest_id=7,
    )
    repo.accounts[account.id] = account
    # 报名建户的首次注资（唯一合法的比赛账户入金，item 374）
    await AllocateCapital(repo).execute(
        principal_id=1,
        account_id=account.id,
        amount=Decimal(100000),
        initial_funding=True,
    )

    with pytest.raises(Conflict) as exc:
        await WithdrawCapital(repo).execute(
            principal_id=1, account_id=account.id, amount=Decimal(1000)
        )
    assert exc.value.code == "capital.contest_locked"


async def test_archive_refunds_available_cash_to_pool() -> None:
    repo = FakeRepo()
    account = _account(repo)
    await AllocateCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(100000)
    )
    account.cash = Decimal("90000.00")  # 亏了 1 万
    account.sync_withdrawable()
    await repo.save_account(account)

    archived = await ArchiveAccount(repo).execute(account_id=account.id)

    assert archived.archived
    assert archived.cash == ZERO
    assert archived.initial_capital == ZERO
    # 亏的 1 万记在池子总额上：total 与 available 一起减，自检不变式才不会被亏损打破
    assert repo.pools[1].total_capital == Decimal("990000.00")
    assert repo.pools[1].available_capital == Decimal("990000.00")
    assert repo.transfers[-1].kind is CapitalTransferKind.REFUND
    assert repo.transfers[-1].amount == Decimal("90000.00")


async def test_archive_books_profit_into_pool_total() -> None:
    """盈利归档：多出来的钱进池子总额，而不是只加可用（退赛按市值回流就会遇到）。"""
    repo = FakeRepo()
    account = _account(repo)
    await AllocateCapital(repo).execute(
        principal_id=1, account_id=account.id, amount=Decimal(100000)
    )
    account.cash = Decimal("108000.00")  # 赚了 8 千
    account.sync_withdrawable()
    await repo.save_account(account)

    await ArchiveAccount(repo).execute(account_id=account.id)

    assert repo.pools[1].total_capital == Decimal("1008000.00")
    assert repo.pools[1].available_capital == Decimal("1008000.00")
    # 不变式：total - available == Σ 未归档账户 initial_capital（此时账户已归档 = 0）
    assert repo.pools[1].total_capital - repo.pools[1].available_capital == ZERO


async def test_refund_skips_unknown_owner() -> None:
    repo = FakeRepo()
    account = _account(repo, cash="500.00", principal_id=99)
    assert await refund_archived_account(repo, account) is None
    assert account.cash == Decimal("500.00")
    assert repo.transfers == []


async def test_admin_grant_increases_total_and_available() -> None:
    repo = FakeRepo()
    pool, transfer = await AdminGrantCapital(repo).execute(
        principal_id=1, amount=Decimal(50000), admin_id=9, note="申请补充本金"
    )
    assert pool.total_capital == Decimal("1050000.00")
    assert pool.available_capital == Decimal("1050000.00")
    assert transfer.kind is CapitalTransferKind.ADMIN_GRANT
    assert transfer.account_id is None
    assert transfer.operator == "admin:9"


async def test_admin_grant_requires_note_and_user_principal() -> None:
    repo = FakeRepo()
    with pytest.raises(Exception) as exc:
        await AdminGrantCapital(repo).execute(
            principal_id=1, amount=Decimal(1), admin_id=9, note=" "
        )
    assert getattr(exc.value, "code", "") == "capital.note_required"
    with pytest.raises(NotFound):
        await AdminGrantCapital(repo).execute(
            principal_id=99, amount=Decimal(1), admin_id=9, note="x"
        )


async def test_allocate_is_idempotent_by_dedupe_key() -> None:
    repo = FakeRepo()
    account = _account(repo)
    case = AllocateCapital(repo)
    first, _ = await case.execute(
        principal_id=1, account_id=account.id, amount=Decimal(1000),
        dedupe_key="contest:1:capital:1",
    )
    second, _ = await case.execute(
        principal_id=1, account_id=account.id, amount=Decimal(1000),
        dedupe_key="contest:1:capital:1",
    )
    assert second.id == first.id
    assert repo.pools[1].available_capital == Decimal("999000.00")
    assert account.cash == Decimal("1000.00")
    assert len(repo.transfers) == 1
    assert len(repo.ledger) == 1


async def test_list_user_capitals_reports_active_accounts() -> None:
    repo = FakeRepo()
    await EnsureUserCapital(repo).execute(1)
    await OpenPersonalAccount(repo).execute(
        principal_id=1, name="a", amount=Decimal(100)
    )
    rows = await ListUserCapitals(repo).execute("ali")
    assert len(rows) == 1
    assert rows[0].active_accounts == 1
    assert rows[0].available_capital == Decimal("999900.00")


async def test_max_account_cash_constant_matches_default_pool() -> None:
    assert MAX_ACCOUNT_CASH == DEFAULT_USER_CAPITAL == Decimal("1000000.00")
