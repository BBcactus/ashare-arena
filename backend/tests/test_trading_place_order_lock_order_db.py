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
from app.shared.kernel.errors import DomainError
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.account_rules import AccountRules
from app.trading.domain.mandate import MandateLimits
from app.trading.domain.models import Account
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
_SET_FRESH_POSITION = (
    "update oms_position set qty_total = :qty, qty_available = :qty"
    " where account_id = :aid and code = :code"
)


class _SignalAdvisoryRepo(SqlTradingRepository):
    """place_order 拿到账户 advisory 就发信号：此后才会碰账户行/读持仓。"""

    def __init__(self, session: AsyncSession, reached: asyncio.Event) -> None:
        super().__init__(session)
        self._reached = reached
        self._fired = False

    async def try_lock_account(self, account_id):
        ok = await super().try_lock_account(account_id)
        if ok and not self._fired:
            self._fired = True
            self._reached.set()
        return ok


async def _hold_account_then_position(
    account_id: uuid.UUID,
    *,
    account_locked: asyncio.Event,
    advisory_taken: asyncio.Event,
    release: asyncio.Event,
    saw_position: asyncio.Event,
    errors: list[BaseException],
) -> None:
    """对手会话：按 `liquidation.execute` 的锁序（账户行 → 持仓行）持有两把锁。"""
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        await session.execute(text(_ACCOUNT_FOR_UPDATE), {"aid": account_id})
        account_locked.set()
        await advisory_taken.wait()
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
    advisory_taken: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        repo = _SignalAdvisoryRepo(session, advisory_taken)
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
    advisory_taken = asyncio.Event()
    release = asyncio.Event()
    saw_position = asyncio.Event()
    errors: list[BaseException] = []
    results: list = []
    adversary = asyncio.create_task(
        _hold_account_then_position(
            account_id,
            account_locked=account_locked,
            advisory_taken=advisory_taken,
            release=release,
            saw_position=saw_position,
            errors=errors,
        )
    )
    place = None
    try:
        await asyncio.wait_for(account_locked.wait(), timeout=10)
        place = asyncio.create_task(
            _place_buy_with_signal(principal_id, advisory_taken, results, errors)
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


# ---------------------------------------------------------------- P2-1 规则输入


async def _seed_account_with_room(
    principal_id: uuid.UUID, *, cash: str = "9000.00"
) -> uuid.UUID:
    """账户 mandate 拉到 100%，让 agent 自设规则成为唯一的仓位闸门。"""
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal(cash),
                cash=Decimal(cash),
                withdrawable_cash=Decimal(cash),
                rules=AccountRules(
                    mandate=MandateLimits(
                        max_position_pct=Decimal("1.00"),
                        max_gross_pct=Decimal("1.00"),
                        max_daily_loss_pct=Decimal("1.00"),
                        max_trades_per_day=100,
                    )
                ),
            )
        )
        assert account.id is not None
        return account.id


