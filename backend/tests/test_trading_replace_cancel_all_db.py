"""真库回归（执行链 S3）：改单 replace + 批量撤 cancel_all。

覆盖 design §7.6 验收：买单差额冻结、部分成交继承、低于已成交/终态/触发子单拒单、
行情过期与价格越界原子性、资金不足、卖单差额与超卖、保护腿 re-parent/缩减、
批量撤的过滤/OCO/200 分页/归属/空账户、与撮合并发不死锁不双解冻、故障注入回滚。

必须真库：事务边界、advisory/行锁、身份映射与部分索引只有真 Postgres 能复现；
行情用假桩（价格/时间完全可控），仓储与事务用真实 `SqlTradingRepository` +
`session_scope`。本地用 `ARENA_TEST_DATABASE_URL` 指向临时库（`alembic upgrade head` 后跑）。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select, text

from app.core.config import Settings
from app.marketdata.infrastructure.models import Security as SecurityRow
from app.shared.events.infrastructure.models import Event
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.application.orders import (
    PlaceOrderCommand,
    ReplaceOrderCommand,
    cancel_orders,
    place_order,
    replace_order,
)
from app.trading.domain.account_rules import AccountRules
from app.trading.domain.breaker import BreakerKind
from app.trading.domain.mandate import MandateLimits
from app.trading.domain.models import (
    ZERO,
    Account,
    Order,
    OrderStatus,
    Position,
    buy_frozen_remaining,
    money,
)
from app.trading.domain.trigger import TriggerStatus
from app.trading.infrastructure.models import (
    CapitalAccount,
    OmsOrder,
    OmsOrderTrigger,
    OmsPosition,
    OmsTrade,
    RiskBreaker,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_flow import FakeMarket, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600000"
CODE2 = "600001"
CODE_GEM = "300001"
NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)


# ------------------------------------------------------------------ 夹具与快照


async def _seed_security(code: str = CODE, *, board: str = "main") -> bool:
    async with session_scope() as session:
        exists = (
            await session.execute(
                text("select 1 from securities where code = :code"), {"code": code}
            )
        ).scalar_one_or_none()
        if exists:
            return False
        session.add(
            SecurityRow(code=code, name="测试证券", market="SH", board=board)
        )
    return True


async def _seed_account(
    principal_id: UUID, *, cash: str = "100000.00", rules: AccountRules | None = None
) -> UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal(cash),
                cash=Decimal(cash),
                withdrawable_cash=Decimal(cash),
                rules=rules or AccountRules.default(),
            )
        )
        assert account.id is not None
        return account.id


async def _seed_position(
    account_id: UUID, *, code: str = CODE, qty: int = 1000, last_price: str = "10.00"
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


async def _snapshot(account_id: UUID, *, principal_id: UUID | None = None) -> dict:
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
                    select(OmsOrderTrigger)
                    .where(OmsOrderTrigger.account_id == account_id)
                    .order_by(OmsOrderTrigger.id)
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
        events = (
            (
                await session.execute(
                    select(Event)
                    .where(
                        Event.type.in_(
                            [
                                "trading.order_cancelled",
                                "trading.order_filled",
                                "trading.order_partial",
                                "trading.order_rejected",
                            ]
                        ),
                        Event.payload["account_id"].astext == str(account_id),
                    )
                    .order_by(Event.id)
                )
            )
            .scalars()
            .all()
        )
        audits = (
            (
                await session.execute(
                    select(AuditLog)
                    .where(
                        AuditLog.action.in_(["place_order", "replace_order", "cancel_all"]),
                        AuditLog.actor_id == str(principal_id or account.principal_id),
                    )
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )
        return {
            "cash": account.cash,
            "frozen_cash": account.frozen_cash,
            "orders": orders,
            "triggers": triggers,
            "trades": trades,
            "positions": positions,
            "events": events,
            "audits": audits,
        }


async def _assert_invariants(account_id: UUID) -> None:
    """`frozen_cash == Σ 在途买单 frozen_remaining`；`position.frozen_qty == Σ 在途卖单剩余`。"""
    async with session_scope() as session:
        account = await session.get(CapitalAccount, account_id)
        assert account is not None
        open_orders = (
            (
                await session.execute(
                    select(OmsOrder).where(
                        OmsOrder.account_id == account_id,
                        OmsOrder.status.in_(["submitted", "partial"]),
                    )
                )
            )
            .scalars()
            .all()
        )
        expected_cash = ZERO
        expected_qty: dict[str, int] = {}
        for order in open_orders:
            if order.side == str(Side.BUY):
                expected_cash += buy_frozen_remaining(
                    price=order.price,
                    qty=order.qty,
                    est_fee=order.est_fee,
                    filled_qty=order.filled_qty,
                )
            else:
                expected_qty[order.code] = expected_qty.get(order.code, 0) + (
                    order.qty - order.filled_qty
                )
        assert account.frozen_cash == money(expected_cash)
        positions = (
            (
                await session.execute(
                    select(OmsPosition).where(OmsPosition.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
        for position in positions:
            assert position.frozen_qty == expected_qty.get(position.code, 0)


async def _sync_frozen(account_id: UUID) -> None:
    """直接改过订单行后，把账户冻结对齐到望远镜口径（测试里模拟成交的辅助）。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.get_account(account_id)
        assert account is not None
        rows = await repo.list_orders(
            account_id, statuses=[OrderStatus.SUBMITTED, OrderStatus.PARTIAL], limit=1000
        )
        account.frozen_cash = money(
            sum(
                (
                    buy_frozen_remaining(
                        price=o.price, qty=o.qty, est_fee=o.est_fee, filled_qty=o.filled_qty
                    )
                    for o in rows
                    if o.side is Side.BUY
                ),
                ZERO,
            )
        )
        account.sync_withdrawable()
        await repo.save_account(account)


async def _update_rules(account_id: UUID, rules: AccountRules) -> None:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.get_account(account_id)
        assert account is not None
        account.rules = rules
        await repo.save_account(account)


async def _archive_account(account_id: UUID) -> None:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        await repo.update_account_archived_at(account_id, NOW)


async def _set_day_start_equity(account_id: UUID, value: str) -> None:
    async with session_scope() as session:
        row = await session.get(CapitalAccount, account_id)
        assert row is not None
        row.day_start_equity = Decimal(value)
        row.day_start_date = TODAY


