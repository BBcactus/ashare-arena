"""真库回归（item 85）：下单原子性与账户并发写。

P0-1：protect 校验失败 / `protection_enabled=false` 时，订单不得入队、资金不得冻结，
      但 `trading.order_rejected` 事件仍要发出。
P0-2：下单与入金/成交并发时，不得用陈旧账户对象整行回写，覆盖对方已提交的变更。

为什么必须真库：事务边界、SQLAlchemy identity map 刷新、advisory/行锁交错只有真
Postgres 能复现；行情用假桩（价格完全可控），仓储与事务用真实
`SqlTradingRepository` + 真实 `session_scope`。

**必须真库**：本文件不做「DB 不可达则 skip」探测，连不上测试库会直接失败（CI 自带
Postgres）；本地用 `ARENA_TEST_DATABASE_URL` 指向临时库（`alembic upgrade head` 后跑）。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.infrastructure.models import Security as SecurityRow
from app.shared.events.infrastructure.models import Event
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Fee, Side
from app.trading.application.auction import SettleOpenAuction
from app.trading.application.capital import AllocateCapital, EnsureUserCapital
from app.trading.application.liquidation import LiquidateAccountAtMarket
from app.trading.application.matching import OrderMatcher, terminate_archived_order
from app.trading.application.orders import (
    PlaceOrderCommand,
    cancel_order,
    expire_open_orders,
    place_order,
)
from app.trading.domain.matching import FillPlan, MatchPlan, plan_fills
from app.trading.domain.models import (
    Account,
    MatchSummary,
    Position,
)
from app.trading.infrastructure.models import (
    CapitalAccount,
    OmsOrder,
    OmsOrderTrigger,
    OmsPosition,
    OmsTrade,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600000"
CODE2 = "600001"
NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)
#: 100 股 @10.00 的冻结 = 1000.00 + 最低佣金 5.00 + 过户费 0.01
FROZEN = Decimal("1005.01")


async def _tighten_deadlock_timeout(session: AsyncSession) -> None:
    """把死锁检测间隔压到 100ms，让 ABBA 场景在用例时限内报 40P01。

    `deadlock_timeout` 是 SUSET 参数：用普通角色（如 `ashare_arena_app`）连库时
    `SET` 会报 `permission denied to set parameter "deadlock_timeout"`。这里降级
    ——Postgres 默认 1s 一样能检出死锁，只是等待更久，用例的 10s 时限仍然够。
    """
    try:
        async with session.begin_nested():
            await session.execute(text("set local deadlock_timeout = '100ms'"))
    except DBAPIError:
        pass


async def _seed_security(code: str = CODE) -> bool:
    """确保 `securities` 有该代码；返回是否是本用例插入的（清理时只删自己插的）。"""
    async with session_scope() as session:
        exists = (
            await session.execute(
                text("select 1 from securities where code = :code"), {"code": code}
            )
        ).scalar_one_or_none()
        if exists:
            return False
        session.add(SecurityRow(code=code, name="浦发银行", market="SH", board="main"))
    return True


async def _seed_account(principal_id: UUID, *, cash: str = "100000.00") -> UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal(cash),
                cash=Decimal(cash),
                withdrawable_cash=Decimal(cash),
            )
        )
        assert account.id is not None
        return account.id


async def _seed_position(
    account_id: UUID, *, code: str = CODE, qty: int = 100, last_price: str = "10.00"
) -> None:
    async with session_scope() as session:
        await SqlTradingRepository(session).save_position(
            Position(
                account_id=account_id,
                code=code,
                qty_total=qty,
                qty_available=qty,
                last_price=Decimal(last_price),
            )
        )


async def _cleanup(
    account_id: UUID,
    principal_id: UUID,
    *,
    security_inserted: bool,
    extra_security_codes: tuple[str, ...] = (),
) -> None:
    async with session_scope() as session:
        for table in (
            "oms_trade",
            "oms_ledger",
            "oms_order_trigger",
            "oms_order",
            "oms_position",
            "oms_roll",
            "risk_breaker",
        ):
            await session.execute(
                text(f"delete from {table} where account_id = :aid"), {"aid": account_id}
            )
        await session.execute(
            text(
                "delete from capital_transfer"
                " where account_id = :aid or principal_id = :pid"
            ),
            {"aid": account_id, "pid": principal_id},
        )
        await session.execute(
            text("delete from user_capital where principal_id = :pid"),
            {"pid": principal_id},
        )
        await session.execute(
            text("delete from audit_log where actor_id = :pid"),
            {"pid": str(principal_id)},
        )
        await session.execute(
            text("delete from event where payload->>'account_id' = :sid"),
            {"sid": str(account_id)},
        )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )
        if security_inserted:
            await session.execute(
                text("delete from securities where code = :code"), {"code": CODE}
            )
        for code in extra_security_codes:
            await session.execute(
                text("delete from securities where code = :code"), {"code": code}
            )


async def _cleanup_settlements(codes: tuple[str, ...], *, trade_date: date = TODAY) -> None:
    """删掉本用例写下的竞价结算台账行（表上没有 account_id，不能走 `_cleanup`）。"""
    async with session_scope() as session:
        for code in codes:
            await session.execute(
                text(
                    "delete from oms_auction_settlement"
                    " where trade_date = :d and code = :c"
                ),
                {"d": trade_date, "c": code},
            )


async def _snapshot(account_id: UUID) -> dict:
    async with session_scope() as session:
        account = await session.get(CapitalAccount, account_id)
        assert account is not None
        orders = (
            (
                await session.execute(
                    select(OmsOrder)
                    .where(OmsOrder.account_id == account_id)
                    .order_by(OmsOrder.id)
                )
            )
            .scalars()
            .all()
        )
        triggers = (
            (
                await session.execute(
                    select(OmsOrderTrigger).where(
                        OmsOrderTrigger.account_id == account_id
                    )
                )
            )
            .scalars()
            .all()
        )
        trades = (
            (
                await session.execute(
                    select(OmsTrade).where(OmsTrade.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
        positions = (
            (
                await session.execute(
                    select(OmsPosition).where(OmsPosition.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
        rejected = (
            (
                await session.execute(
                    select(Event).where(
                        Event.type == "trading.order_rejected",
                        Event.payload["account_id"].astext == str(account_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        return {
            "cash": account.cash,
            "frozen_cash": account.frozen_cash,
            "withdrawable_cash": account.withdrawable_cash,
            "orders": orders,
            "triggers": triggers,
            "trades": trades,
            "positions": positions,
            "rejected": rejected,
        }


async def _place(
    principal_id: UUID,
    *,
    protect: dict | None = None,
    settings=None,
    side: str = "buy",
    qty: int = 100,
    code: str = CODE,
):
    """独立事务里跑一次 place_order；异常原样抛出，拒单事件由用例自己看库。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        return await place_order(
            repo,
            FakeMarket(_quote(), _book()),
            settings or _settings(),
            PlaceOrderCommand(
                code=code,
                side=side,
                price=Decimal("10.00"),
                qty=qty,
                protect=protect,
            ),
            principal_id=principal_id,
            now=NOW,
        )


