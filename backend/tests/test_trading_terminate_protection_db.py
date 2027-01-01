"""真库回归（A1 评审 F3）：停用/软删作废委托必须收口保护腿并留审计。

基线缺陷：`terminate_order_for_reason`（matcher `_apply` 与 09:25 竞价结算共用的
「残留委托作废」入口）只做 解冻 → cancelled → 事件：

- 在途父买单带 `pending_fill` 保护腿时，父单 cancelled 但腿永远挂着已终态的
  parent（`TriggerEngine` 只扫 armed，不会自愈）；
- 被作废的是保护子单（`child_live`）时，本腿与 OCO 兄弟腿都可能成孤儿
  （兄弟停在 `paused`）；
- 系统作废没有任何 append-only 审计行（违反 CLAUDE.md 铁律 6 与
  `docs/observability.md`「写操作可审计」）。

修复口径：在同一账户 advisory + 行锁事务内（不引入新锁序）走既有钩子——
买单 `on_parent_terminal`（作废 pending_fill，已 armed 不动）、子卖单
`on_child_terminal`（回 armed/终结 + resume 兄弟腿），并补一条
`actor_type=system` 的 cancel_order 审计（detail 带停用/软删来源）。

时序经 matcher 真实入口（`_apply`）触发，注入点是身份表里的 agent 状态本身。
**必须真库**：advisory/行锁、审计与事件的同事务落库按 `docs/testing.md` 走真库。
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.shared.kernel.trading_rules import Side
from app.trading.application.matching import MatchSummary, OrderMatcher
from app.trading.domain.models import Account, Order, Position
from app.trading.domain.trigger import (
    OcoRole,
    OrderTrigger,
    TriggerKind,
    TriggerStatus,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_agent_disabled_db import (
    CODE,
    NOW,
    _cleanup_account,
    _cleanup_agents,
    _FakeMarket,
    _order_row,
    _settings,
    _spawn_agent,
)
from tests.test_trading_order_atomicity_db import _seed_security

pytestmark = pytest.mark.asyncio(loop_scope="session")


@asynccontextmanager
async def _scope():
    async with session_scope() as session:
        yield SqlTradingRepository(session)


async def _seed_account(*, cash: str, frozen: str) -> uuid.UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=uuid.uuid4(),
                initial_capital=Decimal("100000.00"),
                cash=Decimal(cash),
                withdrawable_cash=Decimal("97989.98"),
                frozen_cash=Decimal(frozen),
            )
        )
        assert account.id is not None
        return account.id


async def _trigger_row(trigger_id: int) -> dict:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, expires_reason, parent_order_id,"
                    " child_order_id, child_idempotency_key, retry_count"
                    " from oms_order_trigger where id = :tid"
                ),
                {"tid": trigger_id},
            )
        ).one()
    return {
        "status": row[0],
        "expires_reason": row[1],
        "parent_order_id": row[2],
        "child_order_id": row[3],
        "child_idempotency_key": row[4],
        "retry_count": row[5],
    }


async def _system_cancel_audit(order_id: int) -> dict | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select actor_type, action, result, detail"
                    " from audit_log"
                    " where subject_type = 'order' and subject_id = :sid"
                    " and detail->>'trigger' = 'auto_terminate'"
                    " order by id desc limit 1"
                ),
                {"sid": str(order_id)},
            )
        ).one_or_none()
    if row is None:
        return None
    return {
        "actor_type": row[0],
        "action": row[1],
        "result": row[2],
        "detail": dict(row[3] or {}),
    }


async def _cleanup_order_audits(order_ids: list[int]) -> None:
    async with session_scope() as session:
        for order_id in order_ids:
            await session.execute(
                text(
                    "delete from audit_log"
                    " where subject_type = 'order' and subject_id = :sid"
                ),
                {"sid": str(order_id)},
            )


async def _run_matcher_apply(
    order_id: int, *, side: Side, account_id: uuid.UUID
) -> None:
    """走 matcher 的真实入口（advisory → 行锁 → agent 闸 → terminate）。"""
    market = _FakeMarket()
    matcher = OrderMatcher(_scope, market, _settings())
    await matcher._apply(
        order=Order(
            account_id=account_id,
            code=CODE,
            side=side,
            price=Decimal("10.00"),
            qty=100,
            id=order_id,
            submitted_at=NOW,
        ),
        quote=await market.quote(CODE),
        book=await market.book(CODE),
        now=NOW,
        summary=MatchSummary(),
    )


async def test_disabled_agent_buy_terminate_cancels_pending_fill_leg_and_audits() -> None:
    """F3①：父买单带 pending_fill 被停用作废 → 腿作废、armed 腿不动、有系统审计。

    红→绿：基线只作废委托——`pending_fill` 腿继续挂着已 cancelled 的 parent
    （孤儿形态，本用例在 `status == "cancelled"` 断言处红），且 `audit_log` 查不到
    作废行（基线在 `audit is not None` 处红）。
    """
    principal_id, agent_id = await _spawn_agent(deleted=False)
    security_inserted = await _seed_security(CODE)
    # est_fee 未预置（直接 seed 的单），`frozen_remaining()` = 限价×数量 = 1000.00
    account_id = await _seed_account(cash="98994.99", frozen="1000.00")
    order_id: int | None = None
    pending_id: int | None = None
    armed_id: int | None = None
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            order = await repo.add_order(
                Order(
                    account_id=account_id,
                    code=CODE,
                    side=Side.BUY,
                    price=Decimal("10.00"),
                    qty=100,
                    submitted_at=NOW,
                    agent_id=agent_id,
                )
            )
            assert order.id is not None
            order_id = order.id
            pending = await repo.add_trigger(
                OrderTrigger(
                    account_id=account_id,
                    agent_id=agent_id,
                    code=CODE,
                    side=Side.SELL,
                    kind=TriggerKind.STOP_LOSS,
                    status=TriggerStatus.PENDING_FILL,
                    qty=100,
                    trigger_spec={"type": "price", "op": "lte", "value": "9.00"},
                    action_spec={"type": "far_limit"},
                    parent_order_id=order_id,
                )
            )
            armed = await repo.add_trigger(
                OrderTrigger(
                    account_id=account_id,
                    agent_id=agent_id,
                    code=CODE,
                    side=Side.SELL,
                    kind=TriggerKind.TAKE_PROFIT,
                    status=TriggerStatus.ARMED,
                    qty=100,
                    reserved_qty=100,
                    trigger_spec={"type": "price", "op": "gte", "value": "12.00"},
                    action_spec={"type": "far_limit"},
                    parent_order_id=order_id,
                )
            )
            assert pending.id is not None and armed.id is not None
            pending_id, armed_id = pending.id, armed.id

        await _run_matcher_apply(order_id, side=Side.BUY, account_id=account_id)

        status, reason = await _order_row(order_id)
        assert status == "cancelled", status
        assert "停用" in reason, reason
        pending_row = await _trigger_row(pending_id)
        assert pending_row["status"] == "cancelled", (
            f"pending_fill 腿未随父单作废收口：{pending_row}"
        )
        assert pending_row["expires_reason"] == "agent.disabled", pending_row
        # 既有语义保持：已 armed 的腿不因父单作废被取消（撤单路径同口径）。
        assert (await _trigger_row(armed_id))["status"] == "armed"
        async with session_scope() as session:
            frozen_cash = (
                await session.execute(
                    text(
                        "select frozen_cash from capital_account where id = :aid"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert frozen_cash == Decimal("0.00"), "作废必须解冻买方的冻结资金"
        audit = await _system_cancel_audit(order_id)
        assert audit is not None, "系统作废必须有 append-only 审计行"
        assert audit["actor_type"] == "system", audit
        assert audit["action"] == "cancel_order", audit
        assert audit["result"] == "success", audit
        detail = audit["detail"]
        assert detail.get("skip_code") == "agent.disabled", detail
        assert "停用" in detail.get("reason", ""), detail
        assert detail.get("account_id") == str(account_id), detail
        assert detail.get("code") == CODE, detail
    finally:
        if order_id is not None:
            await _cleanup_order_audits([order_id])
        await _cleanup_account(account_id)
        await _cleanup_agents([(principal_id, agent_id)])
        if security_inserted:
            async with session_scope() as session:
                await session.execute(
                    text("delete from securities where code = :code"), {"code": CODE}
                )


async def test_disabled_agent_child_live_leg_terminate_closes_group_and_audits() -> None:
    """F3②：被作废的是 child_live 保护子单 → 本腿收口不挂死子单、OCO 兄弟腿回 armed。

    形态：止损腿 child_live（子卖单冻 100 股、带 F2 的 child_idempotency_key）+
    止盈兄弟腿 paused。软删后 matcher 作废子单：`on_child_terminal` 把本腿回
    armed（持仓仍在，retry_count+1，并按 F2 新口径清掉幂等键——死子单的键不得再
    被复用），`resume_siblings` 放兄弟回 armed；基线两腿都不动（孤儿形态），
    本用例在腿状态断言处红，随后在审计断言处再红一次。
    """
    principal_id, agent_id = await _spawn_agent(deleted=True)
    security_inserted = await _seed_security(CODE)
    group = uuid.uuid4()
    account_id = await _seed_account(cash="100000.00", frozen="0.00")
    child_order_id: int | None = None
    stop_id: int | None = None
    profit_id: int | None = None
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            await repo.save_position(
                Position(
                    account_id=account_id,
                    code=CODE,
                    qty_total=200,
                    qty_available=200,
                    frozen_qty=100,
                    cost_price=Decimal("9.0000"),
                    last_price=Decimal("10.0000"),
                )
            )
            stop = await repo.add_trigger(
                OrderTrigger(
                    account_id=account_id,
                    agent_id=agent_id,
                    code=CODE,
                    side=Side.SELL,
                    kind=TriggerKind.OCO_STOP,
                    status=TriggerStatus.CHILD_LIVE,
                    qty=100,
                    reserved_qty=100,
                    trigger_spec={"type": "price", "op": "lte", "value": "9.00"},
                    action_spec={"type": "far_limit"},
                    oco_group=group,
                    oco_role=OcoRole.STOP,
                )
            )
            profit = await repo.add_trigger(
                OrderTrigger(
                    account_id=account_id,
                    agent_id=agent_id,
                    code=CODE,
                    side=Side.SELL,
                    kind=TriggerKind.OCO_PROFIT,
                    status=TriggerStatus.PAUSED,
                    qty=100,
                    reserved_qty=100,
                    trigger_spec={"type": "price", "op": "gte", "value": "12.00"},
                    action_spec={"type": "far_limit"},
                    oco_group=group,
                    oco_role=OcoRole.PROFIT,
                )
            )
            assert stop.id is not None and profit.id is not None
            stop_id, profit_id = stop.id, profit.id
            child = await repo.add_order(
                Order(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    price=Decimal("9.00"),
                    qty=100,
                    submitted_at=NOW,
                    agent_id=agent_id,
                    origin="risk_trigger",
                    parent_trigger_id=stop_id,
                )
            )
            assert child.id is not None
            child_order_id = child.id
            # 子单已挂到腿上的等价形态：`_fire` 成功后回写过 child_order_id 与键。
            stop.child_order_id = child_order_id
            stop.child_idempotency_key = f"protect:{stop_id}:1"
            await repo.save_trigger(stop)

        await _run_matcher_apply(
            child_order_id, side=Side.SELL, account_id=account_id
        )

        status, reason = await _order_row(child_order_id)
        assert status == "cancelled", status
        assert "删除" in reason, reason
        stop_row = await _trigger_row(stop_id)
        assert stop_row["status"] == "armed", f"child_live 腿未收口：{stop_row}"
        assert stop_row["child_order_id"] is None, (
            f"腿不得继续挂着已作废的子单：{stop_row}"
        )
        assert stop_row["child_idempotency_key"] is None, (
            "死子单的幂等键必须清掉，下一轮认领要换新键（F2 口径）"
        )
        assert stop_row["retry_count"] == 1, stop_row
        profit_row = await _trigger_row(profit_id)
        assert profit_row["status"] == "armed", f"OCO 兄弟腿停在孤儿态：{profit_row}"
        async with session_scope() as session:
            frozen = (
                await session.execute(
                    text(
                        "select frozen_qty from oms_position"
                        " where account_id = :aid and code = :code"
                    ),
                    {"aid": account_id, "code": CODE},
                )
            ).scalar_one()
        assert frozen == 0, "作废子单必须解冻本单冻住的 100 股"
        audit = await _system_cancel_audit(child_order_id)
        assert audit is not None, "系统作废必须有 append-only 审计行"
        assert audit["actor_type"] == "system", audit
        assert audit["detail"].get("skip_code") == "agent.deleted", audit["detail"]
    finally:
        if child_order_id is not None:
            await _cleanup_order_audits([child_order_id])
        await _cleanup_account(account_id)
        await _cleanup_agents([(principal_id, agent_id)])
        if security_inserted:
            async with session_scope() as session:
                await session.execute(
                    text("delete from securities where code = :code"), {"code": CODE}
                )
