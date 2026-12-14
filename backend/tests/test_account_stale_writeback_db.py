"""真库回归（roadmap #20①③）：账户绑定/规则/资金路径的陈旧回写。

为什么必须真库：`get_account` 返回的 ORM 实例只被 session 身份映射**弱引用**，
函数返回后通常立刻被引用计数回收；随后 `save_account` 的 `session.get` 会重新
SELECT 到并发已提交的新行，再把调用方手里的旧领域对象赋回去——旧值相对新行
是脏列，必然 UPDATE，覆盖并发入金/结算。只有真 Postgres + 真
`SqlTradingRepository` 能复现「提交可见、身份映射不可见」。

覆盖：
① 自然形态（不持 held、不 expire）：改名/管理端改规则在「读后、写前」并发
   入金/结算；
② 预读形态（路由 `_owned_account` / 身份映射持有旧行）：分配/转出/打法/比赛
   资金通道；
③ `get_account(for_update=True)` 的身份映射语义是**已知且显式**的：
   不 refresh 读到旧值，refresh=True 或 `get_account_for_update` 读到新值；
④ `refund_archived_account` 依赖「同一事务未提交的 `archived_at` 对锁内列读可见」，
   默认 `refresh=True` 会破坏它。
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.competition.infrastructure.adapters import TradingAccountAdapter
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc
from app.trading.api import admin_account_routes, binding_routes
from app.trading.application.binding import BindAccountPlaybook, RenameAccount
from app.trading.application.capital import (
    AllocateCapital,
    EnsureUserCapital,
    WithdrawCapital,
    refund_archived_account,
)
from app.trading.domain.models import ZERO, Account
from app.trading.infrastructure.models import CapitalAccount
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import _cleanup, _seed_account

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _cash_state(account_id: uuid.UUID) -> tuple[Decimal, Decimal, Decimal, int]:
    async with session_scope() as session:
        row = await session.get(CapitalAccount, account_id)
        assert row is not None
        return row.cash, row.withdrawable_cash, row.frozen_cash, row.max_trades_per_day


def _assert_cash_invariant(cash: Decimal, withdrawable: Decimal, frozen: Decimal) -> None:
    """资金三态不变量：可提现 = 现金 − 冻结（个人账户口径）。"""
    assert withdrawable == cash - frozen


async def _seed_contest_account(
    principal_id: uuid.UUID, *, cash: str = "100000.00", contest_id: int = 990001
) -> uuid.UUID:
    """比赛账户：`withdrawable_cash` 恒 0（`Account.sync_withdrawable` 的口径）。"""
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal(cash),
                cash=Decimal(cash),
                withdrawable_cash=ZERO,
                source="contest",
                contest_id=contest_id,
            )
        )
        assert account.id is not None
        return account.id


async def _deposit(principal_id: uuid.UUID, account_id: uuid.UUID, amount: str) -> None:
    """独立会话/事务的真实入金，提交后对本连接的后续语句可见。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        await EnsureUserCapital(repo).execute(principal_id)
        await AllocateCapital(repo).execute(
            principal_id=principal_id,
            account_id=account_id,
            amount=Decimal(amount),
        )


async def _settle_cash(
    account_id: uuid.UUID, delta: str, *, withdrawable: bool = True
) -> None:
    """独立会话/事务模拟一笔结算入账；个人账户现金与可提现同步加。"""
    set_clause = "cash = cash + :delta"
    if withdrawable:
        set_clause += ", withdrawable_cash = withdrawable_cash + :delta"
    async with session_scope() as session:
        await session.execute(
            text(
                f"update capital_account set {set_clause} where id = :aid"
            ),
            {"delta": Decimal(delta), "aid": account_id},
        )


class _PausingSaveRepo(SqlTradingRepository):
    """在 `save_account` 前暂停：读已发生、库还没写，给并发提交留出窗口。"""

    def __init__(self, session, reached: asyncio.Event, resume: asyncio.Event) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume

    async def save_account(self, account) -> None:
        self._reached.set()
        await self._resume.wait()
        await super().save_account(account)


async def _run_with_concurrent_write(
    run,
    concurrent,
    *,
    reached: asyncio.Event,
    resume: asyncio.Event,
) -> None:
    """跑 `run()`，在它暂停于 save 前时发起并发写；锁住时并发写会等到提交后。"""
    task = asyncio.create_task(run())
    await asyncio.wait_for(reached.wait(), timeout=10)
    concurrent_task = asyncio.create_task(concurrent())
    done, _ = await asyncio.wait({concurrent_task}, timeout=1.0)
    # 自然形态的关键：旧路径无锁，并发写此时已提交；ORM 弱引用已被回收，
    # `save_account` 的 session.get 会重新读到新行（这正是覆盖发生的机制）。
    gc.collect()
    resume.set()
    await asyncio.wait_for(task, timeout=10)
    if concurrent_task not in done:
        await asyncio.wait_for(concurrent_task, timeout=10)
    elif concurrent_task.exception() is not None:
        raise concurrent_task.exception()