# ---------------------------------------------------------------- P0-1 拒单原子性


async def test_rejected_protect_validation_leaves_no_order_and_no_freeze() -> None:
    """protect 校验失败（止损价高于现价）→ 无订单行、无冻结、无触发单，拒单事件照发。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        with pytest.raises(InvalidArgument) as exc:
            await _place(
                principal_id, protect={"stop_loss_price": "10.50"}
            )
        assert exc.value.code == "trigger.price_invalid"

        snap = await _snapshot(account_id)
        assert snap["orders"] == []
        assert snap["triggers"] == []
        assert snap["trades"] == []
        assert snap["frozen_cash"] == Decimal("0.00")
        assert snap["cash"] == Decimal("100000.00")
        assert [e.payload["reason_code"] for e in snap["rejected"]] == [
            "trigger.price_invalid"
        ]
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


@pytest.mark.parametrize(
    "protect",
    [
        # 1e100：旧实现在 build_protection_triggers 里抛 decimal.InvalidOperation → 500
        {"take_profit_price": "1e100"},
        # 1e-100：旧实现静默量化成 0.00，触发单永不命中 = 没有止损
        {"stop_loss_price": "1e-100"},
    ],
)
async def test_extreme_protect_price_rejected_before_persistence(protect) -> None:
    """量级/精度非法的 protect 价格 → `trigger.price_invalid`，且无订单/冻结/触发单。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        with pytest.raises(InvalidArgument) as exc:
            await _place(principal_id, protect=protect)
        assert exc.value.code == "trigger.price_invalid"

        snap = await _snapshot(account_id)
        assert snap["orders"] == []
        assert snap["triggers"] == []
        assert snap["trades"] == []
        assert snap["frozen_cash"] == Decimal("0.00")
        assert snap["cash"] == Decimal("100000.00")
        assert [e.payload["reason_code"] for e in snap["rejected"]] == [
            "trigger.price_invalid"
        ]
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


