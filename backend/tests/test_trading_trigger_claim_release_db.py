"""真库回归：保护子单撞上账户锁竞争时不得消耗重试预算（评审 324F-2R6X）。

基线缺陷：`_fire` 把 `account.busy`（撮合/清算短事务持有 advisory）当成普通
可重试拒单走 `on_child_rejected`——`retry_count += 1`，并投
`trading.order_rejected` 与 `trading.order_triggered{child_status: rejected}`。
连续 4 次纯锁竞争就把止损/止盈腿打成 `rejected`（重试预算被内部竞争吃光）。

修复：`_fire` 对 `account.busy` 先退回认领（`firing → armed`，不动 retry_count、
不投事件），下一轮重新认领；`place_order` 也不再为这个码投拒单事件/写拒单审计。

时序不用 sleep：子单 advisory 被占的瞬间，测试的持有会话收到信号后立即回滚，
`_fire` 的重试路径随后真正拿到 advisory（模拟短事务竞争结束）。变异守卫：把
`account.busy` 放回原拒单分支 → retry_count 递增，第 4 轮腿变 rejected，用例红。

必须真库：advisory 是 `pg_try_advisory_xact_lock`，事务边界与行锁只有真 Postgres 能给。
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.shared.kernel.trading_rules import Side
from app.trading.application.matching import OrderMatcher
from app.trading.application.orders import cancel_order_locked
from app.trading.application.protection import cancel_account_protections
from app.trading.application.trigger_engine import (
    FIRE_CLAIM_TIMEOUT_SECONDS,
    TriggerEngine,
    TriggerRunSummary,
)
from app.trading.domain.matching import plan_fills
from app.trading.domain.models import MatchSummary, Order, OrderStatus
from app.trading.domain.trigger import (
    OcoRole,
    OrderTrigger,
    TriggerKind,
    TriggerStatus,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    CODE,
    NOW,
    _cleanup,
    _seed_account,
    _seed_position,
    _seed_security,
)
from tests.test_trading_order_flow import (
    OWNER_PRINCIPAL_ID,
    FakeMarket,
    _book,
    _quote,
    _settings,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _leg(account_id: uuid.UUID, group: uuid.UUID, role: OcoRole) -> OrderTrigger:
    return OrderTrigger(
        account_id=account_id,
        code=CODE,
        side=Side.SELL,
        kind=TriggerKind.OCO_STOP if role is OcoRole.STOP else TriggerKind.OCO_PROFIT,
        status=TriggerStatus.ARMED,
        qty=100,
        reserved_qty=100,
        trigger_spec={"field": "price", "op": "lte", "value": "9.00"},
        action_spec={"type": "order", "price": "market", "qty": 100},
        oco_group=group,
        oco_role=role,
        armed_at=NOW,
    )


async def _seed_oco(account_id: uuid.UUID) -> tuple[int, int]:
    group = uuid.uuid4()
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        stop = await repo.add_trigger(_leg(account_id, group, OcoRole.STOP))
        profit = await repo.add_trigger(_leg(account_id, group, OcoRole.PROFIT))
        assert stop.id is not None and profit.id is not None
        return stop.id, profit.id


class _ReleaseAdvisoryOnBusyRepo(SqlTradingRepository):
    """子单 advisory 被占时通知持有者释放，再返回 False。

    模拟真实时序：撮合/清算事务都很短，`place_order` 看到 advisory 被占的瞬间，
    持有者就回滚了；`_fire` 的重试路径随后能真正拿到 advisory。完全由 event
    驱动，不靠固定 sleep 卡窗口。
    """

    def __init__(
        self,
        session: AsyncSession,
        released: asyncio.Event,
        released_done: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._released = released
        self._released_done = released_done
        self._handled = False

    async def try_lock_account(self, account_id):
        ok = await super().try_lock_account(account_id)
        if not ok and not self._handled:
            self._handled = True
            self._released.set()
            await self._released_done.wait()
        return ok


async def _hold_advisory_until_signalled(
    account_id: uuid.UUID,
    *,
    held: asyncio.Event,
    released: asyncio.Event,
    released_done: asyncio.Event,
) -> None:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        assert await repo.try_lock_account(account_id)
        held.set()
        await released.wait()
        await session.rollback()
    # 会话退出后 advisory 才确定释放，再让 `_fire` 的重试路径继续。
    released_done.set()


def _engine(
    released: asyncio.Event, released_done: asyncio.Event
) -> TriggerEngine:
    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            yield _ReleaseAdvisoryOnBusyRepo(session, released, released_done)

    return TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings())


async def _trigger_state(trigger_id: int) -> tuple[str, int, int | None, int]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select status, retry_count, child_order_id, fire_seq"
                    " from oms_order_trigger where id = :tid"
                ),
                {"tid": trigger_id},
            )
        ).one()
    return row[0], row[1], row[2], row[3]


async def _event_count(account_id: uuid.UUID, event_type: str, extra: str = "") -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "select count(*) from event"
                    " where type = :type"
                    " and payload->>'account_id' = :aid " + extra
                ),
                {"type": event_type, "aid": str(account_id)},
            )
        ).scalar_one()


async def test_trigger_busy_does_not_consume_retry_budget() -> None:
    """连续 4 轮 advisory 被占：腿保持 armed、retry_count 不变、无拒单事件。

    变异守卫：把 `account.busy` 放回 `on_child_rejected` 分支 → 第 1 轮
    retry_count 就变 1，第 4 轮腿变 rejected，本用例红。
    """
    # `_fire` 不传 principal，只靠 trigger.agent_id / 账户兜底；账户挂在
    # dev principal 下，`resolve_account` 才能按 principal 找回它。
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)

    try:
        for cycle in range(1, 5):
            async with session_scope() as session:
                trigger = await SqlTradingRepository(session).get_trigger(stop_id)
            assert trigger is not None and trigger.status is TriggerStatus.ARMED

            released = asyncio.Event()
            released_done = asyncio.Event()
            engine = _engine(released, released_done)

            claimed = await engine._claim(trigger, _quote(), NOW)
            assert claimed is not None, f"第 {cycle} 轮认领失败（池子里没人持锁）"

            held = asyncio.Event()
            holder = asyncio.create_task(
                _hold_advisory_until_signalled(
                    account_id,
                    held=held,
                    released=released,
                    released_done=released_done,
                )
            )
            await asyncio.wait_for(held.wait(), timeout=10)

            summary = TriggerRunSummary()
            await engine._fire(claimed, Decimal("9.00"), NOW, summary)
            await asyncio.wait_for(holder, timeout=10)

            status, retry_count, child_order_id, _fire_seq = await _trigger_state(
                stop_id
            )
            assert status == "armed", f"第 {cycle} 轮后腿状态 {status}"
            assert retry_count == 0, f"第 {cycle} 轮锁竞争消耗了重试预算"
            assert child_order_id is None
            assert any("account.busy" in gap for gap in summary.gaps), summary.gaps

            async with session_scope() as session:
                sibling_status = (
                    await session.execute(
                        text("select status from oms_order_trigger where id = :tid"),
                        {"tid": profit_id},
                    )
                ).scalar_one()
            assert sibling_status == "armed", (
                f"第 {cycle} 轮退回认领后 OCO 兄弟腿仍是 {sibling_status}"
            )

        async with session_scope() as session:
            orders = (
                await session.execute(
                    text("select count(*) from oms_order where account_id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert orders == 0
        assert (
            await _event_count(account_id, "trading.order_rejected")
        ) == 0, "锁竞争投了假拒单事件"
        assert (
            await _event_count(
                account_id,
                "trading.order_triggered",
                "and payload->>'child_status' = 'rejected'",
            )
        ) == 0, "锁竞争把触发事件标成了 rejected"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _CancelBeforeWritebackRepo(SqlTradingRepository):
    """`_fire` 成功回写前，让并发清算先把这条腿撤掉（模拟两段事务之间的窗口）。"""

    def __init__(self, session: AsyncSession, account_id: uuid.UUID) -> None:
        super().__init__(session)
        self._account_id = account_id
        self._cancelled = False

    async def get_trigger_for_update(self, trigger_id):
        if not self._cancelled:
            self._cancelled = True
            async with session_scope() as other:
                await cancel_account_protections(
                    SqlTradingRepository(other), self._account_id, now=NOW
                )
        return await super().get_trigger_for_update(trigger_id)


async def test_fire_writeback_does_not_resurrect_liquidation_cancelled_leg() -> None:
    """子单下出后、回写前被清算撤掉：腿必须保持 cancelled，不回写 child_live。

    变异守卫：去掉 `_fire` 成功回写的 `firing` 状态守卫 → 腿被复活成
    `child_live`，清算撤单丢失。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, _profit_id = await _seed_oco(account_id)

    try:
        async with session_scope() as session:
            trigger = await SqlTradingRepository(session).get_trigger(stop_id)
        assert trigger is not None

        claim_scope = None

        @asynccontextmanager
        async def scope():
            async with session_scope() as session:
                yield (
                    SqlTradingRepository(session)
                    if claim_scope is None
                    else _CancelBeforeWritebackRepo(session, account_id)
                )

        engine = TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings())
        claimed = await engine._claim(trigger, _quote(), NOW)
        assert claimed is not None
        claim_scope = True  # 后续（_fire）用注入版 repo

        summary = TriggerRunSummary()
        await engine._fire(claimed, Decimal("9.00"), NOW, summary)

        status, _retry, child_order_id, _fire_seq = await _trigger_state(stop_id)
        assert status == "cancelled", status
        assert child_order_id is None, "清算撤单后仍回写了 child_order_id"

        async with session_scope() as session:
            order_count = (
                await session.execute(
                    text("select count(*) from oms_order where account_id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert order_count == 1, "子单应当已经下出（回写只是不复活腿）"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


def _lonely_leg(account_id: uuid.UUID) -> OrderTrigger:
    """无 OCO 组的单个止损腿：只验证 release 失败→恢复分支。"""
    return OrderTrigger(
        account_id=account_id,
        code=CODE,
        side=Side.SELL,
        kind=TriggerKind.STOP_LOSS,
        status=TriggerStatus.ARMED,
        qty=100,
        reserved_qty=100,
        trigger_spec={"field": "price", "op": "lte", "value": "9.00"},
        action_spec={"type": "order", "price": "market", "qty": 100},
        armed_at=NOW,
    )


async def _hold_advisory(
    account_id: uuid.UUID, *, held: asyncio.Event, release: asyncio.Event
) -> None:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        assert await repo.try_lock_account(account_id)
        held.set()
        await release.wait()
        await session.rollback()


def _plain_engine() -> TriggerEngine:
    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            yield SqlTradingRepository(session)

    return TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings())


async def test_trigger_busy_release_blocked_stays_firing_until_recover() -> None:
    """release 拿不到 advisory：腿保持 firing，超时由 `_recover` 退回 armed。

    评审 324F-5N8P P3：`_release_claim` 的「拿不到 advisory 就保持 `firing`」分支
    没有用例。这里显式持 advisory 让 `_fire` 的退回失败，断言腿仍 `firing`、
    `retry_count` 不变、无拒单/触发事件；释放后把 `now` 推过超时阈值调
    `_recover`，腿退回 `armed` 且仍不计重试。
    变异守卫：release 拿不到 advisory 时也单行退回 `armed` → 本用例红。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    async with session_scope() as session:
        leg = await SqlTradingRepository(session).add_trigger(
            _lonely_leg(account_id)
        )
    assert leg.id is not None
    trigger_id = leg.id

    try:
        async with session_scope() as session:
            trigger = await SqlTradingRepository(session).get_trigger(trigger_id)
        assert trigger is not None

        engine = _plain_engine()
        claimed = await engine._claim(trigger, _quote(), NOW)
        assert claimed is not None

        held = asyncio.Event()
        release = asyncio.Event()
        holder = asyncio.create_task(
            _hold_advisory(account_id, held=held, release=release)
        )
        await asyncio.wait_for(held.wait(), timeout=10)

        summary = TriggerRunSummary()
        await engine._fire(claimed, Decimal("9.00"), NOW, summary)

        status, retry_count, child_order_id, _fire_seq = await _trigger_state(
            trigger_id
        )
        assert status == "firing", status
        assert retry_count == 0
        assert child_order_id is None
        assert any("account.busy" in gap for gap in summary.gaps), summary.gaps

        release.set()
        await asyncio.wait_for(holder, timeout=10)

        later = NOW + timedelta(seconds=FIRE_CLAIM_TIMEOUT_SECONDS + 1)
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            recover_summary = TriggerRunSummary()
            await engine._recover(repo, later, recover_summary)
            await repo.commit()
        assert recover_summary.recovered == 1, recover_summary.as_dict()

        status, retry_count, child_order_id, _fire_seq = await _trigger_state(
            trigger_id
        )
        assert status == "armed", f"超时恢复后状态 {status}"
        assert retry_count == 0, "恢复路径不应消耗重试预算"
        assert child_order_id is None

        async with session_scope() as session:
            firing_since = (
                await session.execute(
                    text("select firing_since from oms_order_trigger where id = :tid"),
                    {"tid": trigger_id},
                )
            ).scalar_one()
            order_count = (
                await session.execute(
                    text("select count(*) from oms_order where account_id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert firing_since is None
        assert order_count == 0
        assert (
            await _event_count(account_id, "trading.order_rejected")
        ) == 0
        assert (
            await _event_count(
                account_id,
                "trading.order_triggered",
                "and payload->>'child_status' = 'rejected'",
            )
        ) == 0
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_recover_keeps_key_late_fire_and_reclaim_place_single_child() -> None:
    """A1 评审 F2：认领超时 recover 后慢尝试迟到落单 → 同腿只有一笔子单、指向一致。

    基线缺陷：`_recover_one` 退回 armed 后，下一轮 `_claim` 递增 `fire_seq` 换成
    新幂等键（与当时注释「fire_seq 不变 → 下一轮用同一个幂等键」直接矛盾）。
    place_order 提交慢于超时窗口时：旧尝试随后落单 #1，新一轮用新键再落下
    单 #2 —— 同一保护腿两笔子单尝试，旧子单与 trigger 键脱节。

    修复（租约复用，无需新列/迁移）：recover 保留键；`_claim` 见列上仍有键则
    复用同键同 `fire_seq`，`_fire` 回写带 (fire_seq, key) 认领令牌条件更新。
    时序全部由直接调用编排，不用 sleep 碰运气：
    ① 认领（seq=1, K1）→ firing；
    ② now 推过 `FIRE_CLAIM_TIMEOUT_SECONDS` 跑 `_recover`：查无子单 → armed，
       断言列上仍保留 K1；
    ③ 「慢尝试」此时才完成：用①的 claimed 对象跑 `_fire` → 子单 #1（K1）落库；
       回写被 firing/令牌守卫跳过（腿已 armed，不能被迟到回写劫持）；
    ④ 新一轮 `_claim` + `_fire`：修复版复用 K1 → place_order 幂等回放命中 #1，
       腿 child_live 且 `child_order_id` 指向 #1；
       基线在此处 fire_seq=2/K2 → 落下第二笔卖单（本用例先在
       `claimed2.fire_seq == 1` 断言处红，注入移除后仍会在订单计数处红）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    # 200 股可卖：基线的第二笔尝试也不会因「可卖不足」被拒，红得干净。
    await _seed_position(account_id, qty=200)
    async with session_scope() as session:
        leg = await SqlTradingRepository(session).add_trigger(_lonely_leg(account_id))
    assert leg.id is not None
    trigger_id = leg.id

    try:
        engine = _plain_engine()
        async with session_scope() as session:
            trigger = await SqlTradingRepository(session).get_trigger(trigger_id)
        claimed = await engine._claim(trigger, _quote(), NOW)
        assert claimed is not None
        expected_key = f"protect:{trigger_id}:1"
        assert (claimed.fire_seq, claimed.child_idempotency_key) == (1, expected_key)

        later = NOW + timedelta(seconds=FIRE_CLAIM_TIMEOUT_SECONDS + 1)
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            recover_summary = TriggerRunSummary()
            await engine._recover(repo, later, recover_summary)
            await repo.commit()
        assert recover_summary.recovered == 1
        status, _retry, child_id, seq = await _trigger_state(trigger_id)
        assert status == "armed", status
        assert seq == 1, "recover 本身不得推进 fire_seq"
        async with session_scope() as session:
            kept_key = (
                await session.execute(
                    text(
                        "select child_idempotency_key from oms_order_trigger"
                        " where id = :tid"
                    ),
                    {"tid": trigger_id},
                )
            ).scalar_one()
        assert kept_key == expected_key, "recover 退回 armed 必须保留幂等键（租约）"

        # ③ 慢尝试迟到落单：子单 #1 落库；迟到回写不得劫持已退回 armed 的腿。
        late_summary = TriggerRunSummary()
        await engine._fire(claimed, Decimal("9.00"), later, late_summary)
        status, _retry, child_id, _seq = await _trigger_state(trigger_id)
        assert status == "armed", f"迟到回写劫持了已退回 armed 的腿：{status}"
        assert child_id is None
        async with session_scope() as session:
            late_child = (
                await session.execute(
                    text(
                        "select id from oms_order"
                        " where parent_trigger_id = :tid"
                    ),
                    {"tid": trigger_id},
                )
            ).scalar_one()
        assert late_child is not None, "慢尝试的子单应已落库"

        # ④ 新一轮认领：复用同键同 seq；下单幂等回放合并旧子单。
        async with session_scope() as session:
            trigger = await SqlTradingRepository(session).get_trigger(trigger_id)
        claimed2 = await engine._claim(trigger, _quote(), later)
        assert claimed2 is not None
        assert claimed2.fire_seq == 1, (
            f"recover 后重认领应复用旧尝试令牌，实际 fire_seq={claimed2.fire_seq}"
            "（基线在此红：换新键）"
        )
        assert claimed2.child_idempotency_key == expected_key
        fire_summary = TriggerRunSummary()
        await engine._fire(claimed2, Decimal("9.00"), later, fire_summary)

        async with session_scope() as session:
            children = (
                await session.execute(
                    text(
                        "select id from oms_order"
                        " where parent_trigger_id = :tid"
                    ),
                    {"tid": trigger_id},
                )
            ).all()
        assert len(children) == 1, (
            f"同一保护腿出现 {len(children)} 笔子单尝试（应幂等合并为一笔）"
        )
        status, _retry, child_id, _seq = await _trigger_state(trigger_id)
        assert status == "child_live", status
        assert child_id == children[0][0], (
            "trigger 记录的 child_order_id 必须与实际落库子单一致"
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_recover_terminal_child_resumes_oco_sibling() -> None:
    """A1 第 3 轮 P2-2：超时恢复的「子单已撤/废」分支必须按 `on_child_terminal` 口径收兄弟腿。

    基线缺陷：`_claim` 认领时把 OCO 兄弟腿置 `paused`；`_recover_one` 的
    死子单分支只 `save_trigger`（本腿回 armed/超次数 rejected），漏了
    `protection.resume_siblings`——引擎只扫 armed，兄弟腿永远停在 paused。
    `protection.release_claim` docstring 自己写明「否则 OCO 兄弟腿会停在
    paused」，这是已声明不变量在恢复路径失守。
    红（修复前）：本腿回 armed 后兄弟腿状态仍是 "paused"，核心断言红。
    绿（修复后）：兄弟腿回 armed；第二轮 recover 腿已非 firing，幂等不再
    改动状态/重试计数。锁口径：恢复要写兄弟腿行，必须与认领/清算同序先持
    账户 advisory（拿不到本轮跳过、下一轮再来）——本用例 advisory 空闲，
    不构成窗口。变异守卫：删掉 `_recover_one` 里的 `resume_siblings` → 红。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=200)
    stop_id, profit_id = await _seed_oco(account_id)
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            stop = await SqlTradingRepository(session).get_trigger(stop_id)
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        expected_key = f"protect:{stop_id}:1"
        assert claimed.child_idempotency_key == expected_key
        assert (await _trigger_state(profit_id))[0] == "paused", "认领后兄弟腿应先 paused"

        # 死子单：幂等键与本轮认领一致、状态已是终态 cancelled——模拟「认领后
        # 崩溃，子单已落库并被撤/废」的恢复输入。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            await repo.add_order(
                Order(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    price=Decimal("9.00"),
                    qty=100,
                    status=OrderStatus.CANCELLED,
                    reason="A1 P2-2 死子单",
                    idempotency_key=expected_key,
                    submitted_at=NOW,
                    cancelled_at=NOW,
                    origin="risk_trigger",
                    parent_trigger_id=stop_id,
                    priority=10,
                )
            )
            await session.commit()

        later = NOW + timedelta(seconds=FIRE_CLAIM_TIMEOUT_SECONDS + 1)
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            summary = TriggerRunSummary()
            await engine._recover(repo, later, summary)
            await repo.commit()
        assert summary.recovered == 1, summary.as_dict()

        status, retry, child_id, _seq = await _trigger_state(stop_id)
        assert status == "armed", status
        assert retry == 1, "死子单恢复与正常终态一致消耗一次重试"
        assert child_id is not None, "恢复应回填 child_order_id"
        # P2-2 核心断言：兄弟腿必须随恢复收口回 armed。
        assert (await _trigger_state(profit_id))[0] == "armed", (
            "恢复路径死子单分支漏 resume_siblings，OCO 兄弟腿永久停在 paused"
        )

        # 重入幂等：腿已非 firing，第二轮 recover 不再改任何状态。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            again = TriggerRunSummary()
            await engine._recover(repo, later + timedelta(seconds=1), again)
            await repo.commit()
        assert again.recovered == 0, again.as_dict()
        status2, retry2, _c, _s = await _trigger_state(stop_id)
        assert (status2, retry2) == ("armed", 1)
        assert (await _trigger_state(profit_id))[0] == "armed"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _CountingLockRepo(SqlTradingRepository):
    """记录本事务 `try_lock_account` 的实际调用次数（A1 第 6 轮 P2-② 探针）。

    重放路径的 place_order 在取 advisory 之前早返回（第 7 轮 A7-1 口径订正：正常
    路径也在 `orders.py` 尾部 commit 后释放事务级锁，回到回写区时同样不持锁）；
    所以重放事务里计数为 0 = 回写发生在无锁状态下。沿用本文件
    `_ReleaseAdvisoryOnBusyRepo`/`_CancelBeforeWritebackRepo` 的覆写探针手法。
    """

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.lock_calls = 0

    async def try_lock_account(self, account_id):
        self.lock_calls += 1
        return await super().try_lock_account(account_id)


def _counting_engine() -> tuple[TriggerEngine, list[_CountingLockRepo]]:
    created: list[_CountingLockRepo] = []

    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            repo = _CountingLockRepo(session)
            created.append(repo)
            yield repo

    return TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings()), created


async def _seed_dead_child(
    account_id: uuid.UUID,
    stop_id: int,
    key: str,
    *,
    filled: bool,
) -> int:
    """种一张与本腿本轮认领令牌同键的旧尝试子单（迟到提交形态）。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        child = await repo.add_order(
            Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("9.00"),
                qty=100,
                status=OrderStatus.FILLED if filled else OrderStatus.CANCELLED,
                filled_qty=100 if filled else 0,
                filled_amount=Decimal("900.00") if filled else Decimal("0.00"),
                reason="A1 第 6 轮 P2-① 迟到终态子单" if filled else "A1 第 6 轮 P2-① 死子单",
                idempotency_key=key,
                submitted_at=NOW,
                filled_at=NOW if filled else None,
                cancelled_at=None if filled else NOW,
                origin="risk_trigger",
                parent_trigger_id=stop_id,
                priority=10,
            )
        )
        await session.commit()
    assert child.id is not None
    return child.id


async def _trigger_key(trigger_id: int) -> str | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "select child_idempotency_key from oms_order_trigger where id = :tid"
                ),
                {"tid": trigger_id},
            )
        ).scalar_one()


