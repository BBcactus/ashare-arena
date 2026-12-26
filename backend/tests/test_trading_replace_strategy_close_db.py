"""真库回归（A1 第 3 轮 P2 / 第 4 轮 P2-B）：零剩余改单收口与策略版本闸。

`replace_order` 的 F4 口径（A1 第 1 轮）：`new_remaining == 0`（改量到已成交量）
= 「只取消剩余敞口」的收口动作，不产生新增买入，跳过 `_buy_risk_gates` 直接按
FILLED 收口。合并上游 #473 后，`replace_order` 在状态机之前无条件调
`_authorize_strategy`，而 `SqlStrategyExecutionGuard.authorize_order` 对 BUY 且
版本非 active（paused/retired/账户开关）直接 `Conflict(strategy.version_inactive)`
——零剩余收口被策略闸拦死，F4 的路径失效，用户被迫改走撤单，改单语义自相矛盾。

修复口径：`new_remaining == 0` 跳过**只针对新增买入敞口**的策略闸、归属三列随单
透传；`new_remaining > 0` 仍完整过版本闸（fail-closed 不变）。

必须真库：守卫读 `strategy_rule_version` 行状态、冻结与终态落库都是真实链路。
"""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.strategy.infrastructure.models import (
    StrategyRuleRow,
    StrategyRuleVersionRow,
)
from app.strategy.infrastructure.strategy_execution_guard import (
    SqlStrategyExecutionGuard,
)
from app.trading.application.orders import (
    PlaceOrderCommand,
    ReplaceOrderCommand,
    place_order,
    replace_order,
)
from app.trading.domain.models import buy_frozen_remaining
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    CODE,
    NOW,
    _cleanup,
    _seed_account,
    _seed_security,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _seed_paused_strategy(account_id, principal_id) -> tuple[int, int, int]:
    """造 (agent_id, rule_id, version_id)：先 active 便于挂单，返回后由用例翻 paused。"""
    tag = uuid.uuid4().hex[:8]
    async with session_scope() as session:
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, 'trader', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": f"a1p2-{tag}", "ns": f"agent.a1p2-{tag}"},
            )
        ).scalar_one()
        rule = StrategyRuleRow(
            rule_key=f"a1p2{tag}",
            name="A1 第 3 轮 P2 用例规则",
            account_id=account_id,
            agent_id=agent_id,
            user_id=principal_id,
            created_by_type="owner",
            created_by_actor_id=f"user:{principal_id}",
            current_version=1,
            status="active",
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(rule)
        await session.flush()
        version = StrategyRuleVersionRow(
            rule_id=rule.id,
            version=1,
            status="active",
            spec={},
            spec_hash="a" * 64,
            trial_budget_id=None,
            playbook_key=None,
            playbook_version=None,
            validated_at=NOW,
            activated_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(version)
        await session.commit()
        return agent_id, int(rule.id), int(version.id)


async def _drop_strategy_rows(agent_id: int, rule_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from strategy_rule_version where rule_id=:rid"), {"rid": rule_id}
        )
        await session.execute(text("delete from strategy_rule where id=:rid"), {"rid": rule_id})
        await session.execute(text("delete from agent where id=:aid"), {"aid": agent_id})
        await session.commit()


async def _pause_version(version_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("update strategy_rule_version set status='paused' where id=:vid"),
            {"vid": version_id},
        )
        await session.commit()


async def _account_state(account_id) -> tuple[Decimal, Decimal]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("select cash, frozen_cash from capital_account where id=:aid"),
                {"aid": account_id},
            )
        ).one()
    return Decimal(str(row[0])), Decimal(str(row[1]))


async def _order_row(order_id: int) -> dict:
    async with session_scope() as session:
        return dict(
            (
                await session.execute(
                    text(
                        "select status, qty, filled_qty, price, est_fee, reason,"
                        " strategy_rule_id, strategy_version_id, strategy_signal_id,"
                        " replaced_by_order_id"
                        " from oms_order where id=:oid"
                    ),
                    {"oid": order_id},
                )
            )
            .mappings()
            .one()
        )


async def _place_partial_strategy_buy(
    principal_id, account_id, rule_id, version_id
) -> int:
    """挂 500 股策略买单并把委托行改成部分成交 300 股（冻结留在挂单口径）。"""
    market = FakeMarket(_quote(), _book())
    async with session_scope() as session:
        repo = SqlTradingRepository(
            session, strategy_guard=SqlStrategyExecutionGuard(session)
        )
        placed = await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(
                code=CODE,
                side="buy",
                price=Decimal("10.00"),
                qty=500,
                reason="A1 P2 用例挂单",
                strategy_rule_id=rule_id,
                strategy_version_id=version_id,
                strategy_signal_id=1,
            ),
            principal_id=principal_id,
            now=NOW,
            strategy_guard=SqlStrategyExecutionGuard(session),
        )
        order_id = placed.fact["id"]
        await session.execute(
            text(
                "update oms_order set status='partial', filled_qty=300,"
                " filled_amount=3000.00 where id=:oid"
            ),
            {"oid": order_id},
        )
        await session.commit()
    return order_id