@pytest.mark.parametrize("action_field", ["stop_action", "take_action"])
@pytest.mark.parametrize("value", ["1e100", "1e-100", "0.001", "0.000"])
async def test_invalid_action_price_rejected_before_persistence(
    action_field, value
) -> None:
    """动作限价极端/非分价 → `trigger.price_invalid`，不是 500，也不留任何业务写。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        protect = {
            "stop_loss_price": "9.50",
            action_field: {"type": "limit", "price": value},
        }
        with pytest.raises(InvalidArgument) as exc:
            await _place(principal_id, protect=protect)
        assert exc.value.code == "trigger.price_invalid"
        assert exc.value.detail == {"field": f"{action_field}.price", "value": value}

        snap = await _snapshot(account_id)
        assert snap["orders"] == []
        assert snap["triggers"] == []
        assert snap["trades"] == []
        assert snap["frozen_cash"] == Decimal("0.00")
        assert snap["cash"] == Decimal("100000.00")
        assert [e.payload["reason_code"] for e in snap["rejected"]] == [
            "trigger.price_invalid"
        ]
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_disabled_protection_rejects_before_persistence() -> None:
    """`protection_enabled=false` 带 protect → 无订单行、无冻结，拒单事件照发。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        settings = _settings()
        settings.protection_enabled = False
        with pytest.raises(InvalidArgument) as exc:
            await _place(
                principal_id,
                protect={"stop_loss_price": "9.50"},
                settings=settings,
            )
        assert exc.value.code == "trigger.disabled"

        snap = await _snapshot(account_id)
        assert snap["orders"] == []
        assert snap["triggers"] == []
        assert snap["frozen_cash"] == Decimal("0.00")
        assert snap["cash"] == Decimal("100000.00")
        assert [e.payload["reason_code"] for e in snap["rejected"]] == [
            "trigger.disabled"
        ]
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_protected_buy_persists_order_freeze_and_triggers() -> None:
    """正常保护单：订单入队、冻结 1005.01、两条保护腿绑定到父单。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        result = await _place(
            principal_id,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        assert result.ok, result

        snap = await _snapshot(account_id)
        assert len(snap["orders"]) == 1
        order = snap["orders"][0]
        assert order.status == "submitted"
        assert snap["frozen_cash"] == FROZEN
        assert len(snap["triggers"]) == 2
        assert {t.status for t in snap["triggers"]} == {"pending_fill"}
        assert {t.parent_order_id for t in snap["triggers"]} == {order.id}
        assert result.fact["protection"]["trigger_ids"] == sorted(
            t.id for t in snap["triggers"]
        )
        assert snap["rejected"] == []
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ---------------------------------------------------------------- P0-2 并发不丢更新


class _PausingRepo(SqlTradingRepository):
    """读到证券主数据后暂停，制造「账户已读、尚未写入」的并发窗口。"""

    def __init__(
        self,
        session: AsyncSession,
        reached: asyncio.Event,
        resume: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume

    async def security(self, code: str):
        result = await super().security(code)
        self._reached.set()
        await self._resume.wait()
        return result


async def _place_paused(
    principal_id: UUID,
    reached: asyncio.Event,
    resume: asyncio.Event,
    results: list,
) -> None:
    async with session_scope() as session:
        repo = _PausingRepo(session, reached, resume)
        results.append(
            await place_order(
                repo,
                FakeMarket(_quote(), _book()),
                _settings(),
                PlaceOrderCommand(
                    code=CODE,
                    side="buy",
                    price=Decimal("10.00"),
                    qty=100,
                ),
                principal_id=principal_id,
                now=NOW,
            )
        )


async def test_concurrent_deposit_is_not_lost_by_stale_account_write() -> None:
    """下单与入金并发：入金提交后，下单不得用陈旧对象把 cash 写回旧值。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    reached, resume = asyncio.Event(), asyncio.Event()
    results: list = []
    task = asyncio.create_task(_place_paused(principal_id, reached, resume, results))
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        # T2：真实入金用例，独立会话/事务；此时 T1 已读账户、尚未加锁/写入
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            await EnsureUserCapital(repo).execute(principal_id)
            await AllocateCapital(repo).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount=Decimal("50000.00"),
            )
        resume.set()
        await asyncio.wait_for(task, timeout=10)

        assert results and results[0].ok, results
        snap = await _snapshot(account_id)
        assert snap["cash"] == Decimal("150000.00"), "入金被下单的陈旧整行回写抹掉"
        assert snap["frozen_cash"] == FROZEN
        assert len(snap["orders"]) == 1
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_concurrent_orders_freeze_is_additive() -> None:
    """并发两笔买单：两笔都入队时冻结必须叠加，不能被后写者覆盖成一笔。

    旧实现两笔都拿锁前读到的 `frozen_cash=0` 做加法再整行回写，后提交者把先提交
    者的冻结覆盖掉——两笔委托只冻一笔的钱。修复后 T1 锁内重读看到 T2 已冻结的
    1005.01，最终冻结 2010.02。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    reached, resume = asyncio.Event(), asyncio.Event()
    results: list = []
    task = asyncio.create_task(_place_paused(principal_id, reached, resume, results))
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        # T2：完整跑完一笔买单（加锁、重读、冻结、提交）
        second = await _place(principal_id)
        assert second.ok, second
        resume.set()
        await asyncio.wait_for(task, timeout=10)

        assert results and results[0].ok, results
        snap = await _snapshot(account_id)
        assert len(snap["orders"]) == 2
        assert snap["frozen_cash"] == FROZEN * 2, "冻结被陈旧对象的整行回写覆盖"
        assert snap["cash"] == Decimal("100000.00")
        assert snap["rejected"] == []
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _PausingLockRepo(SqlTradingRepository):
    """在 `try_lock_account` 前暂停：账户已按旧值读入身份映射，加锁重读必须绕过它。"""

    def __init__(
        self,
        session: AsyncSession,
        reached: asyncio.Event,
        resume: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume

    async def try_lock_account(self, account_id: UUID) -> bool:
        self._reached.set()
        await self._resume.wait()
        return await super().try_lock_account(account_id)


async def _cancel_paused(
    principal_id: UUID,
    order_id: int,
    reached: asyncio.Event,
    resume: asyncio.Event,
    results: list,
) -> None:
    async with session_scope() as session:
        repo = _PausingLockRepo(session, reached, resume)
        results.append(
            await cancel_order(
                repo, _settings(), order_id, principal_id=principal_id, now=NOW
            )
        )


async def test_cancel_releases_freeze_and_rereads_cash_under_lock() -> None:
    """撤单释放冻结，且锁内重读不能用锁前旧对象：暂停在加锁前时并发入金不得被抹掉。

    旧实现：`cancel_order` 锁前读过账户（cash=100000），加锁后
    `get_account(for_update=True)` 命中身份映射拿回旧对象，整行回写把并发入金
    +50000 抹掉。修复后锁内重读拿到 150000，只解冻本单的 1005.01。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        order_id = placed.fact["id"]
        assert (await _snapshot(account_id))["frozen_cash"] == FROZEN

        reached, resume = asyncio.Event(), asyncio.Event()
        results: list = []
        task = asyncio.create_task(
            _cancel_paused(principal_id, order_id, reached, resume, results)
        )
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            # T2：真实入金 +50000，独立会话/事务；此时撤单已读账户、尚未加锁
            async with session_scope() as session:
                repo = SqlTradingRepository(session)
                await EnsureUserCapital(repo).execute(principal_id)
                await AllocateCapital(repo).execute(
                    principal_id=principal_id,
                    account_id=account_id,
                    amount=Decimal("50000.00"),
                )
            resume.set()
            await asyncio.wait_for(task, timeout=10)

            assert results and results[0].ok, results
            snap = await _snapshot(account_id)
            assert snap["cash"] == Decimal("150000.00"), "入金被撤单的陈旧整行回写抹掉"
            assert snap["frozen_cash"] == Decimal("0.00"), "撤单必须释放本单冻结"
            assert snap["withdrawable_cash"] == Decimal("150000.00")
            assert [o.status for o in snap["orders"]] == ["cancelled"]
        finally:
            resume.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_concurrent_fill_is_not_lost_by_stale_account_write() -> None:
    """下单与成交回报并发：成交提交后，下单不得把 cash/frozen 写回旧值。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        # 先挂一张买单：冻结 1005.01，并记下今日基准（day_start_equity）
        first = await _place(principal_id)
        assert first.ok, first
        order_id = first.fact["id"]

        reached, resume = asyncio.Event(), asyncio.Event()
        results: list = []
        task = asyncio.create_task(
            _place_paused(principal_id, reached, resume, results)
        )
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            # T2：真实成交结算（matcher 的 settle_fills），独立会话/事务
            async with session_scope() as session:
                repo = SqlTradingRepository(session)
                order = await repo.get_order(order_id)
                assert order is not None
                account = await repo.get_account(account_id, for_update=True)
                assert account is not None
                plan = plan_fills(
                    side=Side.BUY,
                    limit_price=Decimal("10.00"),
                    remaining_qty=order.remaining_qty,
                    book=_book(),
                )
                assert plan.fills
                await OrderMatcher.settle_fills(
                    repo=repo,
                    order=order,
                    account=account,
                    position=None,
                    plan=plan,
                    quote=_quote(),
                    now=NOW,
                    summary=MatchSummary(),
                    protection_enabled=False,
                    match_type="continuous",
                )
                await repo.commit()
            resume.set()
            await asyncio.wait_for(task, timeout=10)

            assert results and results[0].ok, results
            snap = await _snapshot(account_id)
            # 成交扣款 1005.01 后 cash=98994.99；新单再冻结 1005.01
            assert snap["cash"] == Decimal("98994.99"), "成交扣款被下单的陈旧整行回写抹掉"
            assert snap["frozen_cash"] == FROZEN, "冻结被陈旧对象的整行回写覆盖"
            assert [(p.code, p.qty_total) for p in snap["positions"]] == [(CODE, 100)]
            assert len(snap["trades"]) == 1
        finally:
            resume.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------- P2 残留（评审强制探针）：身份映射读写

CLOSE_NOW = datetime(2026, 11, 19, 15, 30, tzinfo=CN_TZ)


async def _fill_order(order_id: int, account_id: UUID, *, qty: int) -> None:
    """独立事务按盘口成交 `qty` 股（调用方已先持有锁前 ORM 旧实例时用）。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        order = await repo.get_order(order_id)
        assert order is not None
        account = await repo.get_account(account_id, for_update=True)
        assert account is not None
        plan = plan_fills(
            side=Side.BUY,
            limit_price=Decimal("10.00"),
            remaining_qty=qty,
            book=_book(),
        )
        assert plan.fills
        await OrderMatcher.settle_fills(
            repo=repo,
            order=order,
            account=account,
            position=None,
            plan=plan,
            quote=_quote(),
            now=NOW,
            summary=MatchSummary(),
            protection_enabled=False,
            match_type="continuous",
        )
        await repo.commit()