async def test_fire_replay_filled_child_waits_for_account_advisory() -> None:
    """A1 第 6 轮 P2-①/②：幂等重放到已成交子单，回写必须在账户 advisory 内进行。

    基线缺陷：重放路径走 `orders.py` place_order 取账户 advisory **之前**的幂等
    早返回（`_fire` 里 fact_status=filled/cancelled 即此形态），本事务不持账户锁，
    :579 起却直接 `get_trigger_for_update` 回写——cancelled 分支更要经
    `on_child_terminal → resume_siblings` 跨兄弟腿写多行，违反 §4 锁顺序表
    「先 advisory 再行锁」的不变量（filled 分支单行、同批统一口径，防后续
    在该分支加跨腿写时无声破约）。

    变异守卫（先红，回退修复即可复现）：
    ① busy 段——别会话持 advisory 时基线仍把腿写成 filled（应保持 firing）；
    ② 自由段——基线重放事务内 `try_lock_account` 计数为 0。

    修复后：busy 段以 `account.busy` 跳过本轮、本腿/兄弟腿/子单数零变化；释放后
    重跑重放 → FILLED、reserved=0、child_order_id 指向重放子单、不出第二张子单、
    兄弟腿不动（filled 收口不 resume——OCO 兄弟收口归成交结算路径）、计数 ≥1。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)

    try:
        engine = _plain_engine()
        async with session_scope() as session:
            stop = await SqlTradingRepository(session).get_trigger(stop_id)
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        expected_key = f"protect:{stop_id}:1"
        assert claimed.child_idempotency_key == expected_key
        assert (await _trigger_state(profit_id))[0] == "paused"
        child_id = await _seed_dead_child(account_id, stop_id, expected_key, filled=True)

        # ① busy 段：advisory 被占，重放回写必须整体跳过（保持 firing）。
        held = asyncio.Event()
        release = asyncio.Event()
        holder = asyncio.create_task(
            _hold_advisory(account_id, held=held, release=release)
        )
        await asyncio.wait_for(held.wait(), timeout=10)
        busy_summary = TriggerRunSummary()
        await engine._fire(claimed, Decimal("9.00"), NOW, busy_summary)
        release.set()
        await asyncio.wait_for(holder, timeout=10)
        status, retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "firing", f"advisory 被占时重放仍回写了腿：{status}（基线在此红）"
        assert retry == 0 and child_ref is None
        assert (await _trigger_state(profit_id))[0] == "paused", "busy 轮不得碰兄弟腿"
        assert busy_summary.blocked == 1, busy_summary.as_dict()
        assert any("account.busy" in gap for gap in busy_summary.gaps), busy_summary.gaps

        # ② 自由段：重放回写发生在取到 advisory 的事务内，收口形态正确。
        counting_engine, repos = _counting_engine()
        free_summary = TriggerRunSummary()
        await counting_engine._fire(claimed, Decimal("9.00"), NOW, free_summary)
        assert any(r.lock_calls >= 1 for r in repos), (
            "重放回写事务未取账户 advisory（基线在此红：计数为 0）"
        )
        status, retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "filled", status
        assert child_ref == child_id, "child_order_id 应指向被回放的旧子单"
        assert retry == 0
        async with session_scope() as session:
            reserved = (
                await session.execute(
                    text("select reserved_qty from oms_order_trigger where id = :tid"),
                    {"tid": stop_id},
                )
            ).scalar_one()
            n_children = (
                await session.execute(
                    text("select count(*) from oms_order where parent_trigger_id = :tid"),
                    {"tid": stop_id},
                )
            ).scalar_one()
        assert reserved == 0, "filled 收口必须把 reserved 归零"
        assert n_children == 1, f"重放路径又落了一张新子单（{n_children} 张）"
        assert (await _trigger_state(profit_id))[0] == "paused", (
            "filled 收口不动兄弟腿：OCO 互撤归成交结算路径，不在重放分支做"
        )
        assert free_summary.blocked == 0, free_summary.as_dict()
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_fire_replay_cancelled_child_waits_for_account_advisory() -> None:
    """A1 第 6 轮 P2-①/②：重放到已撤/废子单，跨兄弟腿收口前必须取到账户 advisory。

    基线缺陷同 filled 用例；本用例盯的是跨腿那半：cancelled 分支经
    `on_child_terminal → resume_siblings` 写本腿 + 兄弟腿至少两行，无 advisory
    时与「持 advisory 等 trigger 行锁」的认领/清算构成反向边。

    变异守卫（先红）：① busy 段基线把腿写成 armed 且把兄弟腿 resume 回 armed
    （应保持 firing + paused）；② 自由段基线计数为 0。
    修复后：自由段重放 → 本腿回 armed、retry_count+1、幂等键清空（下一轮换新
    键，不复用死单）、child_order_id 置 NULL（`on_child_terminal` 口径）、
    兄弟腿 paused → armed，计数 ≥1。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)

    try:
        engine = _plain_engine()
        async with session_scope() as session:
            stop = await SqlTradingRepository(session).get_trigger(stop_id)
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        expected_key = f"protect:{stop_id}:1"
        assert claimed.child_idempotency_key == expected_key
        assert (await _trigger_state(profit_id))[0] == "paused"
        await _seed_dead_child(account_id, stop_id, expected_key, filled=False)

        # ① busy 段：持锁者在场时不得跨腿写。
        held = asyncio.Event()
        release = asyncio.Event()
        holder = asyncio.create_task(
            _hold_advisory(account_id, held=held, release=release)
        )
        await asyncio.wait_for(held.wait(), timeout=10)
        busy_summary = TriggerRunSummary()
        await engine._fire(claimed, Decimal("9.00"), NOW, busy_summary)
        release.set()
        await asyncio.wait_for(holder, timeout=10)
        status, retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "firing", f"advisory 被占时重放仍跨腿收口：{status}（基线在此红）"
        assert retry == 0 and child_ref is None
        assert (await _trigger_state(profit_id))[0] == "paused", (
            "busy 轮不得 resume 兄弟腿（基线在此红：on_child_terminal 无锁跑完）"
        )
        assert busy_summary.blocked == 1, busy_summary.as_dict()
        assert any("account.busy" in gap for gap in busy_summary.gaps), busy_summary.gaps

        # ② 自由段：advisory 内完成跨腿收口。
        counting_engine, repos = _counting_engine()
        free_summary = TriggerRunSummary()
        await counting_engine._fire(claimed, Decimal("9.00"), NOW, free_summary)
        assert any(r.lock_calls >= 1 for r in repos), (
            "跨腿收口事务未取账户 advisory（基线在此红：计数为 0）"
        )
        status, retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "armed", status
        assert retry == 1, "死子单重放与正常终态一致消耗一次重试"
        assert child_ref is None, "on_child_terminal 口径：回 armed 时清 child_order_id"
        assert await _trigger_key(stop_id) is None, "必须清幂等键，下一轮换新键出新单"
        assert (await _trigger_state(profit_id))[0] == "armed", "兄弟腿必须随收口 resume"
        assert free_summary.blocked == 0, free_summary.as_dict()
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _PostCommitContentionRepo(SqlTradingRepository):
    """第 7 轮 A7-1 探针：在 `_fire` 内 place_order 提交完成的瞬间挂入账户锁竞争。

    事务级 advisory 随 `orders.py` 的 commit 释放，评审要复现的正是「子单已提交、
    trigger 回写尚未发生」窗口内锁被他人占用。钩子只挂第一次 commit（即子单提交）：
    此时持锁者尚未进场，place_order 自身的 `try_lock_account` 不受影响；`_fire`
    末尾的提交也不受影响。等 `held` 置位（advisory 已实际占到）才把 `_fire` 放回
    回写区，保证竞争窗口覆盖取锁点。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        account_id: uuid.UUID,
        held: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._account_id = account_id
        self._held = held
        self._release = release
        self._armed = True
        self.holder_task: asyncio.Task | None = None

    async def commit(self):
        await super().commit()
        if self._armed:
            self._armed = False
            self.holder_task = asyncio.create_task(
                _hold_advisory(
                    self._account_id, held=self._held, release=self._release
                )
            )
            await asyncio.wait_for(self._held.wait(), timeout=10)


def _post_commit_contention_engine(
    account_id: uuid.UUID,
    *,
    held: asyncio.Event,
    release: asyncio.Event,
) -> tuple[TriggerEngine, list[_PostCommitContentionRepo]]:
    created: list[_PostCommitContentionRepo] = []

    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            repo = _PostCommitContentionRepo(
                session, account_id=account_id, held=held, release=release
            )
            created.append(repo)
            yield repo

    return (
        TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings()),
        created,
    )


async def test_fire_normal_committed_child_writes_back_despite_advisory_busy() -> None:
    """第 7 轮 A7-1：正常下单已提交后的回写不得挂到账户 advisory 竞争上。

    基线缺陷（第 6 轮 P2-① 引入）：`_fire` 成功回写区统一先取 advisory，也罩住了
    正常新下单一支——place_order 提交子单时事务级 advisory 已释放，此刻锁被别的
    会话占用就把整轮回写跳过：子单已进队列，腿却停在 `firing`、无 `child_order_id`
    也无 `trading.order_triggered` 事件，只能等 `_recover_one` 按 30s 认领超时补发
    （评审探针实测 blocked=1，约 30s + 至多一个 matcher 周期才自愈）。

    变异守卫（先红，回退修复即可复现）：把取锁条件改回无条件 → 本用例红
    `'firing' == 'child_live'`、事件数 0。修复后（取锁收窄到 `duplicate` 重放）：
    正常路径 fact=submitted 的单行叶子回写 + 事件同轮落地；两条 replay 用例与
    锁序套件不受影响（重放 busy 段仍是零写入契约）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)

    held = asyncio.Event()
    release = asyncio.Event()
    repos: list[_PostCommitContentionRepo] = []
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            stop = await SqlTradingRepository(session).get_trigger(stop_id)
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        assert (await _trigger_state(profit_id))[0] == "paused"

        contention_engine, repos = _post_commit_contention_engine(
            account_id, held=held, release=release
        )
        summary = TriggerRunSummary()
        await contention_engine._fire(claimed, Decimal("9.00"), NOW, summary)

        # 子单确已随 place_order 的事务提交——这是探针窗口的成立前提。
        async with session_scope() as session:
            child_states = list(
                (
                    await session.execute(
                        text(
                            "select status from oms_order"
                            " where parent_trigger_id = :tid"
                        ),
                        {"tid": stop_id},
                    )
                ).scalars()
            )
        assert child_states == ["submitted"], child_states

        status, retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "child_live", (
            f"账户锁被占时正常回写仍被挂起：{status}（基线在此红）"
        )
        assert child_ref is not None, "child_order_id 未回写（基线在此红）"
        assert retry == 0
        assert summary.blocked == 0, summary.as_dict()
        assert (
            await _event_count(account_id, "trading.order_triggered")
        ) == 1, "正常回写轮未投 order_triggered 事件（基线在此红）"
        assert (await _trigger_state(profit_id))[0] == "paused", (
            "child_live 回写不动兄弟腿：OCO 互撤归成交结算路径"
        )
    finally:
        release.set()
        for repo in repos:
            if repo.holder_task is not None:
                await asyncio.wait_for(repo.holder_task, timeout=10)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


