"""真库 + 假行情：S1 原生止损/止盈（OCO）的端到端七场景。

对应 `docs/design/execution-chain.md` §5.11。为什么必须真库：保护链路跨
`place_order`（冻结/账务）→ 撮合 `_settle`（同一事务改 trigger 表）→
`TriggerEngine`（认领 + 另一事务下子单）三段，FakeRepo 测不到事务边界、
`FOR UPDATE` 和 JSONB 往返；假行情是为了让价格完全可控（9.49 触发、9.00 跌停等）。

每个用例自建 engine（不复用进程内单例，理由同 `tests/test_execution_chain_repo.py`），
结束时按 account_id 把本用例写的行删干净。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings
from app.shared.kernel.errors import DomainError, Forbidden
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.application.liquidation import LiquidateAccountAtMarket
from app.trading.application.matching import OrderMatcher
from app.trading.application.orders import (
    PlaceOrderCommand,
    cancel_order,
    place_order,
)
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.domain.models import BookView, QuoteView
from app.trading.domain.trigger import TriggerStatus
from app.trading.infrastructure.sql_repository import SqlTradingRepository

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600000"
NOW = now_cn()
TODAY = trade_date_of(NOW)


class FakeMarket:
    """可改价的行情桩：七场景全靠它把价格推到指定位置。"""

    def __init__(self) -> None:
        self.price = Decimal("10.00")
        self.bid1 = Decimal("9.99")
        self.ask1 = Decimal("10.01")
        self.book_qty = 100_000

    def set(self, price: str, *, bid1: str | None = None, ask1: str | None = None) -> None:
        self.price = Decimal(price)
        self.bid1 = Decimal(bid1) if bid1 else self.price
        self.ask1 = Decimal(ask1) if ask1 else self.price

    async def quote(self, code: str) -> QuoteView:
        return QuoteView(
            code=code,
            name="浦发银行",
            price=self.price,
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=now_cn(),
            ingested_at=now_cn(),
            trade_date=TODAY,
            source="eastmoney",
        )

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        return {code: await self.quote(code) for code in codes}

    async def book(self, code: str) -> BookView:
        from app.trading.domain.models import BookLevel

        return BookView(
            code=code,
            bids=(BookLevel(self.bid1, self.book_qty),),
            asks=(BookLevel(self.ask1, self.book_qty),),
            ts=now_cn(),
            ingested_at=now_cn(),
            trade_date=TODAY,
            source="test",
        )


@dataclass
class Ctx:
    account_id: uuid.UUID
    principal_id: uuid.UUID
    market: FakeMarket
    matcher: OrderMatcher
    engine: TriggerEngine
    settings: Settings
    factory: async_sessionmaker[AsyncSession]

    def scope(self):
        factory = self.factory

        @asynccontextmanager
        async def _scope() -> AsyncIterator[SqlTradingRepository]:
            async with factory() as session:
                yield SqlTradingRepository(session)

        return _scope()

    async def repo(self, fn):
        async with self.scope() as repo:
            result = await fn(repo)
            await repo.commit()
            return result

    async def triggers(self) -> list:
        async with self.scope() as repo:
            rows = await repo.list_triggers_by_account(
                self.account_id,
                statuses=[
                    TriggerStatus.PENDING_FILL,
                    TriggerStatus.ARMED,
                    TriggerStatus.PAUSED,
                    TriggerStatus.FIRING,
                    TriggerStatus.CHILD_LIVE,
                    TriggerStatus.FILLED,
                    TriggerStatus.CANCELLED,
                    TriggerStatus.REJECTED,
                ],
                limit=100,
            )
            await repo.commit()
            return rows

    async def buy(
        self,
        *,
        qty: int = 1000,
        price: str = "10.00",
        protect=None,
        protection_health=None,
    ):
        async with self.scope() as repo:
            result = await place_order(
                repo,
                self.market,
                self.settings,
                PlaceOrderCommand(
                    code=CODE,
                    side="buy",
                    price=Decimal(price),
                    qty=qty,
                    reason="集成用例",
                    protect=protect,
                ),
                principal_id=self.principal_id,
                now=now_cn(),
                protection_health=protection_health,
            )
            await repo.commit()
            return result


async def _cleanup(session: AsyncSession, account_id: uuid.UUID) -> None:
    for table in (
        "oms_order_trigger",
        "oms_trade",
        "oms_ledger",
        "oms_order",
        "oms_position",
        "oms_roll",
        "risk_breaker",
    ):
        await session.execute(
            text(f"delete from {table} where account_id = :aid"), {"aid": account_id}
        )
    await session.execute(
        text("delete from audit_log where subject_type = 'account' and subject_id = :sid"),
        {"sid": str(account_id)},
    )
    await session.execute(
        text("delete from event where subject_type in ('account', 'order') and payload->>'account_id' = :sid"),
        {"sid": str(account_id)},
    )
    await session.execute(
        text("delete from capital_account where id = :aid"), {"aid": account_id}
    )
    await session.commit()


@asynccontextmanager
async def _ctx(*, cash: str = "1000000.00") -> AsyncIterator[Ctx]:
    engine = create_async_engine(get_settings().database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        try:
            has_security = (
                await session.execute(
                    text("select 1 from securities where code = :code"),
                    {"code": CODE},
                )
            ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 - 连不上库 = 本机无库
            await engine.dispose()
            pytest.skip(f"OCO 集成用例需要真库：{exc}")
        if has_security is None:
            await engine.dispose()
            pytest.skip(f"真库缺 {CODE} 证券主数据（先跑 sync_marketdata）")
        principal = uuid.uuid4()
        account_id = (
            await session.execute(
                text(
                    "insert into capital_account (principal_id, name, cash, "
                    "withdrawable_cash, initial_capital) "
                    "values (:pid, :name, :cash, :cash, :cash) returning id"
                ),
                {
                    "pid": principal,
                    "name": f"pr3-oco-{uuid.uuid4().hex[:8]}",
                    "cash": cash,
                },
            )
        ).scalar_one()
        await session.commit()

    settings = Settings(
        dev_principal_id=principal,
        matcher_force_session=True,
        matcher_book_max_age_seconds=600.0,
        protection_enabled=True,
    )
    market = FakeMarket()
    ctx = Ctx(
        account_id=account_id,
        principal_id=principal,
        market=market,
        matcher=None,  # type: ignore[arg-type]
        engine=None,  # type: ignore[arg-type]
        settings=settings,
        factory=factory,
    )

    def scope():
        @asynccontextmanager
        async def _scope() -> AsyncIterator[SqlTradingRepository]:
            async with factory() as session:
                yield SqlTradingRepository(session)

        return _scope()

    ctx.engine = TriggerEngine(scope, market, settings)
    ctx.matcher = OrderMatcher(
        repo_scope=scope,
        market=market,
        settings=settings,
        task_enabled=False,
        trigger_engine=ctx.engine,
    )
    try:
        yield ctx
    finally:
        async with factory() as session:
            await _cleanup(session, account_id)
        await engine.dispose()


async def _roll_t1(ctx: Ctx) -> None:
    """把当日买入的持仓切成"次日可卖"（等价于 roll_t1 解锁）。"""
    async with ctx.scope() as repo:
        position = await repo.get_position(ctx.account_id, CODE, for_update=True)
        assert position is not None
        position.qty_available = position.qty_total
        await repo.save_position(position)
        await repo.commit()


async def _fill_buy(ctx: Ctx, *, result) -> None:
    """让刚下的买单在下一轮撮合里成交（行情 10.00，卖一 10.01 不成交；买一 9.99）。"""
    assert result.ok, result
    await ctx.matcher.run_once()


# ------------------------------------------------------- 场景 1：成交后 arm


async def test_buy_fill_arms_oco_and_exposes_protection():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"})
        assert result.ok, result
        assert result.fact["protection"]["status"] == "pending_fill"
        assert len(result.fact["protection"]["trigger_ids"]) == 2

        pending = await ctx.triggers()
        assert {t.status for t in pending} == {TriggerStatus.PENDING_FILL}

        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        armed = await ctx.triggers()
        assert {t.status for t in armed} == {TriggerStatus.ARMED}
        assert {t.reserved_qty for t in armed} == {1000}
        assert len({t.oco_group for t in armed}) == 1

        from app.trading.application.portfolio import list_positions

        async with ctx.scope() as repo:
            listed = await list_positions(
                repo,
                ctx.market,
                ctx.settings,
                principal_id=ctx.principal_id,
                account_id=ctx.account_id,
            )
            await repo.commit()
        item = next(i for i in listed.fact["items"] if i["code"] == CODE)
        assert item["protected_qty"] == 1000
        assert item["unprotected_qty"] == 0
        assert len(item["protection"]) == 2


# ------------------------------------------------- 场景 2：触发 → 子单成交


async def test_stop_trigger_fires_child_sell_and_cancels_sibling():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        # 跌破止损：卖价取有效区间下沿（主板 = 跌停 9.00），子单在 9.00 挂出后
        # 下一轮按盘口成交（假盘口买一 = 9.49）
        ctx.market.set("9.49", bid1="9.49", ask1="9.50")
        await ctx.matcher.run_once()

        rows = await ctx.triggers()
        assert len(rows) == 1
        assert rows[0].status is TriggerStatus.FILLED

        from app.trading.application.portfolio import list_positions

        async with ctx.scope() as repo:
            listed = await list_positions(
                repo,
                ctx.market,
                ctx.settings,
                principal_id=ctx.principal_id,
                account_id=ctx.account_id,
            )
            await repo.commit()
        assert not [i for i in listed.fact["items"] if i["code"] == CODE and i["qty_total"]]

        # 子单价格是有效下沿而不是"限价"
        async with ctx.scope() as repo:
            orders = await repo.list_orders(ctx.account_id, limit=10)
            await repo.commit()
        child = next(o for o in orders if o.origin == "risk_trigger")
        assert child.price == Decimal("9.00")
        assert child.priority == 10
        assert child.parent_trigger_id == rows[0].id


# ---------------------------------------------------- 场景 3：T+1 不拒单


async def test_t1_blocks_without_rejecting_then_fires_after_roll():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)

        # 当天买入：qty_available 仍是 0（T+1），行情已跌破止损
        async with ctx.scope() as repo:
            position = await repo.get_position(ctx.account_id, CODE, for_update=True)
            assert position is not None
            position.qty_available = 0
            await repo.save_position(position)
            await repo.commit()

        ctx.market.set("9.49", bid1="9.49", ask1="9.50")
        await ctx.matcher.run_once()

        rows = await ctx.triggers()
        assert {t.status for t in rows} == {TriggerStatus.ARMED}
        assert {t.last_block_reason for t in rows} == {"t1.unsellable"}

        # 次日 roll_t1 解锁后再评估：这次必须发单
        async with ctx.scope() as repo:
            position = await repo.get_position(ctx.account_id, CODE, for_update=True)
            assert position is not None
            position.qty_available = 1000
            await repo.save_position(position)
            await repo.commit()
        await ctx.matcher.run_once()
        rows = await ctx.triggers()
        assert rows[0].status is TriggerStatus.FILLED


# ------------------------------------------------ 场景 4：子单被拒 → rejected


async def test_child_rejected_on_insufficient_position_marks_rejected():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        trigger = (await ctx.triggers())[0]
        # 认领后持仓被撤走（并发人工卖出）→ place_order 必须报 insufficient_position
        claimed = await ctx.engine._claim(trigger, await ctx.market.quote(CODE), now_cn())
        assert claimed is not None
        async with ctx.scope() as repo:
            position = await repo.get_position(ctx.account_id, CODE, for_update=True)
            assert position is not None
            # 持仓还在但都不可卖（被人工挂单全部冻住）：frozen_qty 是 qty_available
            # 的子集，sellable_qty = qty_available - frozen_qty = 0；申报量校验能过，
            # 到 sellable 检查才会报 risk.insufficient_position
            position.qty_available = position.qty_total
            position.frozen_qty = position.qty_total
            await repo.save_position(position)
            await repo.commit()

        from app.trading.application.trigger_engine import TriggerRunSummary

        await ctx.engine._fire(claimed, Decimal("9.00"), now_cn(), TriggerRunSummary())

        rows = await ctx.triggers()
        assert rows[0].status is TriggerStatus.REJECTED
        assert rows[0].reason == "risk.insufficient_position"


# ------------------------------------------------------ 场景 5：崩溃恢复


async def test_firing_restart_recovers_by_child_idempotency_key():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)
        trigger = (await ctx.triggers())[0]

        # 模拟「认领后进程崩溃」：firing 卡死 60s，但子单已按幂等键落库
        from datetime import timedelta

        async with ctx.scope() as repo:
            fresh = await repo.get_trigger_for_update(trigger.id)
            assert fresh is not None
            fresh.status = TriggerStatus.FIRING
            fresh.fire_seq = 1
            fresh.firing_since = now_cn() - timedelta(seconds=60)
            fresh.child_idempotency_key = f"protect:{fresh.id}:1"
            await repo.save_trigger(fresh)
            await repo.commit()

        async with ctx.scope() as repo:
            child = await place_order(
                repo,
                ctx.market,
                ctx.settings,
                PlaceOrderCommand(
                    code=CODE,
                    side="sell",
                    price=Decimal("9.00"),
                    qty=1000,
                    reason="崩溃前已下的子单",
                    idempotency_key=f"protect:{trigger.id}:1",
                    account_id=ctx.account_id,
                    origin="risk_trigger",
                    priority=10,
                ),
                principal_id=ctx.principal_id,
                now=now_cn(),
            )
            await repo.commit()
        assert child.ok, child

        await ctx.engine.run_once(now_cn())

        rows = await ctx.triggers()
        assert rows[0].status is TriggerStatus.CHILD_LIVE
        assert rows[0].child_order_id == child.fact["id"]
        # 没有第二张子单
        async with ctx.scope() as repo:
            orders = await repo.list_orders(ctx.account_id, limit=10)
            await repo.commit()
        assert len([o for o in orders if o.origin == "risk_trigger"]) == 1


# ------------------------------------------- 场景 6：人工卖出按剩余持仓重算


async def test_manual_sell_shrinks_reserved_then_cancels_group():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        async def _sell(qty: int):
            ctx.market.set("10.00", bid1="10.00", ask1="10.01")
            async with ctx.scope() as repo:
                sold = await place_order(
                    repo,
                    ctx.market,
                    ctx.settings,
                    PlaceOrderCommand(
                        code=CODE,
                        side="sell",
                        price=Decimal("10.00"),
                        qty=qty,
                        reason="人工减仓",
                        account_id=ctx.account_id,
                    ),
                    principal_id=ctx.principal_id,
                    now=now_cn(),
                )
                await repo.commit()
            assert sold.ok, sold
            await ctx.matcher.run_once()

        await _sell(400)
        rows = await ctx.triggers()
        assert {t.reserved_qty for t in rows} == {600}
        assert {t.status for t in rows} == {TriggerStatus.ARMED}

        await _sell(600)
        rows = await ctx.triggers()
        assert {t.status for t in rows} == {TriggerStatus.CANCELLED}


# ------------------------------------------------------- 场景 7：撤父单级联


async def test_cancel_unfilled_buy_drops_pending_trigger():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        assert result.ok, result

        async with ctx.scope() as repo:
            cancelled = await cancel_order(
                repo,
                ctx.settings,
                result.fact["id"],
                reason="测撤单",
                principal_id=ctx.principal_id,
                now=now_cn(),
            )
            await repo.commit()
        assert cancelled.ok, cancelled
        rows = await ctx.triggers()
        assert {t.status for t in rows} == {TriggerStatus.CANCELLED}


async def test_cancel_filled_buy_keeps_armed_protection():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        async with ctx.scope() as repo:
            # 已成交的父单撤不动（FILLED 是终态），保护必须保持不变
            try:
                await cancel_order(
                    repo,
                    ctx.settings,
                    result.fact["id"],
                    reason="测撤单",
                    principal_id=ctx.principal_id,
                    now=now_cn(),
                )
                await repo.commit()
            except Exception:  # noqa: BLE001 - 已成交撤单按约定报错
                await repo.rollback()
        rows = await ctx.triggers()
        assert {t.status for t in rows} == {TriggerStatus.ARMED}


# ---------------------------------------------------- S4：触发事件（§8.2/§8.7）


async def _events(ctx: Ctx, event_type: str) -> list[dict]:
    """按类型查本账户的事件（事件中枢与交易写在同一库，经 account_id 关联）。"""
    async with ctx.factory() as session:
        rows = (
            await session.execute(
                text(
                    "select type, severity, subject_type, subject_id, payload, "
                    "dedupe_key, origin from event "
                    "where type = :type and payload->>'account_id' = :aid order by id"
                ),
                {"type": event_type, "aid": str(ctx.account_id)},
            )
        ).mappings().all()
        await session.rollback()
        return [dict(r) for r in rows]


async def test_oco_stop_emits_order_triggered_after_child_result():
    """触发事件在子单结果确定后发：severity 按 kind、payload 带子单 id/状态。"""
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        ctx.market.set("9.49", bid1="9.49", ask1="9.50")
        await ctx.matcher.run_once()

        trigger = (await ctx.triggers())[0]
        assert trigger.status is TriggerStatus.FILLED
        events = await _events(ctx, "trading.order_triggered")
        assert len(events) == 1

        event = events[0]
        assert event["severity"] == 0  # stop_loss 保命触发 = P0
        assert event["subject_type"] == "stock"
        assert event["subject_id"] == CODE
        assert event["dedupe_key"] == f"trigger:{trigger.id}:1"

        payload = event["payload"]
        assert payload["trigger_id"] == trigger.id
        assert payload["kind"] == "stop_loss"  # 只绑止损，不是 OCO 双腿
        assert payload["child_order_id"] == trigger.child_order_id
        assert payload["child_status"] == "submitted"  # 子单已受理（随后才成交）
        assert payload["qty"] == 1000
        assert payload["trigger_snapshot"]["price"] == "9.49"
        assert payload["trigger_snapshot"]["change_pct"] == "-5.10"
        assert payload["trigger_snapshot"]["sealed"] is False
        assert payload["action"]["type"] == "far_limit"
        assert payload["position_qty"] == 1000
        assert payload["sellable_qty"] == 1000
        assert payload["gaps"] == []

        # 子单成交事件也能回指触发单（§8.3）
        fills = await _events(ctx, "trading.order_filled")
        child_fill = next(f for f in fills if f["payload"]["order_id"] == trigger.child_order_id)
        assert child_fill["payload"]["origin"] == "risk_trigger"
        assert child_fill["payload"]["parent_trigger_id"] == trigger.id


async def test_order_triggered_replay_same_fire_seq_is_delivered_once():
    """崩溃恢复按 child_idempotency_key 补发；同 trigger+fire_seq 只投一次。"""
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)
        trigger = (await ctx.triggers())[0]

        from app.trading.application.events import triggered_event

        first = triggered_event(
            trigger=trigger, as_of=now_cn(), child_order_id=999, child_status="submitted"
        )
        replay = triggered_event(
            trigger=trigger, as_of=now_cn(), child_order_id=999, child_status="submitted"
        )
        async with ctx.scope() as repo:
            assert await repo.emit(first) is True
            await repo.commit()
        async with ctx.scope() as repo:
            assert await repo.emit(replay) is False  # dedupe 命中，不再投递
            await repo.commit()

        events = await _events(ctx, "trading.order_triggered")
        assert len(events) == 1
        assert events[0]["dedupe_key"] == f"trigger:{trigger.id}:0"


async def test_rejected_child_emits_triggered_and_rejected_events_correlated():
    """子单被拒：order_triggered.child_status=rejected 与 order_rejected 都要有，且可关联。"""
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        trigger = (await ctx.triggers())[0]
        claimed = await ctx.engine._claim(trigger, await ctx.market.quote(CODE), now_cn())
        assert claimed is not None
        async with ctx.scope() as repo:
            position = await repo.get_position(ctx.account_id, CODE, for_update=True)
            assert position is not None
            # 全部可卖量被在途卖单冻住（frozen_qty ⊆ qty_available）→ sellable = 0
            position.qty_available = position.qty_total
            position.frozen_qty = position.qty_total
            await repo.save_position(position)
            await repo.commit()

        from app.trading.application.trigger_engine import TriggerRunSummary

        await ctx.engine._fire(claimed, Decimal("9.00"), now_cn(), TriggerRunSummary())

        triggered = await _events(ctx, "trading.order_triggered")
        rejected = await _events(ctx, "trading.order_rejected")
        assert len(triggered) == 1 and len(rejected) == 1

        assert triggered[0]["payload"]["child_status"] == "rejected"
        assert triggered[0]["payload"]["child_order_id"] is None
        assert triggered[0]["payload"]["rejection"]["code"] == "risk.insufficient_position"
        assert triggered[0]["dedupe_key"] == f"trigger:{trigger.id}:1"

        assert rejected[0]["payload"]["trigger_id"] == trigger.id
        assert rejected[0]["payload"]["origin"] == "risk_trigger"
        assert rejected[0]["payload"]["rejection"]["code"] == "risk.insufficient_position"
        # 两条事件用同一个 trigger_id 关联
        assert triggered[0]["payload"]["trigger_id"] == rejected[0]["payload"]["trigger_id"]


# --------------------------------------- 缺口 1：引擎 stale 拒带 protect 的 BUY


async def _make_engine_stale(ctx: Ctx) -> None:
    """让引擎先成功一轮，再把成功时刻拨老并让下一轮真失败（模拟连续抛异常）。"""
    await ctx.matcher.run_once()
    ctx.engine._last_successful_cycle_at = now_cn() - timedelta(seconds=10)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    ctx.engine._recover = boom  # type: ignore[method-assign]
    await ctx.engine.run_once(now_cn())


async def test_stale_engine_rejects_protected_buy_only(monkeypatch):
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        await _make_engine_stale(ctx)

        health = ctx.engine.health()
        assert health["state"] == "error"
        assert health["stale"] is True
        assert health["stale_threshold_seconds"] == 6.0
        assert health["last_ok_age_seconds"] >= 6

        with pytest.raises(Forbidden) as exc:
            await ctx.buy(
                protect={"stop_loss_price": "9.50"},
                protection_health=ctx.engine.health,
            )
        assert exc.value.code == "risk.protection_unavailable"
        assert exc.value.detail["last_ok_age_seconds"] >= 6
        assert exc.value.detail["last_ok_at"] is not None
        assert exc.value.detail["engine_state"] == "error"

        # 不带 protect 的 BUY 与引擎无关，必须正常过
        plain = await ctx.buy(protection_health=ctx.engine.health)
        assert plain.ok, plain


async def test_stale_engine_does_not_block_outside_continuous_session(monkeypatch):
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        await _make_engine_stale(ctx)
        # 非连续竞价（午休/收盘后）：引擎本来就不跑，不能因此拒单
        monkeypatch.setattr(ctx.engine, "_protection_session_open", lambda _now: False)
        assert ctx.engine.health()["stale"] is False

        result = await ctx.buy(
            protect={"stop_loss_price": "9.50"},
            protection_health=ctx.engine.health,
        )
        assert result.ok, result


async def test_disabled_protection_never_reports_stale(monkeypatch):
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        await _make_engine_stale(ctx)
        ctx.settings.protection_enabled = False
        assert ctx.engine.health()["stale"] is False

        # 引擎整个 no-op，带 protect 的单走 trigger.disabled，不是 protection_unavailable
        with pytest.raises(DomainError) as exc:
            await ctx.buy(
                protect={"stop_loss_price": "9.50"},
                protection_health=ctx.engine.health,
            )
        assert exc.value.code == "trigger.disabled"


# --------------------------------------- 缺口 2：退赛/结算先撤全部 trigger


async def test_liquidation_cancels_active_triggers_before_flat():
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(
            protect={"stop_loss_price": "9.50", "take_profit_price": "11.00"}
        )
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        # 制造一条 child_live 腿（真实链路要下出子单；这里只验证撤销覆盖面）
        async with ctx.scope() as repo:
            legs = await repo.list_triggers_by_account(
                ctx.account_id, statuses=[TriggerStatus.ARMED], limit=100
            )
            assert legs
            await repo.save_trigger(replace(legs[0], status=TriggerStatus.CHILD_LIVE))
            await repo.commit()

        async with ctx.scope() as repo:
            orders_before = len(await repo.list_orders(ctx.account_id, limit=100))
            outcome = await LiquidateAccountAtMarket(
                repo, ctx.market, note="退赛", dedupe_prefix="test:liquidation"
            ).execute(account_id=ctx.account_id, now=now_cn())
            await repo.commit()
        assert outcome is not None
        assert outcome.cancelled_triggers == 2

        rows = await ctx.triggers()
        assert {t.status for t in rows} == {TriggerStatus.CANCELLED}
        assert {t.expires_reason for t in rows} == {"liquidation"}
        assert {t.reserved_qty for t in rows} == {0}

        # 平仓后不再有 armed 腿，下一轮撮合不会补卖单
        await ctx.matcher.run_once()
        async with ctx.scope() as repo:
            orders_after = len(await repo.list_orders(ctx.account_id, limit=100))
        assert orders_after == orders_before

        # 重复收口：已 cancelled 不再算 active，幂等返回 0
        async with ctx.scope() as repo:
            again = await LiquidateAccountAtMarket(
                repo, ctx.market, note="退赛", dedupe_prefix="test:liquidation"
            ).execute(account_id=ctx.account_id, now=now_cn())
            await repo.commit()
        assert again is not None
        assert again.cancelled_triggers == 0


# --------------------------------------- 场景 8：行情身份可复盘（2026-12-04 串号）


async def test_trigger_and_fill_record_quote_identity():
    """触发单落库「用的是谁的哪条行情」，成交事件同样带 quote 身份。

    事故里只有 `last_quote_as_of` 且当日无 quote_tick 落库，事后无法复原
    09:24–09:28 喂给引擎的是什么——这条用例钉住三列 + 事件 quote 段。
    """
    async with _ctx() as ctx:
        ctx.market.set("10.00", bid1="9.99", ask1="10.00")
        result = await ctx.buy(protect={"stop_loss_price": "9.50"})
        await _fill_buy(ctx, result=result)
        await _roll_t1(ctx)

        # 行情仍在 10.00：本轮只观察，不触发——观察点也要记身份
        await ctx.matcher.run_once()
        observed = (await ctx.triggers())[0]
        assert observed.status is TriggerStatus.ARMED
        assert observed.last_quote_code == CODE
        assert observed.last_quote_source == "eastmoney"
        assert observed.last_quote_prev_close == Decimal("10.00")
        assert observed.last_quote_as_of is not None

        # 跌破止损：认领时同样记下「按哪条行情下的子单」
        ctx.market.set("9.49", bid1="9.49", ask1="9.50")
        await ctx.matcher.run_once()
        fired = (await ctx.triggers())[0]
        assert fired.status is TriggerStatus.FILLED
        assert fired.last_quote_code == CODE
        assert fired.last_quote_source == "eastmoney"
        assert fired.last_quote_prev_close == Decimal("10.00")

        async with ctx.factory() as session:
            payload = (
                await session.execute(
                    text(
                        "select payload from event where type = 'trading.order_filled' "
                        "and payload->>'account_id' = :aid order by id asc limit 1"
                    ),
                    {"aid": str(ctx.account_id)},
                )
            ).scalar_one()
        assert payload["quote"]["code"] == CODE
        assert payload["quote"]["source"] == "eastmoney"