async def test_cancel_rejects_filled_order_when_orm_instance_held() -> None:
    """强制持有锁前的 OmsOrder 实例：已全部成交的订单必须拒绝撤单。

    旧实现 `get_order_for_update` 命中身份映射返回持有实例（status=submitted、
    filled_qty=0），撤单会把已成交订单改写成 cancelled；`populate_existing` 后
    锁内一定读库值，返回 `order.state_changed`。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        order_id = placed.fact["id"]

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(OmsOrder, order_id)
            assert held is not None and held.filled_qty == 0
            await _fill_order(order_id, account_id, qty=100)
            assert held.filled_qty == 0 and held.status == "submitted", (
                "锁前对象仍是旧值（证明探针确实强制持有，不是靠弱引用回收）"
            )
            with pytest.raises(Conflict) as exc:
                await cancel_order(
                    repo, _settings(), order_id, principal_id=principal_id, now=NOW
                )
            assert exc.value.code == "order.state_changed"

        snap = await _snapshot(account_id)
        assert [o.status for o in snap["orders"]] == ["filled"]
        assert snap["frozen_cash"] == Decimal("0.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_partial_fill_unfreezes_only_remaining_when_orm_instance_held() -> None:
    """强制持有锁前实例：部分成交的订单撤单只能解冻剩余部分，不能蚕食其它委托的冻结。

    旧实现按持有实例的 `filled_qty=0` 解冻 1005.01（多放 502.50，把 B 单的冻结
    吃掉，最终 frozen=502.51）；修复后按库里的 `filled_qty=50` 解冻 502.51，
    B 单冻结完整（frozen=1005.01）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        first = await _place(principal_id)
        assert first.ok, first
        second = await _place(principal_id)
        assert second.ok, second
        order_a = first.fact["id"]
        assert (await _snapshot(account_id))["frozen_cash"] == FROZEN * 2

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(OmsOrder, order_a)
            assert held is not None and held.filled_qty == 0
            await _fill_order(order_a, account_id, qty=50)
            assert held.filled_qty == 0, "锁前对象仍是旧值"
            result = await cancel_order(
                repo, _settings(), order_a, principal_id=principal_id, now=NOW
            )
            assert result.ok, result

        snap = await _snapshot(account_id)
        assert snap["frozen_cash"] == FROZEN, "多解冻了其它委托的冻结"
        assert {o.id: o.status for o in snap["orders"]}[order_a] == "cancelled"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_expire_rereads_account_under_lock_when_orm_instance_held() -> None:
    """强制持有锁前账户 ORM 实例：日终废单不得用旧值整行回写抹掉并发入金。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            # 并发入金 +50000，独立会话提交
            async with session_scope() as s2:
                r2 = SqlTradingRepository(s2)
                await EnsureUserCapital(r2).execute(principal_id)
                await AllocateCapital(r2).execute(
                    principal_id=principal_id,
                    account_id=account_id,
                    amount=Decimal("50000.00"),
                )
            assert held.cash == Decimal("100000.00"), "锁前对象仍是旧值"
            result = await expire_open_orders(repo, _settings(), now=CLOSE_NOW)
            assert result.ok, result

        snap = await _snapshot(account_id)
        assert snap["cash"] == Decimal("150000.00"), "入金被日终废单的陈旧整行回写抹掉"
        # `save_account` 只更新与身份映射实例不同的列：cash 旧值恰好等于实例值时不写，
        # 但 `sync_withdrawable()` 按旧 cash/frozen 重算的 withdrawable 一定会写——
        # 旧实现下这里是 100000（而不是 150000），同样抹掉并发入金。
        assert snap["withdrawable_cash"] == Decimal("150000.00"), "可提现额被旧值覆盖"
        assert snap["frozen_cash"] == Decimal("0.00")
        assert [o.status for o in snap["orders"]] == ["expired"]
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _NoQuoteMarket:
    """清仓用例账户无持仓，`quotes` 不会被调用。"""

    async def quotes(self, codes):
        return {}


class _PauseAfterFirstCommitRepo(SqlTradingRepository):
    """第一次 commit 后执行并发动作（模拟废单扫描期间同票卖单成交）。"""

    def __init__(self, session, after_first_commit):
        super().__init__(session)
        self._after_first_commit = after_first_commit
        self._commits = 0

    async def commit(self) -> None:
        await super().commit()
        self._commits += 1
        if self._commits == 1:
            await self._after_first_commit()


async def _fill_sell_order(order_id: int, account_id: UUID, *, qty: int) -> None:
    """独立事务按 10.00 成交 `qty` 股卖单（模拟废单扫描期间的并发成交）。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        order = await repo.get_order(order_id)
        assert order is not None
        account = await repo.get_account_for_update(account_id)
        position = await repo.get_position_for_update(account_id, order.code)
        assert account is not None and position is not None
        amount = Decimal("10.00") * qty
        plan = MatchPlan(
            fills=(
                FillPlan(
                    price=Decimal("10.00"),
                    qty=qty,
                    amount=amount,
                    fee=Fee(
                        Decimal("0.00"),
                        Decimal("0.00"),
                        Decimal("0.00"),
                        Decimal("0.00"),
                    ),
                    level=0,
                ),
            ),
            benchmark=Decimal("10.00"),
            avg_price=Decimal("10.00"),
        )
        await OrderMatcher.settle_fills(
            repo=repo,
            order=order,
            account=account,
            position=position,
            plan=plan,
            quote=_quote(),
            now=NOW,
            summary=MatchSummary(),
            protection_enabled=False,
            match_type="continuous",
        )
        await repo.commit()