class _LookupBarrierRepo(SqlTradingRepository):
    """第 9 轮 G9-1 探针：冻结对方会话在「反查完毕、提交之前」。

    `get_trigger_by_child_order` 反查发生在腿的 `child_order_id` 尚未回写落库
    的窗口内——只能查到 None，保护联动（`on_child_fill` / `on_child_terminal`）
    整条跳过。信号发出后等主流程 `_fire` 的回写事务提交完再返回，让对方的
    终态提交恰好落在我们的回写窗口之后，复现真实交错而不是串行假象。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        looked: asyncio.Event,
        proceed: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._looked = looked
        self._proceed = proceed
        self._signalled = False

    async def get_trigger_by_child_order(self, child_order_id: int):
        found = await super().get_trigger_by_child_order(child_order_id)
        if not self._signalled:
            self._signalled = True
            assert found is None, "反查窗口未成立：腿已回写 child_order_id"
            self._looked.set()
            await asyncio.wait_for(self._proceed.wait(), timeout=10)
        return found


class _ChildTerminalRaceRepo(SqlTradingRepository):
    """子单提交完成的瞬间起「对方会话终结子单」任务，并等它撞进反查窗口。

    钩子只挂第一次 commit（即 `place_order` 的子单提交）：此后事务级 advisory
    已随提交释放，对方会话拿得到锁；主流程随后继续回写区，被 `_LookupBarrierRepo`
    卡在反查点——精确落在「对方反查完毕、提交之前」。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        trigger_id: int,
        other,
        looked: asyncio.Event,
        proceed: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._trigger_id = trigger_id
        self._other = other
        self._looked = looked
        self._proceed = proceed
        self._armed = True
        self.task: asyncio.Task | None = None

    async def commit(self):
        await super().commit()
        if self._armed:
            self._armed = False
            child_order_id = (
                await self.session.execute(
                    text(
                        "select id from oms_order where parent_trigger_id = :tid"
                    ),
                    {"tid": self._trigger_id},
                )
            ).scalar_one()
            self.task = asyncio.create_task(
                self._other(child_order_id, self._looked, self._proceed)
            )
            await asyncio.wait_for(self._looked.wait(), timeout=10)