async def test_rename_does_not_overwrite_concurrent_deposit() -> None:
    """自然形态：改名读后、写前并发入金 +50000，不得把现金写回 100000。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    reached, resume = asyncio.Event(), asyncio.Event()
    try:
        async with session_scope() as session:
            repo = _PausingSaveRepo(session, reached, resume)
            await _run_with_concurrent_write(
                lambda: RenameAccount(repo).execute(
                    account_id=account_id, name="并发入金后改名"
                ),
                lambda: _deposit(principal_id, account_id, "50000.00"),
                reached=reached,
                resume=resume,
            )

        cash, withdrawable, frozen, _ = await _cash_state(account_id)
        assert cash == Decimal("150000.00"), "改名用旧账户回写，覆盖了并发入金"
        _assert_cash_invariant(cash, withdrawable, frozen)
    finally:
        resume.set()
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_admin_rules_update_does_not_drop_concurrent_settlement_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自然形态：管理端改规则读后、写前并发结算 +12000，不得写回旧现金。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    reached, resume = asyncio.Event(), asyncio.Event()
    try:
        async with session_scope() as session:
            repo = _PausingSaveRepo(session, reached, resume)

            class _Container:
                @asynccontextmanager
                async def repo_scope(self):
                    yield repo

            async def _noop_audit(_session, _record) -> None:
                return None

            monkeypatch.setattr(
                admin_account_routes, "_container", lambda _request: _Container()
            )
            monkeypatch.setattr(admin_account_routes, "audit_record", _noop_audit)

            async def _run() -> None:
                await admin_account_routes.admin_update_account_rules(
                    SimpleNamespace(),
                    account_id,
                    admin_account_routes.AdminAccountRulesBody(max_trades_per_day=12),
                    SimpleNamespace(
                        user=SimpleNamespace(id="test-stale-writeback-admin")
                    ),
                )

            await _run_with_concurrent_write(
                _run,
                lambda: _settle_cash(account_id, "12000.00"),
                reached=reached,
                resume=resume,
            )

        cash, withdrawable, frozen, max_trades = await _cash_state(account_id)
        assert cash == Decimal("112000.00"), "改规则用旧账户回写，覆盖了并发结算"
        _assert_cash_invariant(cash, withdrawable, frozen)
        assert max_trades == 12, "规则本身没写进去"
    finally:
        resume.set()
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_owner_rules_update_reads_fresh_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预读形态（统一护栏）：owner 改规则的响应现金必须是锁内值，不是预读快照。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            await _deposit(principal_id, account_id, "50000.00")

            class _Container:
                @asynccontextmanager
                async def repo_scope(self):
                    yield repo

            async def _noop_audit(_session, _record) -> None:
                return None

            async def _my_principals(_session, _user) -> set[uuid.UUID]:
                return {principal_id}

            monkeypatch.setattr(
                binding_routes, "_container", lambda _request: _Container()
            )
            monkeypatch.setattr(binding_routes, "audit_record", _noop_audit)
            monkeypatch.setattr(binding_routes, "_my_principals", _my_principals)

            response = await binding_routes.update_my_account_rules(
                SimpleNamespace(user=SimpleNamespace(id="test-stale-writeback-owner")),
                SimpleNamespace(),
                account_id,
                binding_routes.MyAccountRulesBody(max_trades_per_day=12),
            )
            assert response["data"]["cash"] == 150000.0

        cash, withdrawable, frozen, max_trades = await _cash_state(account_id)
        assert cash == Decimal("150000.00")
        _assert_cash_invariant(cash, withdrawable, frozen)
        assert max_trades == 12
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_allocate_capital_does_not_overwrite_concurrent_deposit() -> None:
    """预读形态：路由 `_owned_account` 读过的旧行不得让分配把现金写回旧值。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            await _deposit(principal_id, account_id, "50000.00")

            _, account = await AllocateCapital(repo).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount=Decimal("10000.00"),
            )
            assert account.cash == Decimal("160000.00")

        cash, withdrawable, frozen, _ = await _cash_state(account_id)
        assert cash == Decimal("160000.00"), "分配用旧账户回写，覆盖了并发入金"
        _assert_cash_invariant(cash, withdrawable, frozen)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_withdraw_capital_does_not_lose_concurrent_deposit() -> None:
    """预读形态：转出必须按锁内现金算，不能按路由预读的旧余额算。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            await _deposit(principal_id, account_id, "50000.00")

            _, account = await WithdrawCapital(repo).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount=Decimal("10000.00"),
            )
            assert account.cash == Decimal("140000.00")

        cash, withdrawable, frozen, _ = await _cash_state(account_id)
        assert cash == Decimal("140000.00"), "转出用旧余额，抹掉了并发入金"
        _assert_cash_invariant(cash, withdrawable, frozen)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_bind_playbook_returns_cash_after_concurrent_deposit() -> None:
    """预读形态：打法的响应现金必须是锁内值，不是路由预读的旧快照。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            await _deposit(principal_id, account_id, "50000.00")

            account = await BindAccountPlaybook(repo).execute(
                account_id=account_id, playbook_id=None
            )
            assert account.cash == Decimal("150000.00")

        cash, withdrawable, frozen, _ = await _cash_state(account_id)
        assert cash == Decimal("150000.00")
        _assert_cash_invariant(cash, withdrawable, frozen)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_contest_capital_move_does_not_overwrite_concurrent_deposit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预读形态：比赛资金通道按锁内现金算余额，不能拿旧行算再写回。"""
    principal_id = uuid.uuid4()
    account_id = await _seed_contest_account(principal_id)
    try:
        async with session_scope() as session:
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            assert held.withdrawable_cash == ZERO
            # 比赛账户的入账只加 cash（可提现恒 0）
            await _settle_cash(account_id, "50000.00", withdrawable=False)

            @asynccontextmanager
            async def _scope():
                yield SqlTradingRepository(session)

            monkeypatch.setattr(
                "app.competition.infrastructure.adapters.trading_repo_scope", _scope
            )
            adapter = TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]
            assert await adapter.credit(
                account_id,
                Decimal("10000.00"),
                note="test credit",
                dedupe_key="test:stale-writeback:credit",
                ledger_type="contest_prize",
            )

        cash, withdrawable, frozen, _ = await _cash_state(account_id)
        assert cash == Decimal("160000.00"), "比赛资金通道用旧行算余额，覆盖了并发入金"
        # 比赛账户 `withdrawable_cash` 恒 0（`Account.sync_withdrawable` 口径）；
        # `_move` 只改 cash，这里只钉「余额按锁内现金算」，不套个人账户三态不变量。
        assert withdrawable == ZERO
        assert frozen == Decimal("0.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_refund_sees_uncommitted_archived_at_in_same_transaction() -> None:
    """同事务未提交的 `archived_at` 必须对退款前的锁内重读可见，且默认保持列读。

    归档路径先 `update_account_archived_at`（Core UPDATE，未提交但在同一事务内已执行），
    随后 `refund_archived_account` 在同一事务里 `get_account_for_update` 重读；列读能看见
    这条未提交 UPDATE，退款后的 `save_account(locked)` 才把 `archived_at` 原样写回。
    行为上 `refresh=True` 也会看见同一事务的 UPDATE（它不是读旧值的触发器），但它是
    ORM `populate_existing`，在 `autoflush=False` 下会丢弃会话里未 flush 的改动；默认值
    是对调用方的契约，这里用签名断言钉住 `refresh=False`，避免把列读原语悄悄换成
    ORM 刷新。
    """
    refresh_default = inspect.signature(
        SqlTradingRepository.get_account_for_update
    ).parameters["refresh"].default
    assert refresh_default is False, (
        "get_account_for_update 的 refresh 默认必须保持 False（列读语义；"
        "改成 True 会把 refund 的读法换成 ORM 刷新）"
    )
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name)"
                    " VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": f"stale-writeback-{uuid.uuid4().hex[:10]}"},
            )
        ).scalar_one()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            account = await repo.get_account_for_update(account_id)
            assert account is not None and account.archived_at is None
            account.archived_at = now_utc()
            await repo.update_account_archived_at(account_id, account.archived_at)

            transfer = await refund_archived_account(repo, account)
            assert transfer is not None and transfer.amount == Decimal("100000.00")
            await session.commit()

        async with session_scope() as session:
            row = await session.get(CapitalAccount, account_id)
            assert row is not None
            assert row.cash == ZERO, "退款没落到现金"
            assert row.archived_at is not None, "退款把同一事务刚写的归档时间清空了"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )


async def test_get_account_refresh_semantics() -> None:
    """③ 护栏：锁定语义不是刷新语义；要新值必须显式 refresh。

    已知语义（不 refresh）：`get_account(for_update=True)` 命中身份映射，读到
    会话开始时的旧值——依赖同一会话未提交值的调用方（`refund_archived_account`）
    正是靠这一点，所以不能全局改默认行为。
    """
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")

            await _deposit(principal_id, account_id, "50000.00")
            assert held.cash == Decimal("100000.00"), "锁前实例仍是旧值，探针有效"

            stale = await repo.get_account(account_id, for_update=True)
            assert stale is not None and stale.cash == Decimal("100000.00")

            refreshed = await repo.get_account(account_id, refresh=True)
            assert refreshed is not None and refreshed.cash == Decimal("150000.00")

            locked_ref = await repo.get_account(account_id, for_update=True, refresh=True)
            assert locked_ref is not None and locked_ref.cash == Decimal("150000.00")

            # 列读原语始终是库里的值，与 refresh 无关
            column = await repo.get_account_for_update(account_id)
            assert column is not None and column.cash == Decimal("150000.00")
            column_ref = await repo.get_account_for_update(account_id, refresh=True)
            assert column_ref is not None and column_ref.cash == Decimal("150000.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)