async def test_expire_second_sell_order_rereads_position_under_lock() -> None:
    """同票三张卖单：A 废单提交后 C 成交，B 废单不得按旧持仓对象回写。

    复现 roadmap #20②（PR #288 三轮补评审二轮 P3-2）：`expire_open_orders` 每单
    commit，同一会话跨事务复用仓储；`get_position(for_update=True)` 命中同会话
    强引用（路由预读/关系加载）的旧 `OmsPosition`，B 按旧 `frozen_qty=200` 解冻
    100 并整行回写，把 C 成交已解冻的 100 重新冻回去 → `frozen_qty` 泄漏 100。
    修复后卖单废单走 `get_position_for_update`（列读绕过身份映射）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    extra = await _seed_security(CODE2)
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=400)
    await _seed_position(account_id, code=CODE2, qty=100)
    try:
        sells = []
        for _ in range(3):
            placed = await _place(principal_id, side="sell", qty=100)
            assert placed.ok, placed
            sells.append(placed.fact["id"])
        order_a, order_b, order_c = sells
        snap = await _snapshot(account_id)
        assert {(p.code, p.qty_total, p.frozen_qty) for p in snap["positions"]} == {
            (CODE, 400, 300),
            (CODE2, 100, 0),
        }

        filled = asyncio.Event()

        async def _after_first_commit() -> None:
            await _fill_sell_order(order_c, account_id, qty=100)
            filled.set()

        async with session_scope() as session:
            repo = _PauseAfterFirstCommitRepo(session, _after_first_commit)
            # 强制持有锁前 OmsPosition（模拟路由预读）：旧实现下第二次
            # get_position 命中它；无强引用时只靠弱引用回收，探针会碰运气通过。
            held = (
                await session.execute(
                    select(OmsPosition).where(
                        OmsPosition.account_id == account_id,
                        OmsPosition.code == CODE,
                    )
                )
            ).scalar_one()
            assert held.frozen_qty == 300, "锁前对象仍是旧值（证明强引用生效）"
            result = await expire_open_orders(repo, _settings(), now=CLOSE_NOW)
            assert result.ok, result
            assert filled.is_set()

        snap = await _snapshot(account_id)
        positions = {p.code: p for p in snap["positions"]}
        # C 成交后 400-100=300；A/B 废单解冻后 frozen 应为 0
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (300, 300, 0), "卖单废单用陈旧持仓对象回写，覆盖了并发成交"
        assert (positions[CODE2].qty_total, positions[CODE2].frozen_qty) == (100, 0)
        status = {o.id: o.status for o in snap["orders"]}
        assert status == {order_a: "expired", order_b: "expired", order_c: "filled"}
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=security_inserted,
            extra_security_codes=(CODE2,) if extra else (),
        )


async def test_expire_multi_sell_orders_with_partial_fill_keeps_account_consistent() -> None:
    """两持仓两张卖单 + 其中一张部分成交：废单后 frozen_qty/cash/available 正确。

    两张卖单 100 股各一张；A 废单提交后 B 并发成交 50 股（部分成交），再废 B。
    B 只解冻剩余 50，已成交的 50 不再动；卖出回款与费用按 50 股入账。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    extra = await _seed_security(CODE2)
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=400)
    await _seed_position(account_id, code=CODE2, qty=100)
    try:
        placed = []
        for _ in range(2):
            result = await _place(principal_id, side="sell", qty=100)
            assert result.ok, result
            placed.append(result.fact["id"])
        order_a, order_b = placed

        filled = asyncio.Event()

        async def _after_first_commit() -> None:
            await _fill_sell_order(order_b, account_id, qty=50)
            filled.set()

        async with session_scope() as session:
            repo = _PauseAfterFirstCommitRepo(session, _after_first_commit)
            held = (
                await session.execute(
                    select(OmsPosition).where(
                        OmsPosition.account_id == account_id,
                        OmsPosition.code == CODE,
                    )
                )
            ).scalar_one()
            assert held.frozen_qty == 200, "锁前对象仍是旧值（证明强引用生效）"
            result = await expire_open_orders(repo, _settings(), now=CLOSE_NOW)
            assert result.ok, result
            assert filled.is_set()

        snap = await _snapshot(account_id)
        positions = {p.code: p for p in snap["positions"]}
        # CODE：400-50=350，A 剩余 100 + B 剩余 50 全部解冻 → frozen 0
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (350, 350, 0)
        assert (
            positions[CODE2].qty_total,
            positions[CODE2].qty_available,
            positions[CODE2].frozen_qty,
        ) == (100, 100, 0)
        # 卖出 50 股 @10 = 500；佣金 5 + 印花税 0.25 + 过户费 0.01 = 5.26
        assert snap["cash"] == Decimal("100494.74")
        assert snap["frozen_cash"] == Decimal("0.00")
        assert snap["withdrawable_cash"] == Decimal("100494.74")
        orders = {o.id: o for o in snap["orders"]}
        assert orders[order_a].status == "expired"
        assert orders[order_b].status == "expired"
        assert orders[order_b].filled_qty == 50
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=security_inserted,
            extra_security_codes=(CODE2,) if extra else (),
        )