def _child_terminal_race_engine(
    trigger_id: int,
    *,
    other,
    looked: asyncio.Event,
    proceed: asyncio.Event,
) -> tuple[TriggerEngine, list[_ChildTerminalRaceRepo]]:
    created: list[_ChildTerminalRaceRepo] = []

    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            repo = _ChildTerminalRaceRepo(
                session,
                trigger_id=trigger_id,
                other=other,
                looked=looked,
                proceed=proceed,
            )
            created.append(repo)
            yield repo

    return (
        TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings()),
        created,
    )


async def test_child_fill_in_writeback_window_is_reconciled_by_recover() -> None:
    """第 9 轮 G9-1（甲）：另一会话在我们回写前完成全成交，腿必须由 `_recover` 收口。

    基线缺陷：`_fire` 正常回写的事实取 `place_order` 的入队快照（fact 恒
    submitted），期间不重读子单实况；状态+令牌守卫只挡「迟到回写覆盖已推进
    的腿」，挡不住反方向——对方（matcher 独立事务的 `settle_fills`）在
    「child_order_id 未回写」窗口内反查拿不到腿，`on_child_fill` 整条跳过，
    我们随后把腿写成 `child_live` 挂在已成交的子单上；`_recover` 只扫
    `[firing]`，错配成为稳态（预留不清、腿永远停在 child_live）。

    修复后：`_recover` 末尾对 `[child_live]` 做对账扫描（先账户 advisory 再
    行锁，与 `_recover_one` 同序），子单已成交 → 本腿落 `filled`、预留清零、
    保留子单引用（`on_child_terminal` 成交口径），与无竞争路径同一稳态。
    变异守卫（先红）：删掉对账扫描 → 本腿停在 child_live，断言
    `'child_live' == 'filled'` 红。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)

    looked = asyncio.Event()
    proceed = asyncio.Event()
    repos: list[_ChildTerminalRaceRepo] = []
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            stop = await SqlTradingRepository(session).get_trigger(stop_id)
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        assert (await _trigger_state(profit_id))[0] == "paused"

        async def other_fill(child_order_id: int, lk: asyncio.Event, pr: asyncio.Event):
            async with session_scope() as session:
                repo = _LookupBarrierRepo(session, looked=lk, proceed=pr)
                assert await repo.try_lock_account(account_id)
                order = await repo.get_order_for_update(child_order_id)
                assert order is not None
                account = await repo.get_account(account_id, for_update=True)
                assert account is not None
                position = await repo.get_position(account_id, CODE, for_update=True)
                assert position is not None
                plan = plan_fills(
                    side=Side.SELL,
                    limit_price=order.price,
                    remaining_qty=order.remaining_qty,
                    book=_book(),
                )
                assert plan.fills
                await OrderMatcher.settle_fills(
                    repo=repo,
                    order=order,
                    account=account,
                    position=position,
                    plan=plan,
                    quote=_quote(),
                    now=NOW,
                    summary=MatchSummary(),
                    protection_enabled=True,
                    match_type="continuous",
                )
                await repo.commit()

        race_engine, repos = _child_terminal_race_engine(
            stop_id, other=other_fill, looked=looked, proceed=proceed
        )
        summary = TriggerRunSummary()
        await race_engine._fire(claimed, Decimal("9.00"), NOW, summary)
        proceed.set()
        for repo in repos:
            if repo.task is not None:
                await asyncio.wait_for(repo.task, timeout=10)

        # 前提（基线缺陷形态本身）：回写按入队快照落了 child_live，子单已终态。
        status, _retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "child_live", status
        assert child_ref is not None
        async with session_scope() as session:
            child = await SqlTradingRepository(session).get_order(child_ref)
        assert child is not None and child.status is OrderStatus.FILLED, (
            "注入前提未成立：子单未在全成交路径落终态"
        )

        recover_summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(
                SqlTradingRepository(session), NOW, recover_summary
            )

        status2, retry2, child_ref2, _seq2 = await _trigger_state(stop_id)
        assert status2 == "filled", (
            f"子单已全成交后腿仍挂在 {status2}：_recover 收不了 child_live 错配"
            "（基线在此红）"
        )
        assert retry2 == 0
        assert child_ref2 == child_ref, "filled 收口保留子单引用（on_child_terminal 口径）"
        assert recover_summary.recovered == 1, recover_summary.as_dict()
        assert recover_summary.blocked == 0, recover_summary.as_dict()
        async with session_scope() as session:
            reserved = (
                await session.execute(
                    text(
                        "select reserved_qty from oms_order_trigger where id = :tid"
                    ),
                    {"tid": stop_id},
                )
            ).scalar_one()
        assert reserved == 0, "成交收口必须清零组预留"
    finally:
        proceed.set()
        for repo in repos:
            if repo.task is not None:
                await asyncio.gather(repo.task, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_child_cancel_in_writeback_window_is_reconciled_by_recover() -> None:
    """第 9 轮 G9-1（乙）：另一会话在我们回写前完成撤单，腿必须由 `_recover` 收口。

    基线缺陷同甲：对方 `cancel_order_locked(protection_enabled=True)` 的反查落在
    「child_order_id 未回写」窗口内拿不到腿 → `on_child_terminal` 跳过——本腿
    不回 armed 重试、不清幂等键、`resume_siblings` 不执行，兄弟腿永久停在
    `paused`；我们随后仍按入队快照把腿写成 `child_live` 挂在已撤子单上。

    修复后：`_recover` 的 child_live 对账扫描按 `on_child_terminal` 既有口径收口
    ——回 armed、retry_count+1、清 child_order_id/幂等键、兄弟腿 resume 回 armed，
    与无竞争路径同一稳态。变异守卫（先红）：删掉对账扫描 → 本腿停在 child_live、
    兄弟腿停在 paused，两条断言均红。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)

    looked = asyncio.Event()
    proceed = asyncio.Event()
    repos: list[_ChildTerminalRaceRepo] = []
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            stop = await SqlTradingRepository(session).get_trigger(stop_id)
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        assert (await _trigger_state(profit_id))[0] == "paused"

        async def other_cancel(
            child_order_id: int, lk: asyncio.Event, pr: asyncio.Event
        ) -> None:
            async with session_scope() as session:
                repo = _LookupBarrierRepo(session, looked=lk, proceed=pr)
                assert await repo.try_lock_account(account_id)
                order = await repo.get_order_for_update(child_order_id)
                assert order is not None
                account = await repo.get_account(account_id, for_update=True)
                assert account is not None
                await cancel_order_locked(
                    repo,
                    order,
                    account,
                    now=NOW,
                    protection_enabled=True,
                )
                await repo.commit()

        race_engine, repos = _child_terminal_race_engine(
            stop_id, other=other_cancel, looked=looked, proceed=proceed
        )
        summary = TriggerRunSummary()
        await race_engine._fire(claimed, Decimal("9.00"), NOW, summary)
        proceed.set()
        for repo in repos:
            if repo.task is not None:
                await asyncio.wait_for(repo.task, timeout=10)

        status, _retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "child_live", status
        assert child_ref is not None
        async with session_scope() as session:
            child = await SqlTradingRepository(session).get_order(child_ref)
        assert child is not None and child.status is OrderStatus.CANCELLED, (
            "注入前提未成立：子单未在撤单路径落终态"
        )
        # 撤单方反查不到腿：兄弟腿此时仍应停在 paused（基线缺陷形态）。
        assert (await _trigger_state(profit_id))[0] == "paused", (
            "反查窗口内 on_child_terminal 被跳过：兄弟腿不该已被 resume"
        )

        recover_summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(
                SqlTradingRepository(session), NOW, recover_summary
            )

        status2, retry2, child_ref2, _seq2 = await _trigger_state(stop_id)
        assert status2 == "armed", (
            f"子单已撤后腿仍挂在 {status2}：_recover 收不了 child_live 错配"
            "（基线在此红）"
        )
        assert retry2 == 1, "死子单收口与正常终态一致消耗一次重试"
        assert child_ref2 is None, "回 armed 必须清 child_order_id（on_child_terminal 口径）"
        assert await _trigger_key(stop_id) is None, "必须清幂等键，下一轮换新键出新单"
        assert (await _trigger_state(profit_id))[0] == "armed", (
            "兄弟腿必须随收口 resume（基线在此红：永远停在 paused）"
        )
        assert recover_summary.recovered == 1, recover_summary.as_dict()
        assert recover_summary.blocked == 0, recover_summary.as_dict()
    finally:
        proceed.set()
        for repo in repos:
            if repo.task is not None:
                await asyncio.gather(repo.task, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
