"""停用/软删 agent 的在途委托与保护 trigger 必须停下（PR #344 评审 F4）。

`Authenticate` 挡住新请求后，两条内部链路仍然绕开身份闸：

1. **matcher**：队列里已入队的委托照常逐轮撮合成交——停用成了止损动作，
   却把钱继续花出去；
2. **trigger engine**：`armed` 保护腿照常评估、认领、下子单。

口径与归档账户一致：命中即「不产生成交 / 不生成子单」。委托走
`terminate_order_for_reason`（解冻 → cancelled → 事件），保护腿保持 `armed`
不评估也不写状态（`disabled`/软删都是终态，不会复活；跳过原因进
`TriggerRunSummary.gaps`，没有必要为一条不会再执行的腿反复写 `last_block_reason`）。

真库：账务解冻、行锁与 `FOR UPDATE` 只有真 Postgres 能验。DB 不可用时整文件 skip。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.auction import SettleOpenAuction
from app.trading.application.matching import MatchSummary, OrderMatcher
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.domain.models import (
    Account,
    BookLevel,
    BookView,
    Order,
    Position,
    QuoteView,
)
from app.trading.domain.trigger import OrderTrigger, TriggerKind, TriggerStatus
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    _cleanup_settlements,
    _seed_security,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600900"
NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)


class _FakeMarket:
    """可改价行情桩：价格完全可控，撮合/触发用同一份。"""

    async def quote(self, code: str) -> QuoteView:
        return QuoteView(
            code=code,
            name="长江电力",
            price=Decimal("10.00"),
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=NOW,
            ingested_at=NOW,
            trade_date=NOW.date(),
            source="test",
        )

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        return {code: await self.quote(code) for code in codes}

    async def book(self, code: str) -> BookView:
        return BookView(
            code=code,
            bids=(BookLevel(Decimal("10.00"), 5000),),
            asks=(BookLevel(Decimal("10.00"), 5000),),
            ts=NOW,
            ingested_at=NOW,
            trade_date=NOW.date(),
            source="test",
        )


def _settings() -> Settings:
    return Settings(matcher_force_session=True, protection_enabled=True)


@asynccontextmanager
async def _scope() -> AsyncIterator[SqlTradingRepository]:
    async with session_scope() as session:
        yield SqlTradingRepository(session)


async def _spawn_agent(*, deleted: bool = False) -> tuple[UUID, UUID]:
    """造一个停用（或软删）的 agent；返回 (principal_id, agent_id)。"""
    tag = f"p344f4-{uuid.uuid4().hex[:12]}"
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "status, deleted_at) "
                    "VALUES (:pid, :name, 'trader', :ns, 'disabled', "
                    "CASE WHEN :deleted THEN now() ELSE NULL END) RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "deleted": deleted,
                },
            )
        ).scalar_one()
    return principal_id, agent_id


async def _cleanup_agents(rows: list[tuple[UUID, UUID]]) -> None:
    async with session_scope() as session:
        for principal_id, agent_id in rows:
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
            )


async def _seed_account(*, agent_id: UUID, side: Side) -> tuple[UUID, int]:
    """账户 + 持仓 + 一张挂单；买单冻资金、卖单冻持仓（与真实下单同形）。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.add_account(
            Account(
                id=None,
                principal_id=uuid.uuid4(),
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("100000.00"),
                frozen_cash=Decimal("0.00"),
            )
        )
        assert account.id is not None
        await repo.save_position(
            Position(
                account_id=account.id,
                code=CODE,
                qty_total=1000,
                qty_available=1000,
                frozen_qty=1000,
                cost_price=Decimal("9.0000"),
                last_price=Decimal("10.0000"),
            )
        )
        order = await repo.add_order(
            Order(
                account_id=account.id,
                code=CODE,
                side=side,
                price=Decimal("10.00"),
                qty=1000,
                submitted_at=NOW,
                agent_id=agent_id,
            )
        )
        assert order.id is not None
        return account.id, order.id


async def _cleanup_account(account_id: UUID) -> None:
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
                "delete from audit_log where subject_type = 'account' "
                "and subject_id = :sid"
            ),
            {"sid": str(account_id)},
        )
        await session.execute(
            text(
                "delete from event where subject_type in ('account', 'order') "
                "and payload->>'account_id' = :sid"
            ),
            {"sid": str(account_id)},
        )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )


async def _order_row(order_id: int) -> tuple[str, str]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("select status, coalesce(reason, '') from oms_order where id = :oid"),
                {"oid": order_id},
            )
        ).one()
    return row[0], row[1]