async def test_liquidation_rereads_account_under_lock_when_orm_instance_held() -> None:
    """强制持有锁前账户 ORM 实例：清算不得用旧值整行回写抹掉并发入金。

    持仓折算会改 cash，旧 cash 与新 cash 不同 → `save_account` 一定会写 cash；
    旧实现按锁前 100000 折算并回写，抹掉并发入金 +50000。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(principal_id)
        assert placed.ok, placed
        await _seed_position(account_id)

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = await session.get(CapitalAccount, account_id)
            assert held is not None and held.cash == Decimal("100000.00")
            # 并发入金 +50000，独立会话提交（在行情获取前后的锁外窗口）
            async with session_scope() as s2:
                r2 = SqlTradingRepository(s2)
                await EnsureUserCapital(r2).execute(principal_id)
                await AllocateCapital(r2).execute(
                    principal_id=principal_id,
                    account_id=account_id,
                    amount=Decimal("50000.00"),
                )
            assert held.cash == Decimal("100000.00"), "锁前对象仍是旧值"
            outcome = await LiquidateAccountAtMarket(
                repo, _NoQuoteMarket(), note="测试收口", dedupe_prefix="test-liquidate"
            ).execute(account_id=account_id, now=NOW)
            assert outcome is not None

        snap = await _snapshot(account_id)
        # 入金 150000 + 持仓折算 100 股 × 10.00 = 151000
        assert snap["cash"] == Decimal("151000.00"), "入金被清算的陈旧整行回写抹掉"
        assert snap["withdrawable_cash"] == Decimal("151000.00")
        assert snap["frozen_cash"] == Decimal("0.00")
        assert [o.status for o in snap["orders"]] == ["cancelled"]
        assert [(p.code, p.qty_total) for p in snap["positions"]] == [(CODE, 0)]
        assert outcome.cash_after == Decimal("151000.00")
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------- 竞价结算（评审二轮）：同会话跨 per-order commit

CODE2 = "600001"
#: 与 `test_trading_auction_settlement_db.py` 同理：本用例要的是「没有
#: `auction_daily` 快照 → live quote 兜底」，必须避开真库采集窗口（2026-11-09 起）。
#: 用 2026-11-19 会按真库快照 10.72 结算，10.00 的买限价不成交，两只票只剩一只
#: 触发账户读，用例卡在 `reached.wait()` 超时假红。
AUCTION_DAY = date(2010, 11, 18)
AUCTION_PLACE_NOW = datetime(2010, 11, 18, 9, 16, 0, tzinfo=CN_TZ)
AUCTION_QUOTE_AS_OF = datetime(2010, 11, 18, 9, 24, 30, tzinfo=CN_TZ)
AUCTION_SETTLE_NOW = datetime(2010, 11, 18, 9, 25, 10, tzinfo=CN_TZ)


class _AuctionMarket(FakeMarket):
    async def auction_quote(self, code: str):
        return await self.quote(code)


class _PauseSecondAccountReadRepo(SqlTradingRepository):
    """第一次账户读时强引用 ORM 实例（模拟生产里的同会话强引用），第二次读前暂停。

    修复前 `_settle_order` 走 `get_account(for_update=True)`，修复后走
    `get_account_for_update`；两个方法都经过本钩子，红→绿对比发生在同一探针位置。
    """

    def __init__(self, session: AsyncSession, reached: asyncio.Event, resume: asyncio.Event):
        super().__init__(session)
        self._reached = reached
        self._resume = resume
        self.calls = 0
        self.held = None

    async def _before_account_read(self, account_id: UUID) -> None:
        self.calls += 1
        if self.calls == 1:
            # 强引用锁内读到的 ORM 实例，让它跨 per-order commit 存活（不被弱引用回收）
            self.held = await self.session.get(CapitalAccount, account_id)
        elif self.calls == 2:
            self._reached.set()
            await asyncio.wait_for(self._resume.wait(), timeout=10)

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        await self._before_account_read(account_id)
        return await super().get_account(account_id, for_update=for_update)

    async def get_account_for_update(self, account_id: UUID):
        await self._before_account_read(account_id)
        return await super().get_account_for_update(account_id)


async def test_auction_settle_second_order_rereads_account_under_lock() -> None:
    """同账户两只票的竞价单在同一结算会话里连续成交：第二票不得用旧账户对象回写。

    `SettleOpenAuction` 全程一个会话、每 code 一个事务（A1 评审 F1 后为「一 code
    一 commit、批内逐单 flush」；`expire_on_commit=False`）。
    旧实现第二票的 `get_account(for_update=True)` 命中第一票留下的旧
    `CapitalAccount`（cash=98994.99），把两次结算之间提交的 +50000 入金整行回写
    抹掉（97989.98）；修复后 `get_account_for_update` 锁内读列，入金保留
    （147989.98）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    code2_inserted = await _seed_security(CODE2)
    account_id = await _seed_account(principal_id)
    try:
        quote = replace(_quote(), as_of=AUCTION_QUOTE_AS_OF)
        market = _AuctionMarket(quote, _book())
        for code in (CODE, CODE2):
            async with session_scope() as session:
                result = await place_order(
                    SqlTradingRepository(session),
                    market,
                    _settings(),
                    PlaceOrderCommand(
                        code=code, side="buy", price=Decimal("10.00"), qty=100
                    ),
                    principal_id=principal_id,
                    now=AUCTION_PLACE_NOW,
                )
            assert result.ok, result
        assert (await _snapshot(account_id))["frozen_cash"] == FROZEN * 2

        reached, resume = asyncio.Event(), asyncio.Event()
        summary: list = []

        async def _settle() -> None:
            async with session_scope() as session:
                repo = _PauseSecondAccountReadRepo(session, reached, resume)
                summary.append(
                    await SettleOpenAuction(repo, market, _settings()).execute(
                        now=AUCTION_SETTLE_NOW
                    )
                )

        task = asyncio.create_task(_settle())
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            # 第一单已成交并提交；此时并发提交 +50000。用裸 SQL 模拟「不经过
            # 账户 advisory」的现金写入（AllocateCapital 现在与结算持同一把
            # advisory，会被串行化成 account.busy，不再能插进这个窗口）。
            async with session_scope() as s2:
                await s2.execute(
                    text(
                        "update capital_account set cash = cash + 50000"
                        " where id = :aid"
                    ),
                    {"aid": account_id},
                )
            resume.set()
            await asyncio.wait_for(task, timeout=10)
        finally:
            resume.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert summary and summary[0].filled_orders == 2, summary
        snap = await _snapshot(account_id)
        # 100000 + 50000 − 2 × 1005.01
        assert snap["cash"] == Decimal("147989.98"), "入金被竞价结算的陈旧整行回写抹掉"
        assert snap["withdrawable_cash"] == Decimal("147989.98")
        assert snap["frozen_cash"] == Decimal("0.00")
        assert {o.status for o in snap["orders"]} == {"filled"}
        assert len(snap["trades"]) == 2
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=security_inserted,
            extra_security_codes=(CODE2,) if code2_inserted else (),
        )
        await _cleanup_settlements((CODE, CODE2), trade_date=AUCTION_DAY)