async def _seed_agent_with_binding_and_rule(
    account_id: uuid.UUID, *, max_pct: int = 50
) -> uuid.UUID:
    tag = f"r120-rule-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        agent_id = (
            await session.execute(
                text(
                    "insert into agent"
                    " (principal_id, name, role, memory_namespace)"
                    " values (:pid, :name, '稳健打板手', :ns) returning id"
                ),
                {"pid": uuid.uuid4(), "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        await session.execute(
            text(
                "insert into agent_account_binding (agent_id, account_id)"
                " values (:aid, :acc)"
            ),
            {"aid": agent_id, "acc": account_id},
        )
        await session.execute(
            text(
                "insert into trade_rule"
                " (agent_id, rule_type, params, enabled, source, note)"
                " values (:aid, 'max_position_pct', cast(:params as jsonb),"
                " true, 'agent', '')"
            ),
            {"aid": agent_id, "params": f'{{"max_pct": {max_pct}}}'},
        )
    return agent_id


async def _cleanup_agent(agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from agent_account_binding where agent_id = :aid"),
            {"aid": agent_id},
        )
        await session.execute(
            text("delete from trade_rule where agent_id = :aid"), {"aid": agent_id}
        )
        await session.execute(
            text("delete from audit_log where actor_id = :aid"),
            {"aid": str(agent_id)},
        )
        await session.execute(
            text("delete from agent where id = :aid"), {"aid": agent_id}
        )


class _PauseAtAdvisoryRepo(SqlTradingRepository):
    """第一次拿到 advisory 后暂停：给「并发成交改仓」留出确定的窗口。"""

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

    async def try_lock_account(self, account_id):
        ok = await super().try_lock_account(account_id)
        if ok and not self._fired:
            self._fired = True
            self._reached.set()
            await self._resume.wait()
        return ok


async def _place_buy_paused_at_advisory(
    account_id: uuid.UUID,
    agent_id: uuid.UUID,
    reached: asyncio.Event,
    resume: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        repo = _PauseAtAdvisoryRepo(session, reached, resume)
        try:
            results.append(
                await place_order(
                    repo,
                    FakeMarket(_quote(), _book()),
                    _settings(),
                    PlaceOrderCommand(
                        code=CODE,
                        side="buy",
                        price=Decimal("10.00"),
                        qty=400,
                        agent_id=agent_id,
                        account_id=account_id,
                    ),
                    principal_id=None,
                    now=NOW,
                )
            )
        except DomainError as exc:
            errors.append(exc)


async def test_buy_agent_rule_uses_post_advisory_position() -> None:
    """P2-1：agent 仓位规则必须读 advisory 之后的仓位，锁前快照不得放过超限单。

    场景：100 股 @10、权益约 1 万，买 400 股后旧快照算 50%（上限 50 放行）。
    下单拿到 advisory 的瞬间，并发成交把持仓改成 200 股（市值 2000），
    规则重算 6000/11000 = 54.5% → 必须拒 `rule.max_position_pct`。

    变异守卫：把持仓读移回 advisory 之前（旧实现），本用例红——陈旧快照放行，
    订单成功入队，`errors` 为空。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account_with_room(principal_id)
    await _seed_position(account_id, qty=100)
    agent_id = await _seed_agent_with_binding_and_rule(account_id)

    reached = asyncio.Event()
    resume = asyncio.Event()
    results: list = []
    errors: list[BaseException] = []
    task = asyncio.create_task(
        _place_buy_paused_at_advisory(
            account_id, agent_id, reached, resume, results, errors
        )
    )
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        # advisory 已被下单侧持有，但仓位还没读；并发成交提交新的持仓。
        async with session_scope() as other:
            # 真实现若退回「锁前 `FOR UPDATE` 读持仓」：这里会等该行锁直到超时
            # （55P03），用例确定性地红，而不是把测试挂死。
            await other.execute(text("set local lock_timeout = '300ms'"))
            await other.execute(
                text(_SET_FRESH_POSITION),
                {"qty": 200, "aid": account_id, "code": CODE},
            )
        resume.set()
        await asyncio.wait_for(task, timeout=10)

        assert errors, f"advisory 后的仓位读没有生效，订单被放过：{results}"
        assert isinstance(errors[0], DomainError), errors
        assert getattr(errors[0], "code", None) == "rule.max_position_pct", errors
        assert results == [], results

        snap = await _snapshot(account_id)
        assert snap["orders"] == []
        positions = {position.code: position for position in snap["positions"]}
        assert positions[CODE].qty_total == 200
        assert positions[CODE].frozen_qty == 0
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await _cleanup_agent(agent_id)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# --------------------------------------------------- 保护子单：advisory 先行


class _RecordCallsRepo(SqlTradingRepository):
    """记录 advisory / 持仓读的真实调用顺序。"""

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.calls: list[str] = []

    async def try_lock_account(self, account_id):
        self.calls.append("advisory")
        return await super().try_lock_account(account_id)

    async def get_position(self, account_id, code, *, for_update: bool = False):
        self.calls.append("position")
        return await super().get_position(account_id, code, for_update=for_update)


async def _hold_advisory_then_position(
    account_id: uuid.UUID,
    *,
    held: asyncio.Event,
    release: asyncio.Event,
) -> None:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        assert await repo.try_lock_account(account_id)
        await session.execute(
            text(_POSITION_FOR_UPDATE), {"aid": account_id, "code": CODE}
        )
        held.set()
        await release.wait()
        await session.rollback()


async def test_trigger_child_takes_advisory_before_position_lock() -> None:
    """保护子单在锁持仓行之前必须先拿账户 advisory（324F-4B7Q）。

    对手（清算同序）持有 advisory + 持仓行；子单下单应先看到 advisory 被占，
    按 `account.busy` 返回，**不碰**持仓行。变异守卫：去掉子单的 advisory 检查，
    下单会去锁持仓行，`lock_timeout` 后报 55P03（本用例红）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)

    held = asyncio.Event()
    release = asyncio.Event()
    adversary = asyncio.create_task(
        _hold_advisory_then_position(account_id, held=held, release=release)
    )
    errors: list[BaseException] = []
    calls: list[str] = []
    try:
        await asyncio.wait_for(held.wait(), timeout=10)
        async with session_scope() as session:
            await session.execute(text("set local lock_timeout = '300ms'"))
            repo = _RecordCallsRepo(session)
            calls = repo.calls
            try:
                await place_order(
                    repo,
                    FakeMarket(_quote(), _book()),
                    _settings(),
                    PlaceOrderCommand(
                        code=CODE,
                        side="sell",
                        price=Decimal("10.00"),
                        qty=100,
                        origin="risk_trigger",
                        parent_trigger_id=1,
                    ),
                    principal_id=principal_id,
                    now=NOW,
                )
            except DomainError as exc:
                errors.append(exc)
            except DBAPIError as exc:
                errors.append(exc)

        assert calls == ["advisory"], f"子单先碰了持仓行：{calls}"
        assert errors and isinstance(errors[0], DomainError), errors
        assert getattr(errors[0], "code", None) == "account.busy", errors

        snap = await _snapshot(account_id)
        assert snap["orders"] == []
        positions = {position.code: position for position in snap["positions"]}
        assert (positions[CODE].qty_total, positions[CODE].frozen_qty) == (100, 0)
    finally:
        release.set()
        if not adversary.done():
            adversary.cancel()
        await asyncio.gather(adversary, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)