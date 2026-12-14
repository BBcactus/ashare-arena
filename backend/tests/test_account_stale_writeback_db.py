"""真库回归（roadmap #20①③）：账户绑定/规则改动的陈旧整行回写。

为什么必须真库：旧值来自 SQLAlchemy 的 session 身份映射——同一会话先读过账户，
另一连接提交了入金/结算，再调用只改一个字段的用例。`get_account` 命中身份映射
会拿回读前的快照；`save_account` 按脏列比较落库，身份映射被显式刷新过
（`populate_existing` / `session.expire`）时，旧现金就成了「变化」，被写回覆盖
并发提交。只有真 Postgres + 真 `SqlTradingRepository` 能复现「提交可见、
身份映射不可见」。

覆盖：
① 改名 / 管理端改规则在锁前读过账户 → 并发入金/结算后不得把现金写回旧值；
③ `get_account(for_update=True)` 的身份映射语义是**已知且显式**的：
   不 refresh 读到旧值，refresh=True 或 `get_account_for_update` 读到新值。
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.trading.api import admin_account_routes
from app.trading.application.binding import RenameAccount
from app.trading.application.capital import AllocateCapital, EnsureUserCapital
from app.trading.infrastructure.models import CapitalAccount
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    _cleanup,
    _seed_account,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _cash_and_rules(account_id: uuid.UUID) -> tuple[Decimal, int]:
    async with session_scope() as session:
        row = await session.get(CapitalAccount, account_id)
        assert row is not None
        return row.cash, row.max_trades_per_day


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


class _RefreshAfterReadRepo(SqlTradingRepository):
    """读回旧账户后强制刷新身份映射，模拟同会话被显式刷新。

    `save_account` 按 ORM 脏列比较落库：身份映射未刷新时，等值旧列会因「未变化」
    被略过，掩盖陈旧回写。显式刷新（`populate_existing` / `session.expire`，或未来
    开启 `expire_on_commit`）会把差异暴露出来——此时旧领域对象一写库，并发
    入金/结算就被覆盖。
    """

    def __init__(self, session) -> None:
        super().__init__(session)
        self._armed = True

    async def get_account(self, account_id: uuid.UUID, *, for_update: bool = False):
        account = await super().get_account(account_id, for_update=for_update)
        if self._armed:
            # 首次读到的是锁前旧快照；随后会话被刷新，ORM 重新对齐到库里的新值
            self._armed = False
            self.session.expire_all()
        return account


async def test_rename_does_not_overwrite_concurrent_deposit() -> None:
    """改名只该改名字：锁前读到的现金不得覆盖并发入金。

    旧实现 `RenameAccount` 先 `get_account`（快照进身份映射）再 `save_account`；
    另一连接在两步之间提交了 +50000 入金。身份映射被刷新后（见
    `_RefreshAfterReadRepo`），`save_account` 把旧现金写回，覆盖并发入金。
    """
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = _RefreshAfterReadRepo(session)
            # 强制持有锁前的 ORM 实例（身份映射只持弱引用，不持有会被 GC 回收后重新
            # 读库，测不出陈旧回写）。真链路里由同会话更早的查询持有。
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            # T2：改名已读到旧账户、尚未加锁/写入时，另一连接入金并提交
            await _deposit(principal_id, account_id, "50000.00")
            assert held.cash == Decimal("100000.00"), "锁前实例仍是旧值，探针有效"

            account = await RenameAccount(repo).execute(
                account_id=account_id, name="并发入金后改名"
            )
            cash_after, _ = await _cash_and_rules(account_id)
            assert cash_after == Decimal("150000.00"), (
                "改名用旧账户整行回写，覆盖了并发入金"
            )
            # 返回值也必须反映库里的现金，而不是锁前快照
            assert account.cash == Decimal("150000.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_admin_rules_update_does_not_drop_concurrent_settlement_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理端只改规则：锁前读到的现金不得覆盖并发结算入账。

    结算（撮合成交/日终）在另一会话提交现金变化，管理端 PATCH 规则随后整行回写。
    """
    principal_id = uuid.uuid4()
    account_id = await _seed_account(principal_id)
    try:
        async with session_scope() as session:
            repo = _RefreshAfterReadRepo(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")

            # T2：一笔结算入账（卖出成交 +12000），独立事务提交
            async with session_scope() as other:
                await other.execute(
                    text(
                        "update capital_account set cash = cash + :delta"
                        " where id = :aid"
                    ),
                    {"delta": Decimal("12000.00"), "aid": account_id},
                )
            assert held.cash == Decimal("100000.00"), "锁前实例仍是旧值，探针有效"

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

            await admin_account_routes.admin_update_account_rules(
                SimpleNamespace(),
                account_id,
                admin_account_routes.AdminAccountRulesBody(max_trades_per_day=12),
                SimpleNamespace(user=SimpleNamespace(id="test-stale-writeback-admin")),
            )

        cash, max_trades = await _cash_and_rules(account_id)
        assert cash == Decimal("112000.00"), "改规则用旧账户整行回写，覆盖了并发结算"
        assert max_trades == 12, "规则本身没写进去"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)


async def test_get_account_for_update_refresh_semantics() -> None:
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
            assert stale is not None
            assert stale.cash == Decimal("100000.00"), "身份映射语义变了，须同步调用方"

            refreshed = await repo.get_account(account_id, for_update=True, refresh=True)
            assert refreshed is not None
            assert refreshed.cash == Decimal("150000.00")

            # 列读原语始终是库里的值，与 refresh 无关
            column = await repo.get_account_for_update(account_id)
            assert column is not None and column.cash == Decimal("150000.00")
            column_ref = await repo.get_account_for_update(account_id, refresh=True)
            assert column_ref is not None and column_ref.cash == Decimal("150000.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)