async def _insert_breaker(
    account_id: UUID, principal_id: UUID, kind: BreakerKind
) -> None:
    async with session_scope() as session:
        session.add(
            RiskBreaker(
                kind=str(kind),
                account_id=account_id,
                principal_id=principal_id,
                day=TODAY,
                loss_pct=Decimal("0.05"),
                limit_pct=Decimal("0.03"),
                equity=Decimal("190000.00"),
                day_start_equity=Decimal("200000.00"),
                triggered_at=NOW,
                note="测试熔断",
            )
        )


async def _has_breaker(account_id: UUID, kind: BreakerKind) -> bool:
    async with session_scope() as session:
        row = (
            await session.execute(
                select(RiskBreaker).where(
                    RiskBreaker.account_id == account_id,
                    RiskBreaker.kind == str(kind),
                    RiskBreaker.day == TODAY,
                    RiskBreaker.status == "active",
                )
            )
        ).scalar_one_or_none()
        return row is not None


async def _mark_partial(order_id: int, *, filled_qty: int, filled_amount: str) -> None:
    async with session_scope() as session:
        row = await session.get(OmsOrder, order_id)
        assert row is not None
        row.filled_qty = filled_qty
        row.filled_amount = Decimal(filled_amount)
        row.status = "partial"


async def _mark_filled(order_id: int) -> None:
    async with session_scope() as session:
        row = await session.get(OmsOrder, order_id)
        assert row is not None
        row.filled_qty = row.qty
        row.filled_amount = row.price * row.qty
        row.status = "filled"
        row.filled_at = NOW


def _market(
    *,
    price: str = "10.00",
    prev_close: str = "10.00",
    limit_up: str = "11.00",
    limit_down: str = "9.00",
    as_of: datetime = NOW,
    code: str = CODE,
    book: bool = True,
):
    from app.trading.domain.models import BookLevel, BookView, QuoteView

    quote = QuoteView(
        code=code,
        name="浦发银行",
        price=Decimal(price),
        prev_close=Decimal(prev_close),
        limit_up=Decimal(limit_up),
        limit_down=Decimal(limit_down),
        as_of=as_of,
        ingested_at=as_of,
        trade_date=as_of.date(),
    )
    if not book:
        return FakeMarket(quote, None)
    book_view = BookView(
        code=code,
        bids=(BookLevel(Decimal(price) - Decimal("0.01"), 500),),
        asks=(BookLevel(Decimal(price), 1000),),
        ts=as_of,
        ingested_at=as_of,
        trade_date=as_of.date(),
        source="test",
    )
    return FakeMarket(quote, book_view)


async def _place(
    principal_id: UUID,
    *,
    side: str = "buy",
    price: str = "10.00",
    qty: int = 100,
    code: str = CODE,
    protect: dict | None = None,
    market=None,
    idempotency_key: str | None = None,
    now: datetime = NOW,
):
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        return await place_order(
            repo,
            market or _market(code=code),
            _settings(),
            PlaceOrderCommand(
                code=code,
                side=side,
                price=Decimal(price),
                qty=qty,
                reason="测试下单",
                protect=protect,
                idempotency_key=idempotency_key,
            ),
            principal_id=principal_id,
            now=now,
        )


async def _replace(
    principal_id: UUID,
    order_id: int,
    *,
    price: str = "10.20",
    qty: int | None = None,
    market=None,
    now: datetime = NOW,
    account_id: UUID | None = None,
    settings: Settings | None = None,
):
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        return await replace_order(
            repo,
            market or _market(),
            settings or _settings(),
            ReplaceOrderCommand(
                order_id=order_id,
                price=Decimal(price),
                qty=qty if qty is not None else 100,
                reason="改单测试",
                account_id=account_id,
            ),
            principal_id=principal_id,
            now=now,
        )


async def _cancel_all(
    principal_id: UUID,
    *,
    account_id: UUID | None = None,
    code: str | None = None,
    side: str | None = None,
    include_triggers: bool = False,
    cursor: str | None = None,
    now: datetime = NOW,
):
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        return await cancel_orders(
            repo,
            _settings(),
            principal_id=principal_id,
            account_id=account_id,
            code=code,
            side=side,
            include_triggers=include_triggers,
            cursor=cursor,
            now=now,
        )


# ------------------------------------------------------------------ 1 买单差额


async def test_replace_buy_up_and_down_delta_events_and_queue_reset() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        old_frozen = snap["frozen_cash"]
        assert old_frozen == Decimal("10005.10")
        await _assert_invariants(account_id)

        # 加价减量：解冻差额
        result = await _replace(principal_id, old.id, price="10.20", qty=800)
        new_id = result.fact["new_order_id"]
        assert result.fact["old_order_id"] == old.id
        assert result.fact["frozen_delta"] == Decimal("-1840.02")
        assert result.fact["cancelled_reason"] == "replace"

        snap = await _snapshot(account_id, principal_id=principal_id)
        old_row = next(o for o in snap["orders"] if o.id == old.id)
        new_row = next(o for o in snap["orders"] if o.id == new_id)
        assert old_row.status == "cancelled"
        assert old_row.reason == "replace"
        assert old_row.replaced_by_order_id == new_id
        assert old_row.cancelled_at == NOW
        assert new_row.status == "submitted"
        assert new_row.origin == "replace"
        assert new_row.replaces_order_id == old.id
        assert new_row.price == Decimal("10.20")
        assert new_row.qty == 800
        assert new_row.filled_qty == 0
        assert new_row.est_fee == Decimal("5.08")
        assert new_row.submitted_at == NOW
        assert new_row.queue_ahead is None and new_row.queued_at is None
        assert new_row.queue_ref_volume is None and new_row.queue_ref_seal is None
        assert snap["frozen_cash"] == Decimal("8165.08")
        await _assert_invariants(account_id)

        cancelled_events = [
            e for e in snap["events"] if e.type == "trading.order_cancelled"
        ]
        assert len(cancelled_events) == 1
        event = cancelled_events[0]
        assert event.payload["order_id"] == old.id
        assert event.payload["replaced_by_order_id"] == new_id
        assert event.payload["reason"] == "replace"
        # 新单不发 submitted 事件；更没有任何事件指向新单
        assert [e for e in snap["events"] if e.subject_id == str(new_id)] == []

        audit = snap["audits"][-1]
        assert audit.action == "replace_order"
        assert audit.subject_id == str(new_id)
        assert audit.detail["old_order_id"] == old.id
        assert audit.detail["new_order_id"] == new_id
        assert audit.detail["frozen_delta"] == "-1840.02"

        # 加量加价：补冻结
        result2 = await _replace(principal_id, new_id, price="10.40", qty=1200)
        new2_id = result2.fact["new_order_id"]
        assert result2.fact["frozen_delta"] > 0
        snap = await _snapshot(account_id, principal_id=principal_id)
        assert snap["frozen_cash"] == Decimal("12485.12")
        await _assert_invariants(account_id)
        assert next(o for o in snap["orders"] if o.id == new2_id).status == "submitted"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 2 部分成交继承