# --------------------------------------- PR #322 评审修复轮（C1/C2）：同根因与锁竞态


class _HoldPositionRepo(SqlTradingRepository):
    """首次锁内读持仓前，先在会话里 strong-ref 一个 `OmsPosition`（模拟路由预读）。

    修复前 auction/收口走 `get_position(for_update=True)`，第二次读会命中它；
    修复后走 `get_position_for_update`（列读）。两个方法都经过本钩子，红→绿对比
    发生在同一探针位置。`after_first_commit` 模拟「跨事务边界并发提交的持仓
    变化」；`on_first_flush` 钉住 A1 评审 F1 后的新事务形态——同 code 两单合并
    为一个批次事务、单与单之间只 flush，回调落在「第一单已写入批次、尚未
    commit」的窗口里。
    """

    def __init__(
        self,
        session,
        *,
        account_id,
        code,
        after_first_commit=None,
        on_first_flush=None,
    ):
        super().__init__(session)
        self._account_id = account_id
        self._code = code
        self._after_first_commit = after_first_commit
        self._on_first_flush = on_first_flush
        self._commits = 0
        self._first_flush_done = False
        self.held = None

    async def _preload(self) -> None:
        if self.held is None:
            self.held = (
                await self.session.execute(
                    select(OmsPosition).where(
                        OmsPosition.account_id == self._account_id,
                        OmsPosition.code == self._code,
                    )
                )
            ).scalar_one_or_none()

    async def get_position(self, account_id, code, *, for_update: bool = False):
        if for_update:
            await self._preload()
        return await super().get_position(account_id, code, for_update=for_update)

    async def get_position_for_update(self, account_id, code):
        await self._preload()
        return await super().get_position_for_update(account_id, code)

    async def flush(self) -> None:
        await super().flush()
        if self._on_first_flush is not None and not self._first_flush_done:
            self._first_flush_done = True
            await self._on_first_flush()

    async def commit(self) -> None:
        await super().commit()
        self._commits += 1
        if self._commits == 1 and self._after_first_commit is not None:
            await self._after_first_commit()


async def _bump_frozen_qty(account_id: UUID, code: str, delta: int) -> None:
    """独立事务提交一笔持仓冻结变化（模拟两单之间另一张卖单冻结/成交）。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "update oms_position set frozen_qty = frozen_qty + :delta"
                " where account_id = :aid and code = :code"
            ),
            {"delta": delta, "aid": account_id, "code": code},
        )


async def test_auction_settle_second_sell_order_rereads_position_under_lock() -> None:
    """同票两张竞价卖单共用一个批次事务：批内列读累计、并发持仓写被行锁挡住。

    A1 评审 F1 把结算改成「一 code 一事务、单与单之间只 flush」，旧的「两单
    之间并发提交」窗口由批次事务本身关闭。本用例钉住新契约：
    ① 第二单列读看到第一单的解冻（预加载的旧 `OmsPosition` 强引用仍在，若
      第二单回退到 `get_position(for_update=True)` 命中身份映射旧值即红）；
    ② 第一单 flush 之后、批次 commit 之前，外部事务更新持仓必须被行锁挡住
      （`55P03`），不会再出现「解冻被冲掉」。
    基线红：旧实现逐单 commit、批次内不 flush——探针钩子（首次 flush）根本
    不会被触发，`probe == []`；新实现探针命中 `blocked` 且最终 frozen=0。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    extra = await _seed_security(CODE2)
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=300)
    await _seed_position(account_id, code=CODE2, qty=100)
    try:
        quote = replace(_quote(), as_of=AUCTION_QUOTE_AS_OF)
        market = _AuctionMarket(quote, _book())
        placed = []
        for _ in range(2):
            async with session_scope() as session:
                result = await place_order(
                    SqlTradingRepository(session),
                    market,
                    _settings(),
                    PlaceOrderCommand(
                        code=CODE, side="sell", price=Decimal("10.00"), qty=100
                    ),
                    principal_id=principal_id,
                    now=AUCTION_PLACE_NOW,
                )
            assert result.ok, result
            placed.append(result.fact["id"])
        snap = await _snapshot(account_id)
        assert {p.code: (p.qty_total, p.frozen_qty) for p in snap["positions"]} == {
            CODE: (300, 200),
            CODE2: (100, 0),
        }

        probe: list[str] = []

        async def _probe_concurrent_bump() -> None:
            """批内（第一单已写、未 commit）尝试外部更新持仓：有行锁必被挡。"""
            async with session_scope() as other:
                try:
                    await other.execute(text("set local lock_timeout = '200ms'"))
                    await other.execute(
                        text(
                            "update oms_position set frozen_qty = frozen_qty + 50"
                            " where account_id = :aid and code = :code"
                        ),
                        {"aid": account_id, "code": CODE},
                    )
                    probe.append("applied")
                except DBAPIError as exc:
                    assert getattr(exc.orig, "sqlstate", None) == "55P03", exc
                    await other.rollback()
                    probe.append("blocked")

        async with session_scope() as session:
            repo = _HoldPositionRepo(
                session,
                account_id=account_id,
                code=CODE,
                on_first_flush=_probe_concurrent_bump,
            )
            summary = await SettleOpenAuction(repo, market, _settings()).execute(
                now=AUCTION_SETTLE_NOW
            )

        assert probe == ["blocked"], (
            "批次事务未在第一单 flush 后、commit 前持有持仓行锁："
            f"外部更新结果 {probe}（旧逐单 commit 形态下探针不会触发）"
        )
        assert summary.filled_orders == 2, summary
        snap = await _snapshot(account_id)
        positions = {p.code: p for p in snap["positions"]}
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (100, 100, 0), "第二张竞价卖单的持仓读未按批次内累计（解冻丢失/被冲掉）"
        assert {o.status for o in snap["orders"]} == {"filled"}
        async with session_scope() as session:
            settlement_status = (
                await session.execute(
                    text(
                        "select status from oms_auction_settlement"
                        " where trade_date = :d and code = :c"
                    ),
                    {"d": AUCTION_DAY, "c": CODE},
                )
            ).scalar_one()
        assert settlement_status == "settled"
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=security_inserted,
            extra_security_codes=(CODE2,) if extra else (),
        )
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)