async def test_replace_to_filled_qty_skips_strategy_gate_and_closes_filled() -> None:
    """P2-1 主用例：paused 版本的策略买单，改量到已成交量必须按 FILLED 收口。

    红（修复前）：`replace_order` 抛 `Conflict(strategy.version_inactive)`。
    绿（修复后）：新单 FILLED、策略归属三列透传、剩余敞口冻结全额释放、
    现金不动（零新增敞口）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    agent_id = rule_id = version_id = None
    try:
        agent_id, rule_id, version_id = await _seed_paused_strategy(
            account_id, principal_id
        )
        order_id = await _place_partial_strategy_buy(
            principal_id, account_id, rule_id, version_id
        )
        await _pause_version(version_id)

        cash_before, frozen_before = await _account_state(account_id)
        market = FakeMarket(_quote(), _book())
        async with session_scope() as session:
            repo = SqlTradingRepository(
                session, strategy_guard=SqlStrategyExecutionGuard(session)
            )
            result = await replace_order(
                repo,
                market,
                _settings(),
                ReplaceOrderCommand(
                    order_id=order_id,
                    price=Decimal("10.00"),
                    qty=300,  # == filled_qty：零剩余收口
                    reason="A1 P2 零剩余收口",
                ),
                principal_id=principal_id,
                now=NOW,
                strategy_guard=SqlStrategyExecutionGuard(session),
            )
        assert result.fact["status"] == "filled", result.fact
        new_id = result.fact["new_order_id"]
        old = await _order_row(order_id)
        new = await _order_row(new_id)
        assert old["status"] == "cancelled" and old["replaced_by_order_id"] == new_id
        assert new["status"] == "filled"
        assert new["qty"] == 300 and new["filled_qty"] == 300
        # 归属透传：零剩余不重新过闸，但三列随单保留。
        assert (
            new["strategy_rule_id"],
            new["strategy_version_id"],
            new["strategy_signal_id"],
        ) == (rule_id, version_id, 1)

        # 零剩余收口只释放旧单剩余敞口的冻结，不新增任何资金占用。
        expected_release = buy_frozen_remaining(
            price=Decimal(str(old["price"])),
            qty=int(old["qty"]),
            est_fee=Decimal(str(old["est_fee"])),
            filled_qty=300,
        )
        cash_after, frozen_after = await _account_state(account_id)
        assert cash_after == cash_before, "收口不得动用现金"
        assert frozen_after == frozen_before - expected_release, (
            f"剩余敞口冻结应全额释放：before={frozen_before} release={expected_release}"
            f" after={frozen_after}"
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
        if agent_id is not None:
            await _drop_strategy_rows(agent_id, rule_id)


async def test_replace_with_remaining_still_blocked_by_strategy_gate() -> None:
    """P2-1 反例守卫：`new_remaining > 0` 的新增买入仍必须被策略闸 fail-closed。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    agent_id = rule_id = version_id = None
    try:
        agent_id, rule_id, version_id = await _seed_paused_strategy(
            account_id, principal_id
        )
        order_id = await _place_partial_strategy_buy(
            principal_id, account_id, rule_id, version_id
        )
        await _pause_version(version_id)
        cash_before, frozen_before = await _account_state(account_id)

        market = FakeMarket(_quote(), _book())
        async with session_scope() as session:
            repo = SqlTradingRepository(
                session, strategy_guard=SqlStrategyExecutionGuard(session)
            )
            with pytest.raises(Conflict) as exc:
                await replace_order(
                    repo,
                    market,
                    _settings(),
                    ReplaceOrderCommand(
                        order_id=order_id,
                        price=Decimal("10.00"),
                        qty=400,  # 剩余 100 股 = 新增买入敞口
                        reason="A1 P2 反例",
                    ),
                    principal_id=principal_id,
                    now=NOW,
                    strategy_guard=SqlStrategyExecutionGuard(session),
                )
        assert exc.value.code == "strategy.version_inactive"
        old = await _order_row(order_id)
        assert old["status"] == "partial", "拒改后旧单不得动"
        cash_after, frozen_after = await _account_state(account_id)
        assert (cash_after, frozen_after) == (cash_before, frozen_before), (
            "拒改必须零副作用"
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
        if agent_id is not None:
            await _drop_strategy_rows(agent_id, rule_id)


# ------------------------------------------------------------------ 第 4 轮 P2-B


_ATTR_COLUMNS = ("strategy_rule_id", "strategy_version_id", "strategy_signal_id")


async def _null_attribution_column(order_id: int, column: str) -> None:
    """模拟存量/异常数据：归属三列只缺其中若干列（三列都可空，DB 不拦）。"""
    assert column in _ATTR_COLUMNS, column
    async with session_scope() as session:
        await session.execute(
            text(f"update oms_order set {column}=NULL where id=:oid"), {"oid": order_id}
        )
        await session.commit()


async def test_replace_to_filled_qty_rejects_partial_strategy_attribution() -> None:
    """P2-B：零剩余旁路必须保留「归属三列全空或全齐」的完整性闸。

    红（修复前 `2b3837b3`）：旁路把三列原样复制给新单，只缺 `strategy_version_id`
    的行照样收口成功，脏归属继续往下传（`oms_order` 三列都可空、迁移也没加约束，
    `sql_repository` 直接映射，没有完整性校验）。
    绿（修复后）：按 `strategy.guard_unavailable` 拒（与 `_authorize_strategy`
    同码同口径），且零副作用——旧单仍是 partial、资金不动。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    agent_id = rule_id = version_id = None
    try:
        agent_id, rule_id, version_id = await _seed_paused_strategy(account_id, principal_id)
        order_id = await _place_partial_strategy_buy(
            principal_id, account_id, rule_id, version_id
        )
        await _null_attribution_column(order_id, "strategy_version_id")
        await _pause_version(version_id)
        cash_before, frozen_before = await _account_state(account_id)

        market = FakeMarket(_quote(), _book())
        async with session_scope() as session:
            repo = SqlTradingRepository(
                session, strategy_guard=SqlStrategyExecutionGuard(session)
            )
            with pytest.raises(InvalidArgument) as exc:
                await replace_order(
                    repo,
                    market,
                    _settings(),
                    ReplaceOrderCommand(
                        order_id=order_id,
                        price=Decimal("10.00"),
                        qty=300,  # == filled_qty：零剩余收口
                        reason="A1 第 4 轮 P2-B",
                    ),
                    principal_id=principal_id,
                    now=NOW,
                    strategy_guard=SqlStrategyExecutionGuard(session),
                )
        assert exc.value.code == "strategy.guard_unavailable", exc.value.code
        old = await _order_row(order_id)
        assert old["status"] == "partial", "拒改后旧单不得动"
        cash_after, frozen_after = await _account_state(account_id)
        assert (cash_after, frozen_after) == (cash_before, frozen_before), "拒改必须零副作用"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
        if agent_id is not None:
            await _drop_strategy_rows(agent_id, rule_id)


async def test_replace_to_filled_qty_passes_for_orders_without_attribution() -> None:
    """P2-B 边界：三列**全空**（存量/手工单）是合法形态，旁路必须照常放行。

    完整性闸只拦「只缺若干列」，不能把无归因单的收口也一起拒掉——否则收口路径
    对历史单直接不可用。本用例修复前后都应绿（回归守卫）。
    """
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        market = FakeMarket(_quote(), _book())
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            placed = await place_order(
                repo,
                market,
                _settings(),
                PlaceOrderCommand(
                    code=CODE,
                    side="buy",
                    price=Decimal("10.00"),
                    qty=500,
                    reason="A1 第 4 轮 P2-B 手工单",
                ),
                principal_id=principal_id,
                now=NOW,
            )
            order_id = placed.fact["id"]
            await session.execute(
                text(
                    "update oms_order set status='partial', filled_qty=300,"
                    " filled_amount=3000.00 where id=:oid"
                ),
                {"oid": order_id},
            )
            await session.commit()
        old = await _order_row(order_id)
        assert [old[c] for c in _ATTR_COLUMNS] == [None, None, None], (
            f"手工单归属三列应全空，实得 {old}"
        )

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            result = await replace_order(
                repo,
                FakeMarket(_quote(), _book()),
                _settings(),
                ReplaceOrderCommand(
                    order_id=order_id,
                    price=Decimal("10.00"),
                    qty=300,
                    reason="A1 第 4 轮 P2-B 零剩余收口",
                ),
                principal_id=principal_id,
                now=NOW,
            )
        assert result.fact["status"] == "filled", result.fact
        new = await _order_row(result.fact["new_order_id"])
        assert [new[c] for c in _ATTR_COLUMNS] == [None, None, None], (
            f"无归因单收口后仍应三列全空，实得 {new}"
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