async def test_replace_partial_fill_inherits_cumulative_and_trades_stay_on_old_id() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        async with session_scope() as session:
            session.add(
                OmsTrade(
                    order_id=old.id,
                    account_id=account_id,
                    code=CODE,
                    side="buy",
                    qty=400,
                    price=Decimal("10.00"),
                    amount=Decimal("4000.00"),
                    fee=Decimal("5.00"),
                    commission=Decimal("5.00"),
                    stamp_tax=Decimal("0.00"),
                    transfer_fee=Decimal("0.00"),
                    traded_at=NOW,
                )
            )
        await _sync_frozen(account_id)
        await _assert_invariants(account_id)

        result = await _replace(principal_id, old.id, price="10.20", qty=800)
        new_id = result.fact["new_order_id"]
        assert result.fact["filled_qty"] == 400
        assert result.fact["remaining_qty"] == 400
        assert result.fact["status"] == "partial"
        assert result.fact["est_fee"] == Decimal("5.08")

        snap = await _snapshot(account_id, principal_id=principal_id)
        new_row = next(o for o in snap["orders"] if o.id == new_id)
        assert new_row.filled_qty == 400
        assert new_row.filled_amount == Decimal("4000.00")
        assert new_row.replaces_order_id == old.id
        assert new_row.status == "partial"
        cancelled = next(e for e in snap["events"] if e.type == "trading.order_cancelled")
        assert cancelled.payload["filled_qty"] == 400
        # 成交明细仍挂旧单，新单只承载累计值
        trade = snap["trades"][0]
        assert trade.order_id == old.id
        assert result.fact["frozen_delta"] == Decimal("-1920.52")
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 3/4 状态拒单


async def test_replace_below_filled_is_rejected_and_old_untouched() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        await _sync_frozen(account_id)
        before = await _snapshot(account_id, principal_id=principal_id)

        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, old.id, price="10.20", qty=300)
        assert exc.value.code == "order.qty_below_filled"
        assert exc.value.detail == {
            "order_id": old.id,
            "qty": 300,
            "filled_qty": 400,
            "min_qty": 400,
        }
        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        assert len(after["events"]) == len(before["events"])
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_cancelled_and_filled_orders_are_rejected() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=100)
        await _place(principal_id, price="10.00", qty=100)
        snap = await _snapshot(account_id)
        first, second = snap["orders"]
        await _cancel_all(principal_id, code=CODE)
        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, first.id, qty=100)
        assert exc.value.code == "order.state_changed"

        await _mark_filled(second.id)
        await _sync_frozen(account_id)
        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, second.id, qty=100)
        assert exc.value.code == "order.already_filled"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_trigger_child_is_rejected() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(
            principal_id,
            qty=1000,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        snap = await _snapshot(account_id)
        trigger = snap["triggers"][0]
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            child = await repo.add_order(
                Order(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    price=Decimal("9.50"),
                    qty=1000,
                    reason="保护子单",
                    submitted_at=NOW,
                    origin="risk_trigger",
                    parent_trigger_id=trigger.id,
                )
            )
        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, child.id, price="9.60", qty=1000)
        assert exc.value.code == "order.trigger_child_immutable"
        assert exc.value.detail["parent_trigger_id"] == trigger.id
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 5/6/7 原子性


async def test_replace_stale_quote_is_atomic() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        before = await _snapshot(account_id, principal_id=principal_id)
        stale_market = _market(as_of=NOW - timedelta(seconds=120))
        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, before["orders"][0].id, market=stale_market)
        assert exc.value.code == "quote.stale"
        after = await _snapshot(account_id, principal_id=principal_id)
        assert after["frozen_cash"] == before["frozen_cash"]
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert len(after["events"]) == len(before["events"])
        assert len(after["audits"]) == len(before["audits"])
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_price_out_of_cage_is_atomic() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        before = await _snapshot(account_id, principal_id=principal_id)
        with pytest.raises(InvalidArgument) as exc:
            await _replace(principal_id, before["orders"][0].id, price="12.00")
        assert exc.value.code == "risk.price_out_of_cage"
        assert exc.value.detail["limit_up"] == "11.00"
        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_insufficient_cash_is_atomic() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(
        principal_id,
        cash="11000.00",
        rules=AccountRules(
            mandate=MandateLimits(
                max_position_pct=Decimal("1.0"),
                max_gross_pct=Decimal("1.0"),
                max_daily_loss_pct=Decimal("1.0"),
                max_trades_per_day=100,
            )
        ),
    )
    try:
        await _place(principal_id, price="10.00", qty=1000)
        before = await _snapshot(account_id, principal_id=principal_id)
        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, before["orders"][0].id, price="11.00", qty=1000)
        assert exc.value.code == "risk.insufficient_cash"
        assert exc.value.detail["available"] == str(
            Decimal("11000.00") - before["frozen_cash"]
        )
        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------ 7b 改单复用平台/风控闸门


