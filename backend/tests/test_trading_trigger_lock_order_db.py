"""真库锁序回归（roadmap #20④）：触发引擎认领不得与清算交叉成环。

基线缺陷：`TriggerEngine._claim` 先锁本腿 trigger 行、再 `pause_siblings` 锁兄弟腿
（`list_triggers_by_oco_group` 按 id 升序）；清算的 `cancel_account_protections`
按 id 降序逐腿更新。两条相反方向的 trigger → trigger 遍历互等，真库报 `40P01`
（head/base 均可复现）。

修复：`_claim` 在锁 trigger 行之前先拿账户 advisory（与撮合/下单/撤单/清算同序）；
拿不到按账户忙碌跳过本轮，不写任何状态。OCO 两腿并发认领也会被同一把 advisory
串行化成「一腿成功、一腿本轮跳过」。

必须真库：多行行锁等待与死锁检测（40P01）只有真 Postgres 能给。
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.shared.kernel.trading_rules import Side
from app.trading.application.protection import cancel_account_protections
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.domain.trigger import (
    OcoRole,
    OrderTrigger,
    TriggerKind,
    TriggerStatus,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    CODE,
    NOW,
    _cleanup,
    _seed_account,
    _seed_position,
    _seed_security,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings
from tests.test_trading_place_order_lock_order_db import _wait_for_progress

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _leg(account_id: uuid.UUID, group: uuid.UUID, role: OcoRole) -> OrderTrigger:
    return OrderTrigger(
        account_id=account_id,
        code=CODE,
        side=Side.SELL,
        kind=TriggerKind.OCO_STOP if role is OcoRole.STOP else TriggerKind.OCO_PROFIT,
        status=TriggerStatus.ARMED,
        qty=100,
        reserved_qty=100,
        trigger_spec={"field": "price", "op": "lte", "value": "9.00"},
        action_spec={"type": "order", "price": "market", "qty": 100},
        oco_group=group,
        oco_role=role,
        armed_at=NOW,
    )


async def _seed_oco(account_id: uuid.UUID) -> tuple[int, int]:
    group = uuid.uuid4()
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        stop = await repo.add_trigger(_leg(account_id, group, OcoRole.STOP))
        profit = await repo.add_trigger(_leg(account_id, group, OcoRole.PROFIT))
        assert stop.id is not None and profit.id is not None
        return stop.id, profit.id


class _PauseAfterFirstTriggerLockRepo(SqlTradingRepository):
    """清算侧：每腿 flush 一次，第一腿拿到行锁后暂停，暴露交叉等待窗口。"""

    def __init__(
        self,
        session: AsyncSession,
        reached: asyncio.Event,
        resume: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume
        self._saved = 0

    async def save_trigger(self, trigger):
        await super().save_trigger(trigger)
        self._saved += 1
        if self._saved == 1:
            await self.flush()  # 让第一条 UPDATE 真正拿到行锁
            self._reached.set()
            await self._resume.wait()


class _SignalClaimRepo(SqlTradingRepository):
    """认领侧：锁住目标 trigger 行后发信号，测试据此放行清算的第二步。"""

    def __init__(
        self, session: AsyncSession, claimed_id: int, locked: asyncio.Event
    ) -> None:
        super().__init__(session)
        self._claimed_id = claimed_id
        self._locked = locked

    async def get_trigger_for_update(self, trigger_id):
        fresh = await super().get_trigger_for_update(trigger_id)
        if trigger_id == self._claimed_id:
            self._locked.set()
        return fresh


async def _cancel_with_pause(
    account_id: uuid.UUID,
    reached: asyncio.Event,
    resume: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    """清算同序：advisory → 账户行 → 逐腿（id 降序）更新 trigger。"""
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        repo = _PauseAfterFirstTriggerLockRepo(session, reached, resume)
        try:
            assert await repo.try_lock_account(account_id)
            await repo.get_account_for_update(account_id)
            results.append(
                await cancel_account_protections(repo, account_id, now=NOW)
            )
        except DBAPIError as exc:  # 死锁受害者可能是清算侧
            errors.append(exc)
            await session.rollback()


async def _claim_one(
    trigger: OrderTrigger,
    claimed_id: int,
    locked: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            await session.execute(text("set local deadlock_timeout = '100ms'"))
            yield _SignalClaimRepo(session, claimed_id, locked)

    engine = TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings())
    try:
        results.append(await engine._claim(trigger, _quote(), NOW))
    except DBAPIError as exc:
        errors.append(exc)


async def test_oco_claim_does_not_deadlock_with_liquidation() -> None:
    """OCO 认领（trigger 升序）与清算（trigger 降序）不得互等成死锁。

    基线：清算先锁 id 大的腿、认领锁 id 小的腿并在 `pause_siblings` 里要大的腿
    → `40P01`。修复后认领先拿 account advisory；清算持有它时认领返回 None（跳过），
    清算按自己的顺序撤完两条腿。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, _profit_id = await _seed_oco(account_id)

    async with session_scope() as session:
        trigger = await SqlTradingRepository(session).get_trigger(stop_id)
    assert trigger is not None

    reached = asyncio.Event()
    resume = asyncio.Event()
    claim_locked = asyncio.Event()
    cancel_results: list = []
    cancel_errors: list[BaseException] = []
    claim_results: list = []
    claim_errors: list[BaseException] = []

    cancel_task = asyncio.create_task(
        _cancel_with_pause(account_id, reached, resume, cancel_results, cancel_errors)
    )
    claim_task = None
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        claim_task = asyncio.create_task(
            _claim_one(trigger, stop_id, claim_locked, claim_results, claim_errors)
        )
        # 修复后认领直接返回；基线会锁住 stop 腿并卡在兄弟腿上。
        await _wait_for_progress(tasks=(claim_task,), events=(claim_locked,))
        resume.set()
        await asyncio.wait_for(
            asyncio.gather(cancel_task, claim_task), timeout=10
        )

        sqlstates = [
            getattr(exc.orig, "sqlstate", None)
            for exc in cancel_errors + claim_errors
        ]
        assert "40P01" not in sqlstates, (
            f"OCO 认领与清算互等成死锁（sqlstates={sqlstates}）"
        )
        assert cancel_errors == [], cancel_errors
        assert claim_errors == [], claim_errors
        assert claim_results == [None], claim_results

        async with session_scope() as session:
            statuses = (
                await session.execute(
                    text(
                        "select status from oms_order_trigger"
                        " where account_id = :aid order by id"
                    ),
                    {"aid": account_id},
                )
            ).scalars().all()
        assert statuses == ["cancelled", "cancelled"], statuses
    finally:
        resume.set()
        for task in (cancel_task, claim_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (cancel_task, claim_task) if task is not None],
            return_exceptions=True,
        )
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