async def _trade_count(account_id: UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("select count(*) from oms_trade where account_id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        )


async def _frozen_qty(account_id: UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "select frozen_qty from oms_position "
                        "where account_id = :aid and code = :code"
                    ),
                    {"aid": account_id, "code": CODE},
                )
            ).scalar_one()
        )


@pytest.mark.parametrize(
    ("deleted", "expected_code"),
    [(False, "agent.disabled"), (True, "agent.deleted")],
)
async def test_matcher_does_not_fill_order_of_disabled_agent(
    deleted: bool, expected_code: str
) -> None:
    """停用/软删后，队列里的原挂单不再成交：解冻 → cancelled → 事件。"""
    principal_id, agent_id = await _spawn_agent(deleted=deleted)
    account_id: UUID | None = None
    try:
        account_id, order_id = await _seed_account(agent_id=agent_id, side=Side.SELL)
        matcher = OrderMatcher(_scope, _FakeMarket(), _settings())
        summary = MatchSummary()

        await matcher._apply(
            order=Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("10.00"),
                qty=1000,
                id=order_id,
                submitted_at=NOW,
            ),
            quote=await _FakeMarket().quote(CODE),
            book=await _FakeMarket().book(CODE),
            now=NOW,
            summary=summary,
        )

        status, reason = await _order_row(order_id)
        assert status == "cancelled", status
        assert "停用" in reason or "删除" in reason, reason
        assert await _trade_count(account_id) == 0
        assert await _frozen_qty(account_id) == 0
        assert f"{CODE}:{expected_code}" in summary.skipped, summary.skipped
    finally:
        if account_id is not None:
            await _cleanup_account(account_id)
        await _cleanup_agents([(principal_id, agent_id)])


async def test_matcher_still_fills_paused_agent_order() -> None:
    """对照组：`paused` 只停唤醒，在途委托照常撮合。"""
    principal_id, agent_id = await _spawn_agent(deleted=False)
    account_id: UUID | None = None
    try:
        async with session_scope() as session:
            await session.execute(
                text("update agent set status = 'paused' where id = :aid"),
                {"aid": agent_id},
            )
        account_id, order_id = await _seed_account(agent_id=agent_id, side=Side.SELL)
        matcher = OrderMatcher(_scope, _FakeMarket(), _settings())

        await matcher._apply(
            order=Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("10.00"),
                qty=1000,
                id=order_id,
                submitted_at=NOW,
            ),
            quote=await _FakeMarket().quote(CODE),
            book=await _FakeMarket().book(CODE),
            now=NOW,
            summary=MatchSummary(),
        )

        status, _reason = await _order_row(order_id)
        assert status == "filled", status
        assert await _trade_count(account_id) == 1
    finally:
        if account_id is not None:
            await _cleanup_account(account_id)
        await _cleanup_agents([(principal_id, agent_id)])


