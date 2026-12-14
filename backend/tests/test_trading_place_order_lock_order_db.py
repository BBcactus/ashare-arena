"""真库锁序回归（roadmap #20④）：BUY 下单向不得锁持仓行。

基线缺陷：`place_order` 不区分方向，先 `get_position(..., for_update=True)`；
BUY 随后再取账户咨询锁与账户行。而清算（`liquidation.execute`：账户行 →
持仓行）与撮合（advisory → 订单 → 账户 → 持仓）方向相反。已有持仓的股票
加仓（BUY）时两把行锁互等，Postgres 报 `40P01`（deadlock detected）。

为什么对手用「账户行 → 持仓行」而不是只拿 advisory：账户咨询锁是
`pg_try_advisory_xact_lock`（非阻塞），对手持有 advisory 时下单直接
`account.busy` 返回（`orders.py` 的 `try_lock_account` 分支），不会等待，
构不成环；真正成环的是「账户行 ⇄ 持仓行」。

必须真库：行锁等待与死锁检测（40P01 / 55P03）只有真 Postgres 能给。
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
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    CODE,
    FROZEN,
    NOW,
    _cleanup,
    _seed_account,
    _seed_position,
    _seed_security,
    _snapshot,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

_ACCOUNT_FOR_UPDATE = (
    "select 1 from capital_account where id = :aid for update"
)
_POSITION_FOR_UPDATE = (
    "select 1 from oms_position where account_id = :aid and code = :code for update"
)
_BUMP_FROZEN = (
    "update oms_position set frozen_qty = frozen_qty + :delta"
    " where account_id = :aid and code = :code"
)


class _SignalPositionReadRepo(SqlTradingRepository):
    """持仓读一返回就发信号：基线此时已持行锁，修复后只是一次普通读。"""

    def __init__(self, session: AsyncSession, reached: asyncio.Event) -> None:
        super().__init__(session)
        self._reached = reached

    async def get_position(self, account_id, code, *, for_update: bool = False):
        position = await super().get_position(account_id, code, for_update=for_update)
        if code == CODE:
            self._reached.set()
        return position


async def _hold_account_then_position(
    account_id: uuid.UUID,
    *,
    account_locked: asyncio.Event,
    position_read: asyncio.Event,
    release: asyncio.Event,
    saw_position: asyncio.Event,
    errors: list[BaseException],
) -> None:
    """对手会话：按 `liquidation.execute` 的锁序（账户行 → 持仓行）持有两把锁。"""
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        await session.execute(text(_ACCOUNT_FOR_UPDATE), {"aid": account_id})
        account_locked.set()
        await position_read.wait()
        try:
            await session.execute(
                text(_POSITION_FOR_UPDATE), {"aid": account_id, "code": CODE}
            )
            saw_position.set()
            await release.wait()
        except DBAPIError as exc:  # 死锁受害者可能是对手这一侧
            errors.append(exc)
        await session.rollback()


async def _place_buy_with_signal(
    principal_id: uuid.UUID,
    position_read: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        repo = _SignalPositionReadRepo(session, position_read)
        try:
            results.append(
                await place_order(
                    repo,
                    FakeMarket(_quote(), _book()),
                    _settings(),
                    PlaceOrderCommand(
                        code=CODE, side="buy", price=Decimal("10.00"), qty=100
                    ),
                    principal_id=principal_id,
                    now=NOW,
                )
            )
        except DBAPIError as exc:
            errors.append(exc)
            await session.rollback()


async def _wait_for_progress(
    *,
    tasks: tuple[asyncio.Task, ...] = (),
    events: tuple[asyncio.Event, ...] = (),
    timeout: float = 10,
) -> None:
    """等「任一任务结束」或「任一事件置位」，不靠固定 sleep 猜时序。"""
    done = asyncio.Event()
    for task in tasks:
        task.add_done_callback(lambda _t: done.set())
    watchers = [asyncio.create_task(_set_when(event, done)) for event in events]
    try:
        await asyncio.wait_for(done.wait(), timeout=timeout)
    finally:
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


async def _set_when(event: asyncio.Event, done: asyncio.Event) -> None:
    await event.wait()
    done.set()


async def test_buy_add_position_does_not_deadlock_with_account_row_holder() -> None:
    """已有持仓的 BUY 加仓：不得因「持仓行 → 账户行」与清算/撮合互等而死锁。

    基线（`for_update=True`）：下单先锁持仓行，对手按账户行 → 持仓行加锁，
    两把行锁互等，任一侧收到 40P01；本用例红。修复后下单不锁持仓行，
    对手拿到持仓行、下单等对手释放账户行后成功入队。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)

    account_locked = asyncio.Event()
    position_read = asyncio.Event()
    release = asyncio.Event()
    saw_position = asyncio.Event()
    errors: list[BaseException] = []
    results: list = []
    adversary = asyncio.create_task(
        _hold_account_then_position(
            account_id,
            account_locked=account_locked,
            position_read=position_read,
            release=release,
            saw_position=saw_position,
            errors=errors,
        )
    )
    place = None
    try:
        await asyncio.wait_for(account_locked.wait(), timeout=10)
        place = asyncio.create_task(
            _place_buy_with_signal(principal_id, position_read, results, errors)
        )
        # 任一方结束（基线死锁受害者）或对手已拿到持仓行（修复后）就放行对手
        await _wait_for_progress(tasks=(place, adversary), events=(saw_position,))
        release.set()
        await asyncio.wait_for(asyncio.gather(place, adversary), timeout=10)

        sqlstates = [getattr(exc.orig, "sqlstate", None) for exc in errors]
        assert "40P01" not in sqlstates, (
            f"BUY 加仓与账户行持有者互等成死锁（sqlstates={sqlstates}）"
        )
        assert errors == [], errors
        assert results and results[0].ok, results

        snap = await _snapshot(account_id)
        assert [order.status for order in snap["orders"]] == ["submitted"]
        assert snap["frozen_cash"] == FROZEN
        positions = {position.code: position for position in snap["positions"]}
        assert (positions[CODE].qty_total, positions[CODE].frozen_qty) == (100, 0), (
            "BUY 不应改动持仓行"
        )
    finally:
        release.set()
        for task in (place, adversary):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (place, adversary) if task is not None],
            return_exceptions=True,
        )
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_buy_add_position_does_not_wait_on_locked_position_row() -> None:
    """持仓行被他人锁住时，已有持仓的 BUY 仍必须能下单（lock_timeout 内成功）。

    基线在 `get_position(for_update=True)` 上等待行锁，300ms 后报 55P03。
    修复后这是普通 SELECT（MVCC 不阻塞），下单正常入队。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)

    try:
        async with session_scope() as holder:
            await holder.execute(
                text(_POSITION_FOR_UPDATE), {"aid": account_id, "code": CODE}
            )
            try:
                async with session_scope() as session:
                    await session.execute(text("set local lock_timeout = '300ms'"))
                    result = await place_order(
                        SqlTradingRepository(session),
                        FakeMarket(_quote(), _book()),
                        _settings(),
                        PlaceOrderCommand(
                            code=CODE, side="buy", price=Decimal("10.00"), qty=100
                        ),
                        principal_id=principal_id,
                        now=NOW,
                    )
            finally:
                await holder.rollback()

        assert result.ok, result
        snap = await _snapshot(account_id)
        assert [order.status for order in snap["orders"]] == ["submitted"]
        assert snap["frozen_cash"] == FROZEN
        positions = {position.code: position for position in snap["positions"]}
        assert (positions[CODE].qty_total, positions[CODE].frozen_qty) == (100, 0)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _PauseAfterPositionLockRepo(SqlTradingRepository):
    """持仓读返回后暂停，给并发更新留出可观测的窗口（不论是否 for_update）。"""

    def __init__(
        self,
        session: AsyncSession,
        reached: asyncio.Event,
        resume: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume

    async def get_position(self, account_id, code, *, for_update: bool = False):
        position = await super().get_position(account_id, code, for_update=for_update)
        if code == CODE:
            # 不论 for_update：变异成普通读时也要停在同一个窗口，
            # 让「并发更新是否被行锁挡住」成为断言，而不是超时。
            self._reached.set()
            await self._resume.wait()
        return position


async def _place_sell_paused(
    principal_id: uuid.UUID,
    reached: asyncio.Event,
    resume: asyncio.Event,
    results: list,
) -> None:
    async with session_scope() as session:
        repo = _PauseAfterPositionLockRepo(session, reached, resume)
        results.append(
            await place_order(
                repo,
                FakeMarket(_quote(), _book()),
                _settings(),
                PlaceOrderCommand(code=CODE, side="sell", price=Decimal("10.00"), qty=100),
                principal_id=principal_id,
                now=NOW,
            )
        )


async def test_sell_place_order_still_locks_position_row() -> None:
    """SELL 冻 `frozen_qty` 前必须持持仓行锁：并发更新在锁窗口内被阻塞。

    变异守卫：把 `for_update=(side is Side.SELL)` 改成 `False` 时本用例红——
    并发 `frozen_qty + 50` 会立刻提交，随后卖单按旧值整行回写把它冲掉。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=300)

    reached = asyncio.Event()
    resume = asyncio.Event()
    results: list = []
    task = asyncio.create_task(
        _place_sell_paused(principal_id, reached, resume, results)
    )
    outcome: list[str] = []
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)

        async with session_scope() as other:
            try:
                await other.execute(text("set local lock_timeout = '200ms'"))
                await other.execute(
                    text(_BUMP_FROZEN),
                    {"delta": 50, "aid": account_id, "code": CODE},
                )
                outcome.append("applied")
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "55P03", exc
                await other.rollback()
                outcome.append("blocked")

        resume.set()
        await asyncio.wait_for(task, timeout=10)
        assert outcome == ["blocked"], "SELL 锁内读持仓没有持行锁，并发冻结直接写入"

        # 锁释放后并发冻结才落地（模拟晚到的成交/冻结）
        async with session_scope() as other:
            await other.execute(
                text(_BUMP_FROZEN), {"delta": 50, "aid": account_id, "code": CODE}
            )

        assert results and results[0].ok, results
        snap = await _snapshot(account_id)
        positions = {position.code: position for position in snap["positions"]}
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (300, 300, 150), "卖单冻结覆盖了并发提交的 50 股冻结"
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)