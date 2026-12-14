"""真库锁序回归（roadmap #20④ 残余）：清算不得「账户行 → 订单行」反向等待撮合。

基线缺陷：`LiquidateAccountAtMarket.execute` 直接锁账户行（无 advisory），随后在
`_cancel_open_orders` 里锁订单行；撮合是「advisory → 订单行 → 账户行 → 持仓行」。
清算持账户行等订单行、撮合持订单行等账户行 → 同一对 ABBA，真库报 `40P01`。

修复：清算在锁账户行之前先 `try_lock_account`（与 place/cancel/matcher 同序），
advisory 覆盖整个清算事务；拿不到按 `account.busy` 处理。撮合的 advisory 是
`pg_try_advisory_xact_lock`（非阻塞），因此清算不会被长时间阻塞，只是本轮跳过。

必须真库：行锁等待与死锁检测（40P01）只有真 Postgres 能给。
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.trading.application.liquidation import LiquidateAccountAtMarket, LiquidateOutcome
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    CODE,
    NOW,
    _cleanup,
    _place,
    _seed_account,
    _seed_position,
    _seed_security,
    _snapshot,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote
from tests.test_trading_place_order_lock_order_db import _wait_for_progress

pytestmark = pytest.mark.asyncio(loop_scope="session")


class _PauseAfterAccountLockRepo(SqlTradingRepository):
    """清算锁住账户行后暂停，给「撮合侧」留出可观测的并发窗口。"""

    def __init__(
        self,
        session: AsyncSession,
        reached: asyncio.Event,
        resume: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume
        self._fired = False

    async def get_account_for_update(self, account_id):
        account = await super().get_account_for_update(account_id)
        if not self._fired:
            self._fired = True
            self._reached.set()
            await self._resume.wait()
        return account


async def _run_liquidation(
    account_id: uuid.UUID,
    reached: asyncio.Event,
    resume: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        repo = _PauseAfterAccountLockRepo(session, reached, resume)
        try:
            results.append(
                await LiquidateAccountAtMarket(
                    repo, FakeMarket(_quote(), _book()), note="r120-liquidation"
                ).execute(account_id=account_id, now=NOW)
            )
        except DBAPIError as exc:
            errors.append(exc)
            await session.rollback()


async def _matching_side(
    account_id: uuid.UUID,
    order_id: int,
    *,
    order_locked: asyncio.Event,
    skipped: asyncio.Event,
    touched_account: asyncio.Event,
    release: asyncio.Event,
    errors: list[BaseException],
) -> None:
    """撮合一侧的锁序：advisory → 订单行 → 账户行（拿不到 advisory 就跳过本轮）。"""
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        repo = SqlTradingRepository(session)
        if not await repo.try_lock_account(account_id):
            skipped.set()
            await session.rollback()
            return
        fresh = await repo.get_order_for_update(order_id)
        assert fresh is not None
        order_locked.set()
        try:
            await repo.get_account_for_update(account_id)
            touched_account.set()
            await release.wait()
        except DBAPIError as exc:
            errors.append(exc)
        await session.rollback()


async def test_liquidation_takes_advisory_before_account_row() -> None:
    """清算与撮合不得互等成死锁；修复后撮合侧看到 advisory 被占、跳过本轮。

    基线：清算先持账户行，撮合拿 advisory + 订单行后等账户行；清算随后等订单行
    → 40P01。修复后清算先拿 advisory，撮合 `try_lock_account` 返回 false，清算
    正常完成（撤单 + 持仓折现），撮合侧不阻塞。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    placed = await _place(principal_id, side="sell", qty=100)
    assert placed.ok, placed
    order_id = placed.fact["id"]

    reached = asyncio.Event()
    resume = asyncio.Event()
    order_locked = asyncio.Event()
    skipped = asyncio.Event()
    touched_account = asyncio.Event()
    release = asyncio.Event()
    results: list = []
    errors: list[BaseException] = []
    liquidation = asyncio.create_task(
        _run_liquidation(account_id, reached, resume, results, errors)
    )
    matching = None
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        matching = asyncio.create_task(
            _matching_side(
                account_id,
                order_id,
                order_locked=order_locked,
                skipped=skipped,
                touched_account=touched_account,
                release=release,
                errors=errors,
            )
        )
        # 撮合侧要么拿到订单行（基线，随后进死锁），要么因 advisory 被占而跳过
        await _wait_for_progress(tasks=(matching,), events=(order_locked, skipped))
        resume.set()
        await _wait_for_progress(
            tasks=(liquidation, matching), events=(touched_account,)
        )
        release.set()
        await asyncio.wait_for(asyncio.gather(liquidation, matching), timeout=10)

        sqlstates = [getattr(exc.orig, "sqlstate", None) for exc in errors]
        assert "40P01" not in sqlstates, (
            f"清算与撮合互等成死锁（sqlstates={sqlstates}）"
        )
        assert errors == [], errors
        assert skipped.is_set(), "清算没拿 advisory：撮合侧仍能拿订单行"
        assert results and isinstance(results[0], LiquidateOutcome), results
        outcome = results[0]
        assert outcome.converted == Decimal("1000.00")
        assert outcome.cancelled_orders == 1

        snap = await _snapshot(account_id)
        assert [order.status for order in snap["orders"]] == ["cancelled"]
        assert snap["cash"] == Decimal("101000.00")
        assert snap["frozen_cash"] == Decimal("0.00")
        positions = {position.code: position for position in snap["positions"]}
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (0, 0, 0)
    finally:
        resume.set()
        release.set()
        for task in (liquidation, matching):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (liquidation, matching) if task is not None],
            return_exceptions=True,
        )
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)