async def _seed_trigger(agent_id: UUID) -> tuple[UUID, int]:
    """账户 + 可卖持仓 + 一条 ARMED 止损腿（条件必然满足）。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.add_account(
            Account(
                id=None,
                principal_id=uuid.uuid4(),
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("100000.00"),
            )
        )
        assert account.id is not None
        await repo.save_position(
            Position(
                account_id=account.id,
                code=CODE,
                qty_total=1000,
                qty_available=1000,
                frozen_qty=1000,
                cost_price=Decimal("9.0000"),
                last_price=Decimal("10.0000"),
            )
        )
        trigger = await repo.add_trigger(
            OrderTrigger(
                account_id=account.id,
                code=CODE,
                side=Side.SELL,
                kind=TriggerKind.STOP_LOSS,
                status=TriggerStatus.ARMED,
                qty=1000,
                reserved_qty=1000,
                trigger_spec={"field": "price", "op": "lte", "value": "10.50"},
                action_spec={"type": "order", "price": "market", "qty": 1000},
                agent_id=agent_id,
                armed_at=NOW,
            )
        )
        assert trigger.id is not None
        return account.id, trigger.id


async def _trigger_state(trigger_id: int) -> tuple[str, int | None]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, child_order_id from oms_order_trigger "
                    "where id = :tid"
                ),
                {"tid": trigger_id},
            )
        ).one()
    return row[0], row[1]


async def test_armed_trigger_does_not_fire_for_disabled_agent() -> None:
    """停用 agent 的 ARMED 保护腿不评估、不认领、不生成子单。"""
    principal_id, agent_id = await _spawn_agent()
    account_id: UUID | None = None
    try:
        account_id, trigger_id = await _seed_trigger(agent_id)
        engine = TriggerEngine(_scope, _FakeMarket(), _settings())

        summary = await engine.run_once(NOW)

        status, child_order_id = await _trigger_state(trigger_id)
        assert status == "armed", status
        assert child_order_id is None
        assert summary.fired == 0, summary.as_dict()
        assert summary.blocked >= 1, summary.as_dict()
        assert any("agent.disabled" in gap for gap in summary.gaps), summary.gaps
        async with session_scope() as session:
            orders = int(
                (
                    await session.execute(
                        text("select count(*) from oms_order where account_id = :aid"),
                        {"aid": account_id},
                    )
                ).scalar_one()
            )
        assert orders == 0
    finally:
        if account_id is not None:
            await _cleanup_account(account_id)
        await _cleanup_agents([(principal_id, agent_id)])

# ---------------------------------------------------------------- 09:25 竞价结算

AUCTION_DAY = date(2010, 11, 18)
AUCTION_PLACE_NOW = datetime(2010, 11, 18, 9, 16, 0, tzinfo=CN_TZ)
AUCTION_QUOTE_AS_OF = datetime(2010, 11, 18, 9, 24, 30, tzinfo=CN_TZ)
AUCTION_SETTLE_NOW = datetime(2010, 11, 18, 9, 25, 10, tzinfo=CN_TZ)


class _AuctionMarket(_FakeMarket):
    """竞价结算用：`auction_quote` 回同一份行情（价位 10.00，买单限价 10.00 可成交）。"""

    async def quote(self, code: str) -> QuoteView:
        return QuoteView(
            code=code,
            name="长江电力",
            price=Decimal("10.00"),
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=AUCTION_QUOTE_AS_OF,
            ingested_at=AUCTION_QUOTE_AS_OF,
            trade_date=AUCTION_DAY,
            source="test",
        )

    async def auction_quote(self, code: str) -> QuoteView:
        return await self.quote(code)

    async def book(self, code: str) -> BookView:
        book = await super().book(code)
        return BookView(
            code=book.code,
            bids=book.bids,
            asks=book.asks,
            ts=AUCTION_QUOTE_AS_OF,
            ingested_at=AUCTION_QUOTE_AS_OF,
            trade_date=AUCTION_DAY,
            source=book.source,
        )


async def _seed_auction_order(agent_id: UUID) -> tuple[UUID, int]:
    """竞价池里一张买单：账户冻 1000 元，委托 `auction_pending=True`。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account = await repo.add_account(
            Account(
                id=None,
                principal_id=uuid.uuid4(),
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("99000.00"),
                frozen_cash=Decimal("1000.00"),
            )
        )
        assert account.id is not None
        order = await repo.add_order(
            Order(
                account_id=account.id,
                code=CODE,
                side=Side.BUY,
                price=Decimal("10.00"),
                qty=100,
                submitted_at=AUCTION_PLACE_NOW,
                agent_id=agent_id,
                auction_pending=True,
            )
        )
        assert order.id is not None
        return account.id, order.id


async def test_auction_settlement_does_not_fill_disabled_agent_order() -> None:
    """停用 agent 的竞价单不在 09:25 成交：解冻 → cancelled，无 trade。"""
    principal_id, agent_id = await _spawn_agent()
    account_id: UUID | None = None
    security_inserted = await _seed_security(CODE)
    try:
        account_id, order_id = await _seed_auction_order(agent_id)
        async with session_scope() as session:
            summary = await SettleOpenAuction(
                SqlTradingRepository(session), _AuctionMarket(), _settings()
            ).execute(now=AUCTION_SETTLE_NOW)

        assert summary.filled_orders == 0, summary
        status, reason = await _order_row(order_id)
        assert status == "cancelled", status
        assert "停用" in reason, reason
        assert await _trade_count(account_id) == 0
        async with session_scope() as session:
            frozen_cash = (
                await session.execute(
                    text("select frozen_cash from capital_account where id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert frozen_cash == Decimal("0.00"), frozen_cash
    finally:
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        if account_id is not None:
            await _cleanup_account(account_id)
        await _cleanup_agents([(principal_id, agent_id)])
        if security_inserted:
            async with session_scope() as session:
                await session.execute(
                    text("DELETE FROM securities WHERE code = :code"), {"code": CODE}
                )
