"""真库回归（A1 评审 F1）：竞价结算的 code 级台账与订单成交必须原子、可重试。

基线缺陷（`backend/app/trading/application/auction.py` 旧实现）：

1. `_settle_code` 循环结束后**无条件**写 `status="settled"`——某个账户在
   09:25 被撮合/撤单占锁（`auction.account_busy`）时，缺口委托被标成已结算，
   重跑被整段短路，只能等 09:30 matcher 清 pending 转连续竞价（成交价不再是
   定盘价），且台账 `filled_orders/filled_qty` 与真实 trade 不一致；
2. `_settle_order` 每单 `commit()`——批次中途异常时「前几张 trade/ledger 已落、
   结算台账行缺失」的半成品留在库里，重跑无法对账修复。

修复口径：一 code 一事务（批内逐单 flush、批末一次 commit）；本轮存在
account_busy / settle_failed / settle_no_fill 缺口时台账写 `partial`，重跑继续
结剩余委托并按 code 累计计数；已成交委托由 `auction_pending` 清除 +
`oms_trade (order_id) WHERE match_type='open_auction'` 唯一索引保证不二次成交。

时序全部用 advisory 持锁 / 计数注入编排，不靠 sleep 碰运气。
**必须真库**：advisory 锁、事务边界与唯一索引只有真 Postgres 能给。

返工追加（A1 delta 复评 R1/R2）：

- R1：`settle_fills` 内试验预算守卫（item 635 `allow_trial_fill →
  cancel_open_buy_orders(prefer_order=...)`）复用同一领域对象把委托终止时，
  零成交回写不得把 `auction_pending` 写回终态行（`enter_terminal` 不变式
  「auction_pending=true ⇒ status 在途」；`clear_auction_pending` 有意不清
  终态行，回写即永久污染竞价池索引），该缺口也不可记成可重试的
  `settle_no_fill`；
- R2：`trading.auction_settled` 的 dedupe key 在 status 之外再带内容版本
  （累计计数 / 本轮账户结果 / gap 集合的指纹）：partial→partial 但计数有
  变化要再叫醒，内容完全不变的重跑仍去重。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.shared.events.infrastructure.models import Event
from app.shared.infra.db import session_scope
from app.shared.kernel.trading_rules import Side
from app.strategy.infrastructure.models import TrialBudgetRow
from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard
from app.trading.application.auction import (
    GAP_ACCOUNT_BUSY,
    GAP_SETTLE_FAILED,
    SettleOpenAuction,
)
from app.trading.domain.models import Account, Order
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    AUCTION_DAY,
    AUCTION_PLACE_NOW,
    AUCTION_QUOTE_AS_OF,
    AUCTION_SETTLE_NOW,
    CODE,
    _AuctionMarket,
    _cleanup,
    _cleanup_settlements,
    _seed_security,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _settle(market: FakeMarket, *, repo_override=None):
    """一次 `SettleOpenAuction.execute`（独立 session；可注入改造过的仓储）。"""
    async with session_scope() as session:
        repo = (
            SqlTradingRepository(session)
            if repo_override is None
            else repo_override(session)
        )
        return await SettleOpenAuction(repo, market, _settings()).execute(
            now=AUCTION_SETTLE_NOW
        )


def _market() -> _AuctionMarket:
    return _AuctionMarket(replace(_quote(), as_of=AUCTION_QUOTE_AS_OF), _book())


async def _seed_buyer(principal_id: uuid.UUID, *, frozen: str) -> uuid.UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("97989.98"),
                frozen_cash=Decimal(frozen),
            )
        )
        assert account.id is not None
        return account.id


async def _seed_auction_buy(
    account_id: uuid.UUID,
    *,
    at: datetime,
    trial_budget_id: int | None = None,
    est_fee: str = "0.00",
) -> int:
    async with session_scope() as session:
        order = await SqlTradingRepository(session).add_order(
            Order(
                account_id=account_id,
                code=CODE,
                side=Side.BUY,
                price=Decimal("10.00"),
                qty=100,
                submitted_at=at,
                auction_pending=True,
                trial_budget_id=trial_budget_id,
                est_fee=Decimal(est_fee),
            )
        )
        assert order.id is not None
        return order.id


async def _order_row(order_id: int) -> tuple[str, int, bool]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, filled_qty, auction_pending"
                    " from oms_order where id = :oid"
                ),
                {"oid": order_id},
            )
        ).one()
    return row[0], row[1], row[2]


async def _settlement_row() -> tuple[str, int, int, str] | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, filled_orders, filled_qty, gap"
                    " from oms_auction_settlement"
                    " where trade_date = :d and code = :c"
                ),
                {"d": AUCTION_DAY, "c": CODE},
            )
        ).one_or_none()
    return None if row is None else (row[0], row[1], row[2], row[3])


async def _trades_for(order_id: int) -> list[tuple[str, Decimal]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text("select match_type, price from oms_trade where order_id = :oid"),
                {"oid": order_id},
            )
        ).all()
    return [(r[0], r[1]) for r in rows]


async def test_auction_account_busy_writes_partial_and_retry_settles_once() -> None:
    """F1①：账户 B advisory 被占 → 台账 partial 不 settled；解锁重跑按定盘价补结、不重复成交。

    注入：另一会话全程持有账户 B 的 `pg_try_advisory_xact_lock`，结算对 B 的单
    三次 `try_lock_account` 必失败（`auction.account_busy`）；账户 A 的单正常成交。
    红→绿：基线在同一场景把台账写成 `settled`（本用例第一处台账断言即红），
    且重跑被整段短路，B 的单永远停在竞价池、台账计数与真实 trade 不一致。
    """
    security_inserted = await _seed_security(CODE)
    principal_a = uuid.uuid4()
    principal_b = uuid.uuid4()
    account_a = await _seed_buyer(principal_a, frozen="1005.01")
    account_b = await _seed_buyer(principal_b, frozen="1005.01")
    order_a = await _seed_auction_buy(account_a, at=AUCTION_PLACE_NOW)
    # 时间优先：A 的单先结算（先成交），B 的单撞锁。
    order_b = await _seed_auction_buy(
        account_b, at=AUCTION_PLACE_NOW.replace(minute=17)
    )
    held = asyncio.Event()
    release = asyncio.Event()

    async def _hold_account_b() -> None:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.try_lock_account(account_b)
            held.set()
            await release.wait()
            await session.rollback()

    holder = asyncio.create_task(_hold_account_b())
    try:
        await asyncio.wait_for(held.wait(), timeout=10)
        first = await _settle(_market())
        release.set()
        await asyncio.wait_for(holder, timeout=10)

        assert any(
            GAP_ACCOUNT_BUSY in gap and str(order_b) in gap for gap in first.gaps
        ), first.gaps
        row = await _settlement_row()
        assert row is not None and row[0] == "partial", (
            f"有 account_busy 缺口的轮次不得写 settled：{row}"
        )
        assert (row[1], row[2]) == (1, 100), f"partial 轮计数=本轮已成交：{row}"
        assert GAP_ACCOUNT_BUSY in row[3], row
        # A 的成交与 partial 台账在同一事务落库。
        assert await _order_row(order_a) == ("filled", 100, False)
        assert await _trades_for(order_a) == [("open_auction", Decimal("10.000"))]
        assert await _order_row(order_b) == ("submitted", 0, True)

        # 重跑：B 的单按定盘价结掉；A 的单不二次成交（pending 已清 + 唯一索引）。
        second = await _settle(_market())
        assert second.filled_orders == 1, second
        assert await _order_row(order_b) == ("filled", 100, False)
        assert await _trades_for(order_b) == [("open_auction", Decimal("10.000"))]
        assert len(await _trades_for(order_a)) == 1, "重试轮重复成交了 A 的单"
        row = await _settlement_row()
        assert row is not None and row[0] == "settled", row
        assert (row[1], row[2]) == (2, 200), f"台账计数必须跨轮累计：{row}"
        assert row[3] == ""
    finally:
        release.set()
        if not holder.done():
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        for acc, pid in ((account_a, principal_a), (account_b, principal_b)):
            await _cleanup(acc, pid, security_inserted=security_inserted)


class _FailOnNthAddTradeRepo(SqlTradingRepository):
    """第 N 次 `add_trade` 抛错（模拟结算中途崩溃 / DB 层故障）。"""

    def __init__(self, session, *, fail_on_call: int) -> None:
        super().__init__(session)
        self._fail_on_call = fail_on_call
        self.calls = 0

    async def add_trade(self, trade):
        self.calls += 1
        if self.calls == self._fail_on_call:
            raise RuntimeError("injected: settle crashed mid-batch")
        return await super().add_trade(trade)


async def test_auction_batch_failure_leaves_no_partial_commit() -> None:
    """F1②：批次中途抛错 → 整 code 回滚，绝不出现「trade 已落、结算台账缺失」半成品。

    注入：同 code 两张买单，第 2 次 `add_trade` 抛错。红→绿：基线逐单 commit——
    第一张成交已提交、异常直接从 `execute()` 冒出来（本用例在基线红在
    `RuntimeError` 未捕获，注入移除后也能看到 trades==1 的半成品）；修复后
    execute 按 code 捕获、整批回滚、记 `auction.settle_failed:batch` 缺口，
    台账与成交零残留，重跑把两张都结掉。
    """
    security_inserted = await _seed_security(CODE)
    principal_id = uuid.uuid4()
    account_id = await _seed_buyer(principal_id, frozen="2010.02")
    order_1 = await _seed_auction_buy(account_id, at=AUCTION_PLACE_NOW)
    order_2 = await _seed_auction_buy(
        account_id, at=AUCTION_PLACE_NOW.replace(minute=17)
    )
    market = _market()
    try:
        first = await _settle(
            market, repo_override=lambda s: _FailOnNthAddTradeRepo(s, fail_on_call=2)
        )
        assert any(
            f"{CODE}:{GAP_SETTLE_FAILED}" in gap for gap in first.gaps
        ), first.gaps
        assert first.filled_orders == 0, "整批已回滚，summary 不得计数"
        async with session_scope() as session:
            trades = (
                await session.execute(
                    text(
                        "select count(*) from oms_trade"
                        " where account_id = :aid and match_type = 'open_auction'"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert trades == 0, f"批次异常后仍有 {trades} 笔成交被提交（半成品）"
        assert await _settlement_row() is None, "异常轮不得留下台账行"
        assert await _order_row(order_1) == ("submitted", 0, True)
        assert await _order_row(order_2) == ("submitted", 0, True)

        # 重跑（注入已移除）：两张都按定盘价成交，台账 settled 计数=2。
        second = await _settle(market)
        assert second.filled_orders == 2, second
        row = await _settlement_row()
        assert row is not None and row[0] == "settled" and (row[1], row[2]) == (2, 200)
        async with session_scope() as session:
            trades = (
                await session.execute(
                    text(
                        "select count(*) from oms_trade"
                        " where account_id = :aid and match_type = 'open_auction'"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert trades == 2
    finally:
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------------------ R1 返工


async def _seed_trial_budget(
    account_id: uuid.UUID, *, status: str = "paused"
) -> int:
    async with session_scope() as session:
        row = TrialBudgetRow(
            account_id=account_id,
            agent_id=uuid.uuid4(),
            playbook_key="pb_a1_rev",
            name="A1 返工试验",
            status=status,
            baseline_equity=Decimal("100000.00"),
            baseline_as_of=AUCTION_PLACE_NOW,
            created_by_type="user",
            created_by_id="a1-rev-test",
        )
        session.add(row)
        await session.flush()
        return int(row.id)


async def _settle_with_guard(market: FakeMarket):
    """结算仓储挂上试验守卫（item 635 装配形态，同上游 flow 测试）。"""
    return await _settle(
        market,
        repo_override=lambda s: SqlTradingRepository(
            s, trial_guard=SqlTrialBudgetGuard(s)
        ),
    )


async def _account_row(account_id: uuid.UUID) -> tuple[Decimal, Decimal]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("select cash, frozen_cash from capital_account where id = :aid"),
                {"aid": account_id},
            )
        ).one()
    return row[0], row[1]


@pytest.mark.parametrize("budget_mode", ["paused", "exhausted", "missing"])
async def test_auction_trial_guard_terminates_order_without_pool_pollution(
    budget_mode: str,
) -> None:
    """R1：结算内试验预算守卫终止委托 → 终态行不得回写 auction_pending、不算可重试缺口。

    链路（协调端已核实）：`settle_fills → repo.allow_trial_fill →
    SqlTrialBudgetGuard.allow_buy_settlement → cancel_open_buy_orders
    (prefer_order=同一 Order 对象) → cancel_order_locked →
    Order.enter_terminal(CANCELLED)`（不变式：auction_pending=true ⇒ status 在途，
    `clear_auction_pending` 有意不清终态行）。基线（bf107275）随后在零成交分支把
    `auction_pending=True` 写回 → `cancelled + pending=true` 永久污染竞价池索引与回执。

    三种预算形态都收敛到同一撤单出口：paused / exhausted（status≠active）、
    missing（trial_budget_id 指向不存在预算）。
    红→绿：修复前第一处 pending 断言即红（回写 True）；修复后该单按守卫撤单收口、
    gap 记 `auction.settle_terminated:<id>:<预算原因>` 且不含 settle_no_fill、
    台账 settled（无在途残留，无需重试）。
    """
    security_inserted = await _seed_security(CODE)
    principal_id = uuid.uuid4()
    account_id = await _seed_buyer(principal_id, frozen="1005.01")
    if budget_mode == "missing":
        async with session_scope() as session:
            missing_id = (
                await session.execute(text("select coalesce(max(id),0)+1 from trial_budget"))
            ).scalar_one()
        budget_id = int(missing_id)
    else:
        budget_id = await _seed_trial_budget(account_id, status=budget_mode)
    order_id = await _seed_auction_buy(
        account_id,
        at=AUCTION_PLACE_NOW,
        trial_budget_id=budget_id,
        est_fee="5.01",
    )
    try:
        summary = await _settle_with_guard(_market())
        status, filled, pending = await _order_row(order_id)
        assert status == "cancelled", (status, filled, pending)
        assert pending is False, (
            f"被守卫终止的终态行不得留在竞价池（cancelled+pending=true 违反 "
            f"enter_terminal 不变式）：{(status, filled, pending)}"
        )
        async with session_scope() as session:
            in_pool = (
                await session.execute(
                    text(
                        "select 1 from oms_order"
                        " where id = :oid and auction_pending"
                    ),
                    {"oid": order_id},
                )
            ).one_or_none()
        assert in_pool is None, "竞价池部分索引谓词仍命中该终态行"
        assert filled == 0 and not await _trades_for(order_id), "被撤单不得有成交"
        gap_text = ";".join(summary.gaps)
        assert "auction.settle_terminated" in gap_text, summary.gaps
        assert "settle_no_fill" not in gap_text, (
            f"守卫终止不是可重试缺口：{summary.gaps}"
        )
        reason_fragment = {
            "paused": "trial_budget_paused",
            "exhausted": "trial_budget_exhausted",
            "missing": "trial_budget_missing_or_mismatch",
        }[budget_mode]
        assert reason_fragment in gap_text, (
            f"回执必须如实带上预算终止原因：{summary.gaps}"
        )
        row = await _settlement_row()
        assert row is not None and row[0] == "settled", (
            f"无可重试缺口应收口 settled：{row}"
        )
        assert "auction.settle_terminated" in row[3], row
        cash, frozen = await _account_row(account_id)
        assert frozen == Decimal("0.00"), f"撤单冻结必须释放：{frozen}"
        assert cash == Decimal("100000.00"), (
            f"资金三态下 cash 是总额、frozen 是其子字段：撤单只降 frozen，"
            f"cash 不应变化：{cash}"
        )
    finally:
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        async with session_scope() as session:
            await session.execute(
                text("delete from trial_budget where id = :bid"), {"bid": budget_id}
            )
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def _settled_event_count(account_ids: list[uuid.UUID]) -> int:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Event).where(
                    Event.type == "trading.auction_settled",
                    Event.subject_id == CODE,
                    Event.payload["account_id"].as_string().in_(
                        [str(a) for a in account_ids]
                    ),
                )
            )
        ).scalars()
        return len(list(rows))


async def test_auction_settled_event_revision_rewakes_on_change_and_dedupes_on_replay() -> None:
    """R2：partial→partial 但累计计数变化必须再叫醒；内容完全不变的重跑仍去重。

    基线（bf107275）dedupe key 只带 status：第一轮 partial、第二轮又补结了一部分
    仍是 partial 时，成交进度与 gap 变化被 on_conflict_do_nothing 吞掉，agent 停在
    第一轮载荷（`SqlEventStore.append` 冲突返回 created=False，不再入队）。

    编排：账户 A 两张单（o1、o2）、账户 B 一张（o3，advisory 全程占锁）。
    轮1：A 现金只够 o1 → o2 `settle_no_fill`、B `account_busy` → partial(1,100)，
        事件行 =2（A 一条 + B 一条）。
    轮2：给 A 补现金 → o2 成交，partial(2,200) 且 B 仍忙 → 两账户回执内容都变 →
        事件行 =4（R2 断言①）。
    轮3：什么都不改（B 仍忙、A 无剩余在途单，A 不参与本轮发射）→ 台账累计/gap
        集合与轮2 一致 → dedupe 吞掉，事件行仍 =4（R2 断言②）。
    轮4：放 B → settled(3,300) → B 再叫醒一条，事件行 =5。
    """
    security_inserted = await _seed_security(CODE)
    principal_a = uuid.uuid4()
    principal_b = uuid.uuid4()
    account_a = await _seed_buyer(principal_a, frozen="2010.02")
    account_b = await _seed_buyer(principal_b, frozen="1005.01")
    # A 现金 1005.01：轮1 只够结第一张，第二张撞 `risk.cash` → settle_no_fill。
    async with session_scope() as session:
        await session.execute(
            text("update capital_account set cash = 1005.01 where id = :aid"),
            {"aid": account_a},
        )
    await _seed_auction_buy(account_a, at=AUCTION_PLACE_NOW)  # o1：轮1 成交
    o2 = await _seed_auction_buy(account_a, at=AUCTION_PLACE_NOW.replace(minute=17))
    o3 = await _seed_auction_buy(account_b, at=AUCTION_PLACE_NOW.replace(minute=18))
    held = asyncio.Event()
    release = asyncio.Event()
    accounts = [account_a, account_b]

    async def _hold_account_b() -> None:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.try_lock_account(account_b)
            held.set()
            await release.wait()
            await session.rollback()

    holder = asyncio.create_task(_hold_account_b())
    try:
        await asyncio.wait_for(held.wait(), timeout=10)

        first = await _settle(_market())
        assert any(GAP_ACCOUNT_BUSY in g and str(o3) in g for g in first.gaps)
        assert any("settle_no_fill" in g and str(o2) in g for g in first.gaps)
        row = await _settlement_row()
        assert row is not None and row[0] == "partial" and (row[1], row[2]) == (1, 100)
        assert await _settled_event_count(accounts) == 2

        # 轮2：给 A 补现金，o2 按定盘价补结；B 仍被占。
        async with session_scope() as session:
            await session.execute(
                text("update capital_account set cash = 1005.01 where id = :aid"),
                {"aid": account_a},
            )
        await _settle(_market())
        row = await _settlement_row()
        assert row is not None and row[0] == "partial" and (row[1], row[2]) == (2, 200)
        assert await _settled_event_count(accounts) == 4, (
            "partial→partial 但累计计数变化：第二轮事件必须换版本重新入队（R2①）"
        )

        # 轮3：状态与轮2 完全相同（B 仍忙、A 已结清）→ 同版本 → 去重。
        await _settle(_market())
        assert await _settled_event_count(accounts) == 4, (
            "内容零变化的重跑不得再产生事件（R2②幂等）"
        )

        # 轮4：释放 B，收口 settled → 再叫醒一次。
        release.set()
        await asyncio.wait_for(holder, timeout=10)
        await _settle(_market())
        row = await _settlement_row()
        assert row is not None and row[0] == "settled" and (row[1], row[2]) == (3, 300)
        # 轮3 起 A 已无 pending 单、不再参与本轮发射；轮4 只补 B 的 settled 一条。
        assert await _settled_event_count(accounts) == 5
        async with session_scope() as session:
            events = list(
                (
                    await session.execute(
                        select(Event)
                        .where(
                            Event.type == "trading.auction_settled",
                            Event.subject_id == CODE,
                            Event.payload["account_id"].as_string() == str(account_b),
                        )
                        .order_by(Event.id)
                    )
                )
                .scalars()
            )
        assert len(events) == 3, [e.dedupe_key for e in events]
        assert all("settle_revision" in e.payload for e in events), [
            e.dedupe_key for e in events
        ]
        keys = [e.dedupe_key for e in events]
        assert len(set(keys)) == len(keys), keys
        assert keys[-1].split(":")[-2] == "settled", keys[-1]
        assert await _order_row(o3) == ("filled", 100, False)
    finally:
        release.set()
        if not holder.done():
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        async with session_scope() as session:
            await session.execute(
                text("delete from event where type = 'trading.auction_settled'"
                     " and subject_id = :c"),
                {"c": CODE},
            )
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        for acc, pid in ((account_a, principal_a), (account_b, principal_b)):
            await _cleanup(acc, pid, security_inserted=security_inserted)


async def _seed_auction_daily(price: str, volume: int, amount: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "insert into auction_daily"
                " (code, trade_date, auction_price, auction_volume, auction_amount)"
                " values (:c, :d, :p, :v, :a)"
                " on conflict (code, trade_date) do update set"
                " auction_price = excluded.auction_price,"
                " auction_volume = excluded.auction_volume,"
                " auction_amount = excluded.auction_amount"
            ),
            {
                "c": CODE,
                "d": AUCTION_DAY,
                "p": price,
                "v": volume,
                "a": amount,
            },
        )
    async with session_scope() as session:
        await session.execute(
            text("delete from oms_auction_settlement where trade_date=:d and code=:c"),
            {"d": AUCTION_DAY, "c": CODE},
        )


async def test_auction_settled_event_revision_tracks_volume_amount_refresh() -> None:
    """P3-1：定盘价串不变、auction_daily 量额原地重采变化 → revision 必须换、事件必须重落。

    revision 摘要漏掉 source/auction_volume/auction_amount 时（返工前实现），
    两轮回执除量额外完全相同（同 busy gap 集、同累计、同本轮零成交）→ 同 key
    被 on_conflict_do_nothing 吞掉，agent 停在缺量额或旧量额的载荷。
    编排：账户 A 两张单全程被 advisory 占锁（两轮都 account_busy、本轮成交 0/0、
    cum 0/0、gap 集相同），轮间只 UPDATE auction_daily 的量额、价格不动。
    红→绿：修复前第二轮计数断言红（1==2 失败）；修复后量额变化换 revision、
    第二条事件落库，且第三轮零变化重跑仍幂等（计数不再增长）。
    """
    security_inserted = await _seed_security(CODE)
    await _seed_auction_daily("10.000", 123_400, "1295700.00")
    principal_a = uuid.uuid4()
    account_a = await _seed_buyer(principal_a, frozen="2010.02")
    await _seed_auction_buy(account_a, at=AUCTION_PLACE_NOW)
    await _seed_auction_buy(account_a, at=AUCTION_PLACE_NOW.replace(minute=17))
    held = asyncio.Event()
    release = asyncio.Event()

    async def _hold_account_a() -> None:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.try_lock_account(account_a)
            held.set()
            await release.wait()
            await session.rollback()

    holder = asyncio.create_task(_hold_account_a())
    try:
        await asyncio.wait_for(held.wait(), timeout=10)
        await _settle(_market())
        assert await _settled_event_count([account_a]) == 1
        async with session_scope() as session:
            first = (
                await session.execute(
                    select(Event)
                    .where(
                        Event.type == "trading.auction_settled",
                        Event.subject_id == CODE,
                        Event.payload["account_id"].as_string() == str(account_a),
                    )
                )
            ).scalar_one()
        assert first.payload["auction_volume"] == 123_400
        assert first.payload["open_price"] == "10.000"

        # 量额原地重采：价格串不变，只动 volume/amount。
        await _seed_auction_daily("10.000", 234_560, "2456700.00")
        await _settle(_market())
        assert await _settled_event_count([account_a]) == 2, (
            "P3-1：开价不变但量额变化，revision 必须反映并重新入队"
        )
        async with session_scope() as session:
            second = (
                await session.execute(
                    select(Event)
                    .where(
                        Event.type == "trading.auction_settled",
                        Event.subject_id == CODE,
                        Event.payload["account_id"].as_string() == str(account_a),
                    )
                    .order_by(Event.id.desc())
                )
            ).scalars().first()
        assert second.payload["auction_volume"] == 234_560
        assert second.payload["open_price"] == "10.000"
        assert first.dedupe_key != second.dedupe_key
        assert (
            first.dedupe_key.rsplit(":", 1)[0] == second.dedupe_key.rsplit(":", 1)[0]
        ), "仅 revision 段应不同（status 等骨架不变）"

        # 零变化第三轮：仍幂等去重。
        await _settle(_market())
        assert await _settled_event_count([account_a]) == 2
        row = await _settlement_row()
        assert row is not None and row[0] == "partial", row
    finally:
        release.set()
        if not holder.done():
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        async with session_scope() as session:
            await session.execute(
                text("delete from auction_daily where trade_date=:d and code=:c"),
                {"d": AUCTION_DAY, "c": CODE},
            )
            await session.execute(
                text("delete from event where type = 'trading.auction_settled'"
                     " and subject_id = :c"),
                {"c": CODE},
            )
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        await _cleanup(account_a, principal_a, security_inserted=security_inserted)


# ---------------------------------------------------------- 第 4 轮 P2-C（汇总如实）


class _FailOnLedgerWriteRepo(SqlTradingRepository):
    """台账落库（`_record` → `upsert_auction_settlement`）时抛错。

    注入点刻意落在「成交已 flush、批次未 commit、计数已累加」之后，与真实
    DB 写失败同一条路径：`execute` 的 `except Exception` 会 `rollback()` 整批。
    """

    def __init__(self, session, *, fail_calls: int = 1) -> None:
        super().__init__(session)
        self._fail_calls = fail_calls
        self.calls = 0

    async def upsert_auction_settlement(self, settlement) -> None:
        self.calls += 1
        if self.calls <= self._fail_calls:
            raise RuntimeError("injected: auction settlement ledger write failed")
        await super().upsert_auction_settlement(settlement)


async def test_auction_record_failure_reports_no_uncommitted_counts() -> None:
    """P2-C：批次 `_record` 失败整批回滚后，返回汇总不得报出该批成交数。

    红（修复前 `2b3837b3`）：`_settle_code` 在 `_record` **之前**执行
    `summary.filled_orders += filled_orders` / `summary.filled_qty += filled_qty`，
    而 `execute` 的 `except Exception` 只补一条 gap、不回滚计数 → 该轮汇总报
    `filled_orders=2 / filled_qty=200 / prices={code: …}`，库里却是零成交零台账
    （真回滚）。汇总与账务对不上，admin 任务与日志据此报出的数就是假报告。
    绿（修复后）：本 code 的计数/gap/价格先写批次暂存，只有批次 commit 成功才
    合并进对外汇总；失败轮如实报 0 成交 + `auction.settle_failed:batch`。
    """
    security_inserted = await _seed_security(CODE)
    principal_id = uuid.uuid4()
    account_id = await _seed_buyer(principal_id, frozen="2010.02")
    order_1 = await _seed_auction_buy(account_id, at=AUCTION_PLACE_NOW)
    order_2 = await _seed_auction_buy(
        account_id, at=AUCTION_PLACE_NOW.replace(minute=17)
    )
    market = _market()
    try:
        first = await _settle(market, repo_override=_FailOnLedgerWriteRepo)
        assert any(
            f"{CODE}:{GAP_SETTLE_FAILED}" in gap for gap in first.gaps
        ), first.gaps
        assert first.filled_orders == 0, f"整批回滚，汇总不得计数：{first.to_payload()}"
        assert first.filled_qty == 0, f"整批回滚，汇总不得计数：{first.to_payload()}"
        assert first.prices == {}, f"回滚轮的开盘价不得报出：{first.prices}"

        # 真回滚（不是只把数字抹掉）：零成交落库、无台账行、两张单仍在竞价池。
        assert await _trades_for(order_1) == [], await _trades_for(order_1)
        assert await _trades_for(order_2) == [], await _trades_for(order_2)
        assert await _settlement_row() is None, "异常轮不得留下台账行"
        assert await _order_row(order_1) == ("submitted", 0, True)
        assert await _order_row(order_2) == ("submitted", 0, True)

        # 移除注入后重跑：同一批正常提交，计数如实报出且与台账一致。
        second = await _settle(market)
        assert (second.filled_orders, second.filled_qty) == (2, 200), second.to_payload()
        assert second.prices.get(CODE) is not None, second.prices
        row = await _settlement_row()
        assert row is not None and row[0] == "settled", row
        assert (row[1], row[2]) == (2, 200), f"台账计数必须与返回汇总一致：{row}"
        assert len(await _trades_for(order_1)) == 1
        assert len(await _trades_for(order_2)) == 1
    finally:
        async with session_scope() as session:
            await session.execute(
                text("delete from event where type = 'trading.auction_settled'"
                     " and subject_id = :c"),
                {"c": CODE},
            )
            await session.commit()
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _FailOnCommitRepo(SqlTradingRepository):
    """批次 `commit()` 时抛错（模拟提交冲突/连接断，A1 第 6 轮 P3-2）。

    注入点落在「`_record` 已写、事务待提交、批次计数只进了 `batch`」的窗口——
    这正是能钉住「commit 成功才 `_merge_settle_summary`」顺序的点位。旧夹具
    `_FailOnLedgerWriteRepo` 注入在 commit 之前两步：把合并挪到 commit **前**
    它照样绿，说明原用例没有钉住顺序本身。
    """

    def __init__(self, session, *, fail_calls: int = 1) -> None:
        super().__init__(session)
        self._fail_calls = fail_calls
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1
        if self.commits <= self._fail_calls:
            raise RuntimeError("injected: auction settlement commit failed")
        await super().commit()


async def test_auction_commit_failure_keeps_summary_unmerged() -> None:
    """P3-2：commit 失败（非落盘失败）时，汇总同样不得合并批次计数。

    变异守卫（红）：把 `_settle_code` 正常分支的 `_merge_settle_summary(summary,
    batch)` 挪到 `await self._repo.commit()` 之前 → 本用例红（commit 抛错后汇总
    已报出 filled_orders=2/filled_qty=200，库里却是零提交）；旧夹具注入在
    `_record`，对这种挪动无感——原「红→绿」没有钉住「提交成功后才合并」。
    绿（现状）：合并只在 commit 成功后发生，失败轮报 0 成交 + settle_failed gap，
    订单/台账/成交零变化；移除注入重跑补齐 (2, 200)。
    """
    security_inserted = await _seed_security(CODE)
    principal_id = uuid.uuid4()
    account_id = await _seed_buyer(principal_id, frozen="2010.02")
    order_1 = await _seed_auction_buy(account_id, at=AUCTION_PLACE_NOW)
    order_2 = await _seed_auction_buy(
        account_id, at=AUCTION_PLACE_NOW.replace(minute=17)
    )
    market = _market()
    try:
        first = await _settle(market, repo_override=_FailOnCommitRepo)
        assert any(
            f"{CODE}:{GAP_SETTLE_FAILED}" in gap for gap in first.gaps
        ), first.gaps
        assert first.filled_orders == 0, (
            f"commit 失败，汇总不得含未提交批次：{first.to_payload()}"
        )
        assert first.filled_qty == 0, (
            f"commit 失败，汇总不得含未提交批次：{first.to_payload()}"
        )
        assert first.prices == {}, f"commit 失败的开盘价不得报出：{first.prices}"

        # 无半写残留：台账行不存在、零成交落库、两张单仍在竞价池。
        assert await _settlement_row() is None, "commit 失败轮不得留下台账行"
        assert await _trades_for(order_1) == [], await _trades_for(order_1)
        assert await _trades_for(order_2) == [], await _trades_for(order_2)
        assert await _order_row(order_1) == ("submitted", 0, True)
        assert await _order_row(order_2) == ("submitted", 0, True)

        # 移除注入重跑：同一批正常提交，计数如实并入。
        second = await _settle(market)
        assert (second.filled_orders, second.filled_qty) == (2, 200), second.to_payload()
        assert second.prices.get(CODE) is not None, second.prices
        row = await _settlement_row()
        assert row is not None and row[0] == "settled", row
        assert len(await _trades_for(order_1)) == 1
        assert len(await _trades_for(order_2)) == 1
    finally:
        async with session_scope() as session:
            await session.execute(
                text("delete from event where type = 'trading.auction_settled'"
                     " and subject_id = :c"),
                {"c": CODE},
            )
            await session.commit()
        await _cleanup_settlements((CODE,), trade_date=AUCTION_DAY)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