async def test_terminate_archived_order_rereads_position_under_lock() -> None:
    """归档账户卖单作废：不得用旧持仓对象冲掉并发提交的 +50 冻结（评审 C1）。

    `terminate_archived_order` 与竞价结算同为「卖单解冻 + 整行 save_position」。
    会话里先持有锁前 `OmsPosition`（模拟路由预读），另一事务提交 frozen +50，
    再执行归档作废：旧实现按旧 frozen=100 解冻到 0，冲掉 +50；修复后列读
    frozen=150，解冻本单剩余 100 得 50。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=300)
    try:
        placed = await _place(principal_id, side="sell", qty=100)
        assert placed.ok, placed

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            held = (
                await session.execute(
                    select(OmsPosition).where(
                        OmsPosition.account_id == account_id,
                        OmsPosition.code == CODE,
                    )
                )
            ).scalar_one()
            assert held.frozen_qty == 100, "锁前对象仍是旧值（证明强引用生效）"
            await _bump_frozen_qty(account_id, CODE, 50)

            order = await repo.get_order_for_update(placed.fact["id"])
            account = await repo.get_account_for_update(account_id)
            assert order is not None and account is not None
            await terminate_archived_order(
                repo, order, account, now=NOW, summary=MatchSummary()
            )
            await repo.commit()

        snap = await _snapshot(account_id)
        positions = {p.code: p for p in snap["positions"]}
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (300, 300, 50), "归档作废用陈旧持仓回写，冲掉并发提交的 50 股冻结"
        assert [o.status for o in snap["orders"]] == ["cancelled"]
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_expire_position_read_holds_row_lock_against_concurrent_update() -> None:
    """废单锁内读持仓必须持行锁：并发更新在锁期间被阻塞，不能被陈旧整行回写覆盖。

    `get_position_for_update` 去掉 `.with_for_update()` 时本用例必红：并发事务在
    「读持仓 → save_position」窗口内提交 `qty-100`，随后陈旧整行回写把总量写回
    300（幻影 100 股）；有行锁时并发更新被阻塞到本单 commit，最终 200/200/0
    （PR #322 评审 C2）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=300)
    try:
        placed = await _place(principal_id, side="sell", qty=100)
        assert placed.ok, placed

        attempts: list[str] = []
        update_sql = (
            "update oms_position set qty_total = qty_total - 100,"
            " qty_available = qty_available - 100"
            " where account_id = :aid and code = :code"
        )
        params = {"aid": account_id, "code": CODE}

        async def _try_in_window() -> str:
            """在废单持锁窗口内尝试更新：有行锁会等到 lock_timeout，无锁则立即提交。"""
            async with session_scope() as other:
                try:
                    await other.execute(text("set local lock_timeout = '200ms'"))
                    await other.execute(text(update_sql), params)
                    return "applied"
                except DBAPIError as exc:
                    assert getattr(exc.orig, "sqlstate", None) == "55P03", exc
                    await other.rollback()
                    return "blocked"

        async def _apply_concurrent_update() -> None:
            async with session_scope() as other:
                await other.execute(text(update_sql), params)

        class _ProbeRepo(SqlTradingRepository):
            def __init__(self, session: AsyncSession):
                super().__init__(session)
                self._fired = False

            async def get_position_for_update(self, account_id, code):
                position = await super().get_position_for_update(account_id, code)
                if not self._fired:
                    self._fired = True
                    attempts.append(await _try_in_window())
                return position

        async with session_scope() as session:
            result = await expire_open_orders(
                _ProbeRepo(session), _settings(), now=CLOSE_NOW
            )
            assert result.ok, result

        assert attempts == ["blocked"], (
            "并发更新未被 get_position_for_update 的行锁阻塞"
        )
        # 锁释放后并发更新才写入（模拟晚到的成交/冻结）
        if attempts == ["blocked"]:
            await _apply_concurrent_update()

        snap = await _snapshot(account_id)
        positions = {p.code: p for p in snap["positions"]}
        assert (
            positions[CODE].qty_total,
            positions[CODE].qty_available,
            positions[CODE].frozen_qty,
        ) == (200, 200, 0), "无行锁时陈旧整行回写会造出幻影持仓"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
