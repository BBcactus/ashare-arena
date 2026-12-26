"""真库回归（A1 第 4 轮 P2-A）：暂停/耗尽的试验预算下，改单不得产生跨单撤单副作用。

缺陷（`2b3837b3` 现场，Codex 第 4 轮评审 P2-A，协调端已核实）：
`replace_order` 在状态机之前无条件调 `_authorize_trial`，而
`SqlTrialBudgetGuard.authorize_order` 对 BUY 且 `budget.status != "active"`
**先** `cancel_open_buy_orders(account_id, trial_budget_id)` **再** 抛 Conflict：

1. 「改量到已成交量」的零剩余收口（`new_remaining == 0`，只取消剩余敞口、零新增
   买入）被暂停/耗尽整笔拒掉，F4 收口路径在试验单上不可用；
2. 更重的另一半：那次撤单只按 `trial_budget_id` 过滤，**同预算账户下其它在途买单
   被一起撤掉**，随后 `orders.py` 的 `except DomainError` 分支把这些撤销连同
   `rejected` 审计一起提交——一个只涉及单条委托的请求产生了跨单副作用。

修复口径（两处）：
- `new_remaining == 0` 的改单走**零敞口旁路**：不进试验闸的暂停/耗尽/限额判定，
  归属三列随单透传（与 `_authorize_strategy` 的零剩余旁路口径一致）；
- `new_remaining > 0` 仍完整过闸（fail-closed 不变），但守卫的撤单范围收窄为
  「只撤本次请求对应的那条单」（`authorize_order` 新增 `current_order`），
  预算整体撤单仍由状态迁移入口负责（手动 pause/retire、`_stop_budget`、
  `expire_if_due`、`allow_buy_settlement`，契约见
  `tests/test_trial_budget_order_flow_db.py` 与 `docs/trial-budget.md` §8）。

必须真库：预算行状态、`cancel_order_locked` 的解冻账务、拒单审计与订单落库都是真实链路。
"""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.strategy.infrastructure.models import TrialBudgetRow
from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard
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

_PLAYBOOK_KEY = "pb_a1_p2a"


async def _seed_budget(account_id, *, status: str = "active") -> int:
    async with session_scope() as session:
        row = TrialBudgetRow(
            account_id=account_id,
            agent_id=uuid.uuid4(),
            playbook_key=_PLAYBOOK_KEY,
            name="A1 第 4 轮 P2-A 试验",
            status=status,
            baseline_equity=Decimal("100000.00"),
            baseline_as_of=NOW,
            created_by_type="user",
            created_by_id="a1-p2a-test",
        )
        session.add(row)
        await session.commit()
        return int(row.id)


async def _set_budget_status(budget_id: int, status: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("update trial_budget set status=:s where id=:bid"),
            {"s": status, "bid": budget_id},
        )
        await session.commit()


async def _drop_budget(budget_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from trial_budget_event where budget_id=:bid"), {"bid": budget_id}
        )
        await session.execute(
            text("delete from trial_budget_trade where budget_id=:bid"), {"bid": budget_id}
        )
        await session.execute(text("delete from trial_budget where id=:bid"), {"bid": budget_id})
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
                        " trial_budget_id, playbook_key, playbook_version,"
                        " replaced_by_order_id"
                        " from oms_order where id=:oid"
                    ),
                    {"oid": order_id},
                )
            )
            .mappings()
            .one()
        )


async def _replace_audit_results(order_id: int) -> list[str]:
    async with session_scope() as session:
        return list(
            (
                await session.execute(
                    text(
                        "select result from audit_log"
                        " where action='replace_order' and subject_id=:sid"
                    ),
                    {"sid": str(order_id)},
                )
            ).scalars()
        )