async def test_replace_reruns_mandate_position_limit() -> None:
    """100 股改到 9900 股：单票仓位从 0.5% 抬到 49.5%，mandate 上限 10% 必须拒。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(
        principal_id,
        cash="200000.00",
        rules=AccountRules(
            mandate=MandateLimits(
                max_position_pct=Decimal("0.10"),
                max_gross_pct=Decimal("1.00"),
                max_daily_loss_pct=Decimal("1.00"),
                max_trades_per_day=100,
            )
        ),
    )
    try:
        await _place(principal_id, price="10.00", qty=100)
        before = await _snapshot(account_id, principal_id=principal_id)

        with pytest.raises(Forbidden) as exc:
            await _replace(principal_id, before["orders"][0].id, price="10.00", qty=9900)
        assert exc.value.code == "risk.mandate.position"
        assert Decimal(exc.value.detail["mandate_value"]) == Decimal("0.10")

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        audit = after["audits"][-1]
        assert audit.action == "replace_order"
        assert audit.result == "rejected"
        assert audit.detail["error"] == "risk.mandate.position"
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_blocked_by_active_anomaly_pause() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=100)
        await _insert_breaker(account_id, principal_id, BreakerKind.ANOMALY_PAUSE)
        before = await _snapshot(account_id, principal_id=principal_id)

        with pytest.raises(Forbidden) as exc:
            await _replace(principal_id, before["orders"][0].id, price="10.00", qty=9000)
        assert exc.value.code == "risk.breaker.anomaly_pause"

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_blocked_by_active_daily_loss_breaker() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=100)
        await _insert_breaker(account_id, principal_id, BreakerKind.DAILY_LOSS)
        before = await _snapshot(account_id, principal_id=principal_id)

        with pytest.raises(Forbidden) as exc:
            await _replace(principal_id, before["orders"][0].id, price="10.00", qty=9000)
        assert exc.value.code == "risk.breaker.daily_loss"
        after = await _snapshot(account_id, principal_id=principal_id)
        assert after["frozen_cash"] == before["frozen_cash"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_trips_daily_loss_when_equity_drops() -> None:
    """改单按新单金额重算日亏损：跌破上限要置位熔断，且拒单审计与熔断同事务提交。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(
        principal_id,
        cash="200000.00",
        rules=AccountRules(
            mandate=MandateLimits(
                max_position_pct=Decimal("1.00"),
                max_gross_pct=Decimal("1.00"),
                max_daily_loss_pct=Decimal("0.03"),
                max_trades_per_day=100,
            )
        ),
    )
    try:
        await _place(principal_id, price="10.00", qty=100)
        before = await _snapshot(account_id, principal_id=principal_id)
        # 盘中止损后权益掉到 200000，而当日基准仍是 300000：亏 33% > 3%
        await _set_day_start_equity(account_id, "300000.00")

        with pytest.raises(Forbidden) as exc:
            await _replace(principal_id, before["orders"][0].id, price="10.00", qty=200)
        assert exc.value.code == "risk.mandate.daily_loss"
        assert await _has_breaker(account_id, BreakerKind.DAILY_LOSS)

        after = await _snapshot(account_id, principal_id=principal_id)
        assert after["orders"][0].status == "submitted"
        assert after["frozen_cash"] == before["frozen_cash"]
        assert after["audits"][-1].result == "rejected"
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_reruns_allowed_boards() -> None:
    """下单后账户板块权限收窄：改单不能继续买入被禁板块。"""
    principal_id = uuid.uuid4()
    sec = await _seed_security(CODE_GEM, board="gem")
    account_id = await _seed_account(
        principal_id,
        rules=AccountRules(
            mandate=MandateLimits(
                max_position_pct=Decimal("1.00"),
                max_gross_pct=Decimal("1.00"),
                max_daily_loss_pct=Decimal("1.00"),
                max_trades_per_day=100,
            ),
            allowed_boards="all",
        ),
    )
    try:
        await _place(
            principal_id,
            code=CODE_GEM,
            price="10.00",
            qty=100,
            market=_market(code=CODE_GEM),
        )
        await _update_rules(
            account_id,
            AccountRules(
                mandate=MandateLimits(
                    max_position_pct=Decimal("1.00"),
                    max_gross_pct=Decimal("1.00"),
                    max_daily_loss_pct=Decimal("1.00"),
                    max_trades_per_day=100,
                ),
                allowed_boards=["main"],
            ),
        )
        before = await _snapshot(account_id, principal_id=principal_id)

        with pytest.raises(Forbidden) as exc:
            await _replace(
                principal_id,
                before["orders"][0].id,
                price="10.00",
                qty=200,
                market=_market(code=CODE_GEM),
            )
        assert exc.value.code == "risk.mandate.board"

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=False,
            extra_security_codes=(CODE_GEM,) if sec else (),
        )


