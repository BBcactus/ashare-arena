"""执行链仓储骨架（PR-2）：触发单 / 拒单回执的落库与按索引查询。

本片仓储只做读写映射，不做状态机（触发、认领、reserved_qty 重算在 PR-3）。所以这里
验的是「建得进、按 account/code/oco/child/parent 查得出、JSONB 原样回来、状态字段能改」，
不验触发语义。用临时账户 + 真 `SqlTradingRepository`，结束时把本用例写的行删干净。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.shared.kernel.trading_rules import Side
from app.trading.domain.rejections import OrderRejection, RejectionScope
from app.trading.domain.trigger import OcoRole, OrderTrigger, TriggerKind, TriggerStatus
from app.trading.infrastructure.sql_repository import SqlTradingRepository

pytestmark = pytest.mark.asyncio(loop_scope="session")


@asynccontextmanager
async def _temp_account() -> AsyncIterator[tuple[uuid.UUID, SqlTradingRepository]]:
    """自建 engine，不复用进程内单例。

    全量套件里前面的用例会在 function 级事件循环上用掉单例 engine，池里可能留下
    已关闭循环的连接，后来的 session 级用例取到就报 `Event loop is closed`（
    `test_equity_daily.py` 已有同款历史 skip）。本用例自建自 dispose，互不污染。
    """
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with session_factory() as session:
            await session.execute(text("select 1 from capital_account limit 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        await engine.dispose()
        pytest.skip(f"执行链仓储用例需要真库：{exc}")

    try:
        async with session_factory() as session:
            account_id = (
                await session.execute(
                    text(
                        "insert into capital_account (principal_id, name, cash) "
                        "values (:pid, :name, 100000.00) returning id"
                    ),
                    {"pid": uuid.uuid4(), "name": f"pr2-exec-{uuid.uuid4().hex[:8]}"},
                )
            ).scalar_one()
            await session.commit()
            try:
                yield account_id, SqlTradingRepository(session)
            finally:
                await session.rollback()
                # 触发单对 capital_account 有 FK，先删子行再删账户。
                await session.execute(text("delete from oms_roll where account_id = :aid"), {"aid": account_id})
                await session.execute(
                    text("delete from oms_order_trigger where account_id = :aid"),
                    {"aid": account_id},
                )
                await session.execute(
                    text("delete from oms_order_reject where account_id = :aid"),
                    {"aid": account_id},
                )
                await session.execute(
                    text("delete from capital_account where id = :aid"),
                    {"aid": account_id},
                )
                await session.commit()
    finally:
        await engine.dispose()


def _trigger(
    account_id: uuid.UUID,
    *,
    code: str = "600000",
    kind: TriggerKind = TriggerKind.STOP_LOSS,
    status: TriggerStatus = TriggerStatus.ARMED,
    oco_group: uuid.UUID | None = None,
    oco_role: OcoRole | None = None,
    parent_order_id: int | None = None,
    child_order_id: int | None = None,
) -> OrderTrigger:
    return OrderTrigger(
        account_id=account_id,
        agent_id=uuid.uuid4(),
        code=code,
        side=Side.SELL,
        kind=kind,
        status=status,
        qty=1000,
        trigger_spec={"field": "price", "op": "lte", "value": "8.00"},
        action_spec={"type": "order", "price": "market", "qty": 1000},
        oco_group=oco_group,
        oco_role=oco_role,
        parent_order_id=parent_order_id,
        child_order_id=child_order_id,
        last_observed_price=Decimal("8.880"),
        last_seal_volume=123_400,
        reason="保护持仓",
        trace_id="trace-pr2-repo",
    )


async def test_trigger_create_and_query() -> None:
    group = uuid.uuid4()
    async with _temp_account() as (account_id, repo):
        stop = await repo.add_trigger(
            _trigger(account_id, oco_group=group, oco_role=OcoRole.STOP)
        )
        profit = await repo.add_trigger(
            _trigger(
                account_id,
                kind=TriggerKind.OCO_PROFIT,
                oco_group=group,
                oco_role=OcoRole.PROFIT,
            )
        )
        conditional = await repo.add_trigger(
            _trigger(
                account_id,
                kind=TriggerKind.CONDITIONAL,
                status=TriggerStatus.PENDING_FILL,
                parent_order_id=9001,
                child_order_id=9002,
            )
        )
        await repo.commit()

        assert stop.id is not None and stop.created_at is not None
        loaded = await repo.get_trigger(stop.id)
        assert loaded is not None
        assert loaded.trigger_spec == {
            "field": "price",
            "op": "lte",
            "value": "8.00",
        }
        assert loaded.action_spec["price"] == "market"
        assert loaded.oco_role is OcoRole.STOP
        assert loaded.status is TriggerStatus.ARMED
        assert loaded.last_observed_price == Decimal("8.880")

        armed = await repo.list_triggers_by_account(
            account_id, statuses=[TriggerStatus.ARMED]
        )
        assert [trigger.id for trigger in armed] == [profit.id, stop.id]

        by_code = await repo.list_triggers_by_code("600000")
        assert {trigger.id for trigger in by_code} == {
            stop.id,
            profit.id,
            conditional.id,
        }

        pair = await repo.list_triggers_by_oco_group(group)
        assert [trigger.id for trigger in pair] == [stop.id, profit.id]

        child = await repo.get_trigger_by_child_order(9002)
        assert child is not None and child.id == conditional.id
        parents = await repo.list_triggers_by_parent_order(9001)
        assert [trigger.id for trigger in parents] == [conditional.id]

        await repo.update_trigger_status(stop.id, TriggerStatus.CANCELLED)
        await repo.commit()
        updated = await repo.get_trigger(stop.id)
        assert updated is not None and updated.status is TriggerStatus.CANCELLED

        with pytest.raises(LookupError):
            await repo.update_trigger_status(10**9, TriggerStatus.CANCELLED)


async def test_rejection_append_and_query() -> None:
    async with _temp_account() as (account_id, repo):
        first = await repo.add_rejection(
            OrderRejection(
                account_id=account_id,
                agent_id=uuid.uuid4(),
                code="600000",
                side=Side.BUY,
                price=Decimal("10.010"),
                qty=500,
                reason_code="price_band",
                scope=RejectionScope.MARKET,
                message="价格超出价格笼子",
                price_band={
                    "lower": "9.800",
                    "upper": "10.200",
                    "ref": "10.000",
                },
                counters=[{"code": "price_band", "attempts": 2}],
                facts={"limit_up": "10.500", "limit_down": "8.600"},
                resume="next_tick",
                session_access="held",
                session_id="sess-1",
                trace_id="trace-pr2-reject-1",
            )
        )
        second = await repo.add_rejection(
            OrderRejection(
                account_id=account_id,
                code="000001",
                side=Side.SELL,
                price=Decimal("11.500"),
                qty=100,
                reason_code="t1_locked",
                scope=RejectionScope.PLATFORM,
                message="T+1 当日买入不可卖",
                trace_id="trace-pr2-reject-2",
            )
        )
        await repo.commit()

        rows = await repo.list_rejections(account_id)
        assert [row.id for row in rows] == [second.id, first.id]
        loaded = rows[1]
        assert loaded.scope is RejectionScope.MARKET
        assert loaded.price_band == {
            "lower": "9.800",
            "upper": "10.200",
            "ref": "10.000",
        }
        assert loaded.counters == [{"code": "price_band", "attempts": 2}]
        assert loaded.facts == {"limit_up": "10.500", "limit_down": "8.600"}
        assert loaded.resume == "next_tick"
        assert loaded.created_at is not None

        by_code = await repo.list_rejections(account_id, code="000001")
        assert [row.id for row in by_code] == [second.id]

        future = datetime.now(tz=UTC) + timedelta(minutes=5)
        assert await repo.list_rejections(account_id, since=future) == []