async def _place_trial_buy(
    principal_id, account_id, budget_id, *, qty: int, tag: str
) -> int:
    """真实链路挂一张归属该试验的买单（预算此刻仍 active）。"""
    market = FakeMarket(_quote(), _book())
    async with session_scope() as session:
        repo = SqlTradingRepository(session, trial_guard=SqlTrialBudgetGuard(session))
        placed = await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(
                code=CODE,
                side="buy",
                price=Decimal("10.00"),
                qty=qty,
                reason=f"A1 P2-A 挂单 {tag}",
                idempotency_key=f"a1-p2a-{tag}-{uuid.uuid4().hex[:8]}",
                trial_budget_id=budget_id,
            ),
            principal_id=principal_id,
            now=NOW,
            trial_guard=SqlTrialBudgetGuard(session),
        )
        order_id = placed.fact["id"]
        await session.commit()
    return order_id


async def _make_partial(order_id: int, filled_qty: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "update oms_order set status='partial',"
                " filled_qty=:fq, filled_amount=:fa"
                " where id=:oid"
            ),
            {"fq": filled_qty, "fa": Decimal("10.00") * filled_qty, "oid": order_id},
        )
        await session.commit()


async def _scenario(budget_status: str) -> dict:
    """挂两张试验买单 → 第一张改成部分成交 → 预算翻成 `budget_status`。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    budget_id = await _seed_budget(account_id)
    target = await _place_trial_buy(principal_id, account_id, budget_id, qty=500, tag="tgt")
    sibling = await _place_trial_buy(principal_id, account_id, budget_id, qty=200, tag="sib")
    await _make_partial(target, 300)
    await _set_budget_status(budget_id, budget_status)
    return {
        "principal_id": principal_id,
        "account_id": account_id,
        "security_inserted": security_inserted,
        "budget_id": budget_id,
        "target": target,
        "sibling": sibling,
    }


async def _teardown(scenario: dict) -> None:
    await _cleanup(
        scenario["account_id"],
        scenario["principal_id"],
        security_inserted=scenario["security_inserted"],
    )
    async with session_scope() as session:
        await session.execute(
            text("delete from audit_log where subject_id = any(:sids)"),
            {"sids": [str(scenario["target"]), str(scenario["sibling"])]},
        )
        await session.commit()
    await _drop_budget(scenario["budget_id"])


@pytest.mark.parametrize("budget_status", ["paused", "exhausted"])
async def test_replace_to_filled_qty_bypasses_trial_gate_and_spares_siblings(
    budget_status: str,
) -> None:
    """P2-A 主用例：暂停/耗尽预算下，零剩余收口必须成功，且不动兄弟在途买单。

    红（修复前）：`replace_order` 抛 `Conflict(strategy.trial_budget.paused /
    .exhausted)`，且兄弟单被同一次 `cancel_open_buy_orders` 一起撤成 `cancelled`。
    绿（修复后）：新单 FILLED、试验归属随单透传、兄弟单原样在途、无 `rejected` 审计。
    """
    scenario = await _scenario(budget_status)
    principal_id = scenario["principal_id"]
    account_id = scenario["account_id"]
    budget_id = scenario["budget_id"]
    target = scenario["target"]
    sibling = scenario["sibling"]
    try:
        before_target = await _order_row(target)
        before_sibling = await _order_row(sibling)
        cash_before, frozen_before = await _account_state(account_id)

        market = FakeMarket(_quote(), _book())
        async with session_scope() as session:
            repo = SqlTradingRepository(session, trial_guard=SqlTrialBudgetGuard(session))
            result = await replace_order(
                repo,
                market,
                _settings(),
                ReplaceOrderCommand(
                    order_id=target,
                    price=Decimal("10.00"),
                    qty=300,  # == filled_qty：零剩余收口
                    reason="A1 P2-A 零剩余收口",
                ),
                principal_id=principal_id,
                now=NOW,
                trial_guard=SqlTrialBudgetGuard(session),
            )
        assert result.fact["status"] == "filled", result.fact
        new_id = result.fact["new_order_id"]
        old = await _order_row(target)
        new = await _order_row(new_id)
        assert old["status"] == "cancelled" and old["replaced_by_order_id"] == new_id
        assert new["status"] == "filled" and new["qty"] == 300 and new["filled_qty"] == 300
        # 归属透传：旁路不重新过闸，但试验三列必须随单保留（否则审计/敞口追溯断链）。
        assert (
            new["trial_budget_id"],
            new["playbook_key"],
            new["playbook_version"],
        ) == (budget_id, _PLAYBOOK_KEY, before_target["playbook_version"])
        assert new["trial_budget_id"] == budget_id

        # 兄弟在途买单不得被这次收口牵连（P2-A 的跨单副作用）。
        after_sibling = await _order_row(sibling)
        assert after_sibling["status"] == before_sibling["status"] == "submitted", after_sibling
        assert after_sibling["qty"] == before_sibling["qty"] == 200
        assert after_sibling["reason"] == before_sibling["reason"], (
            f"兄弟单被撤：reason={after_sibling['reason']!r}"
        )
        # 且拒单路径不得留下 rejected 审计（收口成功）。
        assert "rejected" not in await _replace_audit_results(target)

        # 账务：只释放被收口那张单的剩余敞口冻结，兄弟单的冻结原样保留。
        release = buy_frozen_remaining(
            price=Decimal(str(before_target["price"])),
            qty=int(before_target["qty"]),
            est_fee=Decimal(str(before_target["est_fee"])),
            filled_qty=300,
        )
        sibling_hold = buy_frozen_remaining(
            price=Decimal(str(before_sibling["price"])),
            qty=int(before_sibling["qty"]),
            est_fee=Decimal(str(before_sibling["est_fee"])),
            filled_qty=0,
        )
        cash_after, frozen_after = await _account_state(account_id)
        assert cash_after == cash_before, "收口不得动用现金"
        assert frozen_after == frozen_before - release, (
            f"只应释放收口单的剩余冻结：before={frozen_before} release={release}"
            f" after={frozen_after}（兄弟单占用 {sibling_hold}）"
        )
        assert frozen_after >= sibling_hold, "兄弟单冻结被误放"
    finally:
        await _teardown(scenario)


async def test_replace_with_remaining_is_rejected_without_cancelling_siblings() -> None:
    """P2-A 修法 2 的语义守卫：`new_remaining > 0` 仍 fail-closed 拒单，

    但守卫只撤本次请求对应的那条单（改单原单），**不撤**同预算其它在途买单。
    红（修复前）：兄弟单也被撤成 `cancelled`（`cancelled_order_ids` 含两条）。
    绿（修复后）：兄弟单仍在途，被拒审计保留（拒单可追溯）。
    """
    scenario = await _scenario("paused")
    principal_id = scenario["principal_id"]
    account_id = scenario["account_id"]
    target = scenario["target"]
    sibling = scenario["sibling"]
    try:
        cash_before, frozen_before = await _account_state(account_id)
        market = FakeMarket(_quote(), _book())
        async with session_scope() as session:
            repo = SqlTradingRepository(session, trial_guard=SqlTrialBudgetGuard(session))
            with pytest.raises(Conflict) as exc:
                await replace_order(
                    repo,
                    market,
                    _settings(),
                    ReplaceOrderCommand(
                        order_id=target,
                        price=Decimal("10.00"),
                        qty=400,  # 剩余 100 股 = 新增买入敞口 → 暂停预算必须拒
                        reason="A1 P2-A 反例",
                    ),
                    principal_id=principal_id,
                    now=NOW,
                    trial_guard=SqlTrialBudgetGuard(session),
                )
        assert exc.value.code == "strategy.trial_budget.paused", exc.value.code
        assert exc.value.detail.get("cancelled_order_ids") == [target], (
            f"只应撤本次请求对应的那条单，实得 {exc.value.detail.get('cancelled_order_ids')}"
        )
        # 兄弟单不受牵连
        assert (await _order_row(sibling))["status"] == "submitted"
        # 本次请求对应的那条单被撤（保留原「暂停期间不留该单敞口」语义）
        assert (await _order_row(target))["status"] == "cancelled"
        assert "rejected" in await _replace_audit_results(target), "拒单必须有 rejected 审计可追溯"
        # 兄弟单冻结仍在，目标单冻结已释放（撤单账务）
        cash_after, frozen_after = await _account_state(account_id)
        assert cash_after == cash_before
        assert frozen_before - frozen_after > Decimal("0.00")
    finally:
        await _teardown(scenario)