async def test_replace_counts_as_new_order_for_daily_trade_limit() -> None:
    """max_trades_per_day=1：第一笔下单占满额度，改单等同新下一笔，必须拒。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(
        principal_id,
        rules=AccountRules(
            mandate=MandateLimits(
                max_position_pct=Decimal("1.00"),
                max_gross_pct=Decimal("1.00"),
                max_daily_loss_pct=Decimal("1.00"),
                max_trades_per_day=1,
            )
        ),
    )
    try:
        await _place(principal_id, price="10.00", qty=100)
        before = await _snapshot(account_id, principal_id=principal_id)

        with pytest.raises(Forbidden) as exc:
            await _replace(principal_id, before["orders"][0].id, price="10.00", qty=200)
        assert exc.value.code == "risk.mandate.trades"
        assert exc.value.detail["next_count"] == "2"

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_gate_uses_remaining_exposure_not_full_qty() -> None:
    """M2：filled_qty>0 时，风控敞口必须按 new_qty−filled_qty 计。

    改到 800 股但已成交 400 股，新单只新增 400 股敞口（4%），应放行；
    若把闸门误改回全量 800 股（8%），会在 max_position_pct=5% 下被拒。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        await _sync_frozen(account_id)
        await _update_rules(
            account_id,
            AccountRules(
                mandate=MandateLimits(
                    max_position_pct=Decimal("0.05"),
                    max_gross_pct=Decimal("1.00"),
                    max_daily_loss_pct=Decimal("1.00"),
                    max_trades_per_day=100,
                )
            ),
        )

        result = await _replace(principal_id, old.id, price="10.00", qty=800)
        assert result.fact["filled_qty"] == 400
        assert result.fact["remaining_qty"] == 400
        assert result.fact["status"] == "partial"
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_archived_after_precheck_is_rejected_under_lock() -> None:
    """M3：预检后、取锁前账户被归档，锁内重读必须拒 404，旧单零副作用。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=100)
        before = await _snapshot(account_id, principal_id=principal_id)
        old_id = before["orders"][0].id

        class _ArchiveBeforeLockRepo(SqlTradingRepository):
            def __init__(self, session, *, account_id: UUID, now: datetime):
                super().__init__(session)
                self._archive_account_id = account_id
                self._archive_now = now
                self._archived = False

            async def try_lock_account(self, account_id: UUID) -> bool:
                if not self._archived:
                    self._archived = True
                    async with session_scope() as other:
                        await SqlTradingRepository(other).update_account_archived_at(
                            self._archive_account_id, self._archive_now
                        )
                return await super().try_lock_account(account_id)

        async with session_scope() as session:
            repo = _ArchiveBeforeLockRepo(session, account_id=account_id, now=NOW)
            with pytest.raises(NotFound) as exc:
                await replace_order(
                    repo,
                    _market(),
                    _settings(),
                    ReplaceOrderCommand(
                        order_id=old_id, price=Decimal("10.10"), qty=200
                    ),
                    principal_id=principal_id,
                    now=NOW,
                )
        assert exc.value.code == "account.not_found"

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["orders"][0].replaced_by_order_id is None
        assert after["frozen_cash"] == before["frozen_cash"]
        # 锁内拒单会补 rejected 审计；订单/冻结/成交不变
        assert after["audits"][-1].action == "replace_order"
        assert after["audits"][-1].result == "rejected"
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 8 卖单


async def test_replace_sell_delta_and_oversell_bound() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=1000)
    try:
        await _place(principal_id, side="sell", price="10.00", qty=600)
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        position = snap["positions"][0]
        assert position.frozen_qty == 600
        assert position.qty_available - position.frozen_qty == 400

        # 600 → 800：剩余冻结 +200
        result = await _replace(principal_id, old.id, price="10.10", qty=800)
        new_id = result.fact["new_order_id"]
        assert result.fact["frozen_delta"] == 200
        snap = await _snapshot(account_id)
        position = snap["positions"][0]
        assert position.frozen_qty == 800
        assert position.qty_total == 1000
        await _assert_invariants(account_id)
        new_row = next(o for o in snap["orders"] if o.id == new_id)
        assert new_row.est_fee == Decimal("0.00")
        assert new_row.side == "sell"

        # 800 → 1500：新剩余 1500 > 可卖 200 + 原单未成交 800 = 1000 → 拒
        with pytest.raises(Conflict) as exc:
            await _replace(principal_id, new_id, price="10.00", qty=1500)
        assert exc.value.code == "risk.insufficient_position"
        assert exc.value.detail["sellable"] == 1000
        after = await _snapshot(account_id)
        assert next(o for o in after["orders"] if o.id == new_id).status == "submitted"
        assert after["positions"][0].frozen_qty == 800
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 9 保护腿


async def test_replace_reparents_and_shrinks_protection_triggers() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(
            principal_id,
            qty=1000,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        trigger_ids = [t.id for t in snap["triggers"]]
        assert len(trigger_ids) == 2
        assert {t.parent_order_id for t in snap["triggers"]} == {old.id}
        assert {t.qty for t in snap["triggers"]} == {1000}

        # 部分成交后保护腿转 armed：re-parent 时 reserved_qty 按新量夹紧
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        await _sync_frozen(account_id)
        async with session_scope() as session:
            for trigger_id in trigger_ids:
                row = await session.get(OmsOrderTrigger, trigger_id)
                row.status = str(TriggerStatus.ARMED)
                row.reserved_qty = 400

        result = await _replace(principal_id, old.id, price="10.20", qty=700)
        new_id = result.fact["new_order_id"]
        snap = await _snapshot(account_id)
        triggers = [t for t in snap["triggers"] if t.id in trigger_ids]
        assert {t.parent_order_id for t in triggers} == {new_id}
        assert {t.qty for t in triggers} == {700}
        assert {t.reserved_qty for t in triggers} == {400}
        assert {t.status for t in triggers} == {str(TriggerStatus.ARMED)}
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 10 批量撤


async def test_cancel_all_cancels_open_skips_filled_and_audits() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=100)
        await _place(principal_id, price="10.00", qty=100)
        await _place(principal_id, price="10.00", qty=100)
        snap = await _snapshot(account_id)
        filled_id = snap["orders"][1].id
        await _mark_filled(filled_id)
        await _sync_frozen(account_id)

        # 查询窗口只取在途：已 filled 的历史单不占 200 名额、也不该出现在结果里
        result = await _cancel_all(principal_id, account_id=account_id)
        assert result.fact["partial"] is False
        assert result.fact["next_cursor"] is None
        assert result.fact["total"] == 2
        assert len(result.fact["cancelled"]) == 2
        assert result.fact["skipped"] == []
        snap = await _snapshot(account_id, principal_id=principal_id)
        statuses = {o.id: o.status for o in snap["orders"]}
        assert statuses[filled_id] == "filled"
        assert [statuses[item["order_id"]] for item in result.fact["cancelled"]] == [
            "cancelled",
            "cancelled",
        ]
        assert snap["frozen_cash"] == Decimal("0.00")
        cancelled_events = [
            e for e in snap["events"] if e.type == "trading.order_cancelled"
        ]
        assert {e.payload["order_id"] for e in cancelled_events} == {
            item["order_id"] for item in result.fact["cancelled"]
        }
        assert all(e.payload["note"] == "cancel_all" for e in cancelled_events)
        assert all("cancel_all" in (e.payload["reason"] or "") for e in cancelled_events)
        audit = snap["audits"][-1]
        assert audit.action == "cancel_all"
        assert audit.detail["cancelled_count"] == 2
        assert audit.detail["skipped"] == []
        # 再撤一次：历史终态单（filled + 刚撤的两张）不参与扫描，结果为空
        again = await _cancel_all(principal_id, account_id=account_id)
        assert again.fact["total"] == 0
        assert again.fact["skipped"] == []
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_all_filters_by_code_and_side() -> None:
    principal_id = uuid.uuid4()
    sec1 = await _seed_security(CODE)
    sec2 = await _seed_security(CODE2)
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, code=CODE2, qty=1000)
    try:
        await _place(principal_id, code=CODE, side="buy", price="10.00", qty=100)
        await _place(principal_id, code=CODE2, side="buy", price="10.00", qty=100)
        await _place(principal_id, code=CODE2, side="sell", price="10.00", qty=100)
        snap = await _snapshot(account_id)
        order_ids = [o.id for o in snap["orders"]]
        target = next(
            o.id for o in snap["orders"] if o.code == CODE2 and o.side == "buy"
        )

        result = await _cancel_all(principal_id, code=CODE2, side="buy")
        assert [item["order_id"] for item in result.fact["cancelled"]] == [target]
        snap = await _snapshot(account_id)
        statuses = {o.id: o.status for o in snap["orders"]}
        assert statuses[target] == "cancelled"
        for order_id in order_ids:
            if order_id != target:
                assert statuses[order_id] == "submitted"
        await _assert_invariants(account_id)
    finally:
        await _cleanup(
            account_id,
            principal_id,
            security_inserted=sec1,
            extra_security_codes=(CODE2,) if sec2 else (),
        )


async def test_cancel_all_include_triggers_cancels_armed_oco() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(
            principal_id,
            qty=1000,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        trigger_ids = [t.id for t in snap["triggers"]]
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        await _sync_frozen(account_id)
        async with session_scope() as session:
            for trigger_id in trigger_ids:
                row = await session.get(OmsOrderTrigger, trigger_id)
                row.status = str(TriggerStatus.ARMED)
                row.reserved_qty = 400

        # 默认 false：只撤委托，armed 腿保持（不是 pending_fill，不会联动取消）
        result = await _cancel_all(principal_id)
        assert result.fact["triggers_cancelled"] == []
        snap = await _snapshot(account_id)
        assert {t.status for t in snap["triggers"]} == {str(TriggerStatus.ARMED)}

        # include_triggers=true：OCO 两腿整组取消，再撤委托
        await _place(
            principal_id,
            qty=500,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        snap = await _snapshot(account_id)
        new_order = next(o for o in snap["orders"] if o.status == "submitted")
        new_triggers = [
            t.id for t in snap["triggers"] if t.parent_order_id == new_order.id
        ]
        await _mark_partial(new_order.id, filled_qty=200, filled_amount="2000.00")
        await _sync_frozen(account_id)
        async with session_scope() as session:
            for trigger_id in new_triggers:
                row = await session.get(OmsOrderTrigger, trigger_id)
                row.status = str(TriggerStatus.ARMED)
                row.reserved_qty = 200

        result = await _cancel_all(principal_id, include_triggers=True)
        assert {item["trigger_id"] for item in result.fact["triggers_cancelled"]} >= set(
            new_triggers
        )
        snap = await _snapshot(account_id, principal_id=principal_id)
        cancelled_trigger_ids = {
            t.id
            for t in snap["triggers"]
            if t.status == str(TriggerStatus.CANCELLED)
        }
        assert set(new_triggers) <= cancelled_trigger_ids
        audit = snap["audits"][-1]
        assert audit.detail["include_triggers"] is True
        assert audit.detail["triggers_cancelled_count"] >= 2
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_all_default_skips_trigger_child_and_keeps_retry_budget() -> None:
    """默认批量撤不碰保护子单：子单进 skipped，保护腿保持 child_live / retry_count 不变。

    `include_triggers=true` 先撤触发腿再撤子单，子单终态回调看到已 cancelled 的腿，
    不再消耗 `retry_count`。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(
            principal_id,
            qty=1000,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        snap = await _snapshot(account_id)
        parent = snap["orders"][0]
        stop_leg = snap["triggers"][0]
        trigger_ids = [t.id for t in snap["triggers"]]
        await _mark_filled(parent.id)
        await _sync_frozen(account_id)
        await _seed_position(account_id, qty=1000)
        async with session_scope() as session:
            row = (
                await session.execute(
                    select(OmsPosition).where(
                        OmsPosition.account_id == account_id,
                        OmsPosition.code == CODE,
                    )
                )
            ).scalar_one()
            row.frozen_qty = 1000
            repo = SqlTradingRepository(session)
            child = await repo.add_order(
                Order(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    price=Decimal("9.50"),
                    qty=1000,
                    reason="保护子单",
                    submitted_at=NOW,
                    origin="risk_trigger",
                    parent_trigger_id=stop_leg.id,
                )
            )
            leg_row = await session.get(OmsOrderTrigger, stop_leg.id)
            assert leg_row is not None
            leg_row.status = str(TriggerStatus.CHILD_LIVE)
            leg_row.child_order_id = child.id
            leg_row.retry_count = 0
        await _assert_invariants(account_id)

        for _ in range(2):
            result = await _cancel_all(principal_id, account_id=account_id)
            assert result.fact["cancelled"] == []
            assert result.fact["triggers_cancelled"] == []
            assert result.fact["skipped"] == [
                {"order_id": child.id, "code": CODE, "reason": "order.trigger_child"}
            ]
            await _assert_invariants(account_id)

        async with session_scope() as session:
            child_row = await session.get(OmsOrder, child.id)
            leg_row = await session.get(OmsOrderTrigger, stop_leg.id)
            assert child_row is not None and child_row.status == "submitted"
            assert leg_row is not None
            assert leg_row.status == str(TriggerStatus.CHILD_LIVE)
            assert leg_row.retry_count == 0

        result = await _cancel_all(
            principal_id, account_id=account_id, include_triggers=True
        )
        assert [item["order_id"] for item in result.fact["cancelled"]] == [child.id]
        assert {item["trigger_id"] for item in result.fact["triggers_cancelled"]} == set(
            trigger_ids
        )
        async with session_scope() as session:
            child_row = await session.get(OmsOrder, child.id)
            leg_row = await session.get(OmsOrderTrigger, stop_leg.id)
            assert child_row is not None and child_row.status == "cancelled"
            assert leg_row is not None
            assert leg_row.status == str(TriggerStatus.CANCELLED)
            assert leg_row.retry_count == 0
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_idempotency_key_moves_to_new_order() -> None:
    """改单后 replay 原 idempotency_key 命中新单，不再拿到已撤销的旧单。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    key = f"idem-replace-{uuid.uuid4().hex}"
    try:
        first = await _place(
            principal_id, price="10.00", qty=100, idempotency_key=key
        )
        old_id = first.fact["id"]
        changed = await _replace(principal_id, old_id, price="10.20", qty=200)
        new_id = changed.fact["new_order_id"]

        snap = await _snapshot(account_id)
        old_row = next(o for o in snap["orders"] if o.id == old_id)
        new_row = next(o for o in snap["orders"] if o.id == new_id)
        assert old_row.idempotency_key is None
        assert new_row.idempotency_key == key

        replay = await _place(
            principal_id, price="10.00", qty=100, idempotency_key=key
        )
        assert replay.fact["id"] == new_id
        assert replay.extra.get("duplicate") is True

        # 连续改单：key 继续跟着最新一张单走
        changed2 = await _replace(principal_id, new_id, price="10.10", qty=300)
        newest_id = changed2.fact["new_order_id"]
        replay2 = await _place(
            principal_id, price="10.00", qty=100, idempotency_key=key
        )
        assert replay2.fact["id"] == newest_id
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_amplifies_full_protection_when_qty_grows() -> None:
    """整单保护腿随改单加量放大；显式部分保护不被强行放大。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(
            principal_id,
            qty=1000,
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        )
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        trigger_ids = [t.id for t in snap["triggers"]]
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        await _sync_frozen(account_id)
        async with session_scope() as session:
            for trigger_id in trigger_ids:
                row = await session.get(OmsOrderTrigger, trigger_id)
                assert row is not None
                row.status = str(TriggerStatus.ARMED)
                row.reserved_qty = 400

        result = await _replace(principal_id, old.id, price="10.20", qty=1500)
        new_id = result.fact["new_order_id"]
        snap = await _snapshot(account_id)
        triggers = [t for t in snap["triggers"] if t.id in trigger_ids]
        assert {t.parent_order_id for t in triggers} == {new_id}
        assert {t.qty for t in triggers} == {1500}
        assert {t.reserved_qty for t in triggers} == {400}
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_to_filled_qty_marks_new_order_filled() -> None:
    """qty == filled_qty：新单即终态 filled，冻结清零，旧单仍发 replace 撤单事件。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        old = snap["orders"][0]
        await _mark_partial(old.id, filled_qty=400, filled_amount="4000.00")
        await _sync_frozen(account_id)

        result = await _replace(principal_id, old.id, price="10.00", qty=400)
        new_id = result.fact["new_order_id"]
        assert result.fact["status"] == "filled"
        assert result.fact["remaining_qty"] == 0

        snap = await _snapshot(account_id, principal_id=principal_id)
        new_row = next(o for o in snap["orders"] if o.id == new_id)
        old_row = next(o for o in snap["orders"] if o.id == old.id)
        assert new_row.status == "filled"
        assert new_row.filled_qty == 400
        assert new_row.filled_at is not None
        assert new_row.auction_pending is False
        assert old_row.status == "cancelled"
        assert snap["frozen_cash"] == Decimal("0.00")
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_archived_account_rejects_replace_and_cancel_all() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=100)
        before = await _snapshot(account_id, principal_id=principal_id)
        order_id = before["orders"][0].id
        await _archive_account(account_id)

        with pytest.raises(NotFound) as exc:
            await _replace(principal_id, order_id, price="10.10", qty=200)
        assert exc.value.code == "account.not_found"
        with pytest.raises(NotFound) as exc:
            await _cancel_all(principal_id, account_id=account_id)
        assert exc.value.code == "account.not_found"

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status) for o in after["orders"]] == [
            (o.id, o.status) for o in before["orders"]
        ]
        assert after["frozen_cash"] == before["frozen_cash"]
        assert len(after["audits"]) == len(before["audits"])
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_in_opening_auction_keeps_new_order_in_auction_pool() -> None:
    """09:15–09:20 开盘竞价可改单：新单继承竞价池标记，旧单终态清标记。"""
    auction_now = datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ)
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place(
            principal_id,
            price="10.00",
            qty=100,
            market=_market(as_of=auction_now),
            now=auction_now,
        )
        old_id = placed.fact["id"]
        result = await _replace(
            principal_id,
            old_id,
            price="10.10",
            qty=200,
            market=_market(price="10.10", as_of=auction_now),
            now=auction_now,
        )
        new_id = result.fact["new_order_id"]
        snap = await _snapshot(account_id)
        old_row = next(o for o in snap["orders"] if o.id == old_id)
        new_row = next(o for o in snap["orders"] if o.id == new_id)
        assert old_row.status == "cancelled"
        assert old_row.auction_pending is False
        assert new_row.status == "submitted"
        assert new_row.auction_pending is True
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_all_pagination_over_200() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id, cash="1000000.00")
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            for _ in range(201):
                await repo.add_order(
                    Order(
                        account_id=account_id,
                        code=CODE,
                        side=Side.BUY,
                        price=Decimal("10.00"),
                        qty=100,
                        est_fee=calc_fee(Side.BUY, Decimal("1000.00")).total,
                        reason="分页测试",
                        submitted_at=NOW,
                    )
                )
        await _sync_frozen(account_id)
        await _assert_invariants(account_id)

        first = await _cancel_all(principal_id)
        assert first.fact["partial"] is True
        assert len(first.fact["cancelled"]) == 200
        assert first.fact["next_cursor"] is not None
        await _assert_invariants(account_id)

        second = await _cancel_all(principal_id, cursor=first.fact["next_cursor"])
        assert second.fact["partial"] is False
        assert second.fact["next_cursor"] is None
        assert len(second.fact["cancelled"]) == 1
        await _assert_invariants(account_id)
        snap = await _snapshot(account_id)
        assert {o.status for o in snap["orders"]} == {"cancelled"}
        assert snap["frozen_cash"] == Decimal("0.00")

        with pytest.raises(InvalidArgument) as exc:
            await _cancel_all(principal_id, cursor="not-a-number")
        assert exc.value.code == "order.bad_cursor"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_all_ownership_and_empty_account() -> None:
    principal_id = uuid.uuid4()
    other_principal = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        empty = await _cancel_all(principal_id)
        assert empty.fact == {
            "cancelled": [],
            "skipped": [],
            "triggers_cancelled": [],
            "total": 0,
            "partial": False,
            "next_cursor": None,
        }

        await _place(principal_id, price="10.00", qty=100)
        snap = await _snapshot(account_id)
        order_id = snap["orders"][0].id

        with pytest.raises(NotFound) as exc:
            await _cancel_all(other_principal, account_id=account_id)
        assert exc.value.code == "account.not_found"
        with pytest.raises(NotFound) as exc:
            await _replace(other_principal, order_id, price="10.10", qty=100)
        assert exc.value.code == "order.not_found"
        snap = await _snapshot(account_id)
        assert snap["orders"][0].status == "submitted"
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 并发


async def test_replace_vs_cancel_all_concurrently_no_double_unfreeze() -> None:
    """同一账户并发改单与批量撤：advisory 串行；失败方看到 account.busy/state_changed，
    冻结既不重复解冻也不泄漏，最后一次快照仍满足不变量。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        order_id = snap["orders"][0].id

        async def do_replace():
            try:
                return ("replace", await _replace(principal_id, order_id, price="10.20", qty=800))
            except Exception as exc:  # noqa: BLE001 - 记录竞争结果
                return ("replace", exc)

        async def do_cancel_all():
            try:
                return ("cancel_all", await _cancel_all(principal_id))
            except Exception as exc:  # noqa: BLE001
                return ("cancel_all", exc)

        outcomes = await asyncio.gather(do_replace(), do_cancel_all())
        kinds = {kind for kind, _ in outcomes}
        assert kinds == {"replace", "cancel_all"}
        errors = [value for _, value in outcomes if isinstance(value, Exception)]
        assert all(
            isinstance(err, (Conflict, NotFound)) for err in errors
        ), [type(err).__name__ for err in errors]

        await _assert_invariants(account_id)
        snap = await _snapshot(account_id)
        open_buy = [o for o in snap["orders"] if o.status in ("submitted", "partial")]
        # 冻结只对应仍在途的单；双重解冻会让 frozen_cash 低于该值，不变量兜底
        assert snap["frozen_cash"] == money(
            sum(
                (
                    buy_frozen_remaining(
                        price=o.price, qty=o.qty, est_fee=o.est_fee, filled_qty=o.filled_qty
                    )
                    for o in open_buy
                ),
                ZERO,
            )
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_replace_returns_busy_while_matcher_holds_account_advisory() -> None:
    """撮合持 advisory 时改单不排队等行锁：返回 account.busy，旧单与冻结原样。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        order_id = snap["orders"][0].id
        before_frozen = snap["frozen_cash"]

        held = asyncio.Event()
        release = asyncio.Event()

        async def matcher_side():
            async with session_scope() as session:
                repo = SqlTradingRepository(session)
                assert await repo.try_lock_account(account_id)
                assert await repo.get_order_for_update(order_id) is not None
                held.set()
                await release.wait()
                # 不提交：回滚等价于本轮撮合放弃
                await session.rollback()

        task = asyncio.create_task(matcher_side())
        await held.wait()
        try:
            with pytest.raises(Conflict) as exc:
                await _replace(principal_id, order_id, price="10.20", qty=800)
            assert exc.value.code == "account.busy"
        finally:
            release.set()
            await task

        snap = await _snapshot(account_id)
        assert snap["orders"][0].status == "submitted"
        assert snap["frozen_cash"] == before_frozen
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 故障注入


class _ExplodingRepo(SqlTradingRepository):
    """在指定方法之后抛错，验证改单事务的回滚边界。"""

    def __init__(self, session, *, explode_after: str) -> None:
        super().__init__(session)
        self._explode_after = explode_after
        self._fired = False

    async def add_order(self, order):
        saved = await super().add_order(order)
        if self._explode_after == "add_order" and not self._fired:
            self._fired = True
            raise RuntimeError("boom after add_order")
        return saved

    async def emit(self, event):
        created = await super().emit(event)
        if self._explode_after == "emit" and not self._fired:
            self._fired = True
            raise RuntimeError("boom after emit")
        return created

    async def commit(self) -> None:
        if self._explode_after == "commit" and not self._fired:
            self._fired = True
            raise RuntimeError("boom before commit")
        await super().commit()


@pytest.mark.parametrize("explode_after", ["add_order", "emit", "commit"])
async def test_replace_fault_injection_rolls_back_everything(explode_after: str) -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        before = await _snapshot(account_id, principal_id=principal_id)
        old_id = before["orders"][0].id
        before_audits = len(before["audits"])

        async with session_scope() as session:
            repo = _ExplodingRepo(session, explode_after=explode_after)
            with pytest.raises(RuntimeError, match="boom"):
                await replace_order(
                    repo,
                    _market(),
                    _settings(),
                    ReplaceOrderCommand(
                        order_id=old_id, price=Decimal("10.20"), qty=800, reason="故障注入"
                    ),
                    principal_id=principal_id,
                    now=NOW,
                )

        after = await _snapshot(account_id, principal_id=principal_id)
        assert [(o.id, o.status, o.filled_qty) for o in after["orders"]] == [
            (o.id, o.status, o.filled_qty) for o in before["orders"]
        ]
        assert after["orders"][0].replaced_by_order_id is None
        assert after["frozen_cash"] == before["frozen_cash"]
        assert len(after["events"]) == len(before["events"])
        assert len(after["audits"]) == before_audits
        assert after["triggers"] == before["triggers"]
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_all_releases_multiple_sell_orders_cumulatively() -> None:
    """同一持仓多张卖单批量撤：累计解冻 700 股（身份映射逐笔累计，不漏解冻）。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=1000)
    try:
        await _place(principal_id, side="sell", price="10.00", qty=300)
        await _place(principal_id, side="sell", price="10.00", qty=400)
        snap = await _snapshot(account_id)
        assert snap["positions"][0].frozen_qty == 700
        await _assert_invariants(account_id)

        result = await _cancel_all(principal_id)
        assert len(result.fact["cancelled"]) == 2
        snap = await _snapshot(account_id)
        position = snap["positions"][0]
        assert position.frozen_qty == 0
        assert position.qty_total == 1000
        assert position.qty_available - position.frozen_qty == 1000
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_cancel_all_returns_busy_while_matcher_holds_account_advisory() -> None:
    """撮合持 advisory 时批量撤不排队等行锁：返回 account.busy，委托与冻结原样。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _place(principal_id, price="10.00", qty=1000)
        snap = await _snapshot(account_id)
        order_id = snap["orders"][0].id
        before_frozen = snap["frozen_cash"]

        held = asyncio.Event()
        release = asyncio.Event()

        async def matcher_side():
            async with session_scope() as session:
                repo = SqlTradingRepository(session)
                assert await repo.try_lock_account(account_id)
                assert await repo.get_order_for_update(order_id) is not None
                held.set()
                await release.wait()
                await session.rollback()

        task = asyncio.create_task(matcher_side())
        await held.wait()
        try:
            with pytest.raises(Conflict) as exc:
                await _cancel_all(principal_id)
            assert exc.value.code == "account.busy"
        finally:
            release.set()
            await task

        snap = await _snapshot(account_id)
        assert snap["orders"][0].status == "submitted"
        assert snap["frozen_cash"] == before_frozen
        result = await _cancel_all(principal_id)
        assert len(result.fact["cancelled"]) == 1
        await _assert_invariants(account_id)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
