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
from dataclasses import replace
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
from app.trading.domain.models import (
    BookLevel,
    BookView,
    MatchSummary,
    Order,
    OrderStatus,
)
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
    TODAY,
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


# ---------------------------------------------------------------------------
# 第 11 轮 G11-1 / G11-2 / G11-3：child_live 对账扫描的候选集、预留校正与计数口径
# ---------------------------------------------------------------------------

#: `_reconcile_live_legs` 的单轮候选上限。这里本地写死而不 import 引擎常量：红跑
#: 阶段被评头（`b58fcd78`）还没有该常量，import 会让整文件在收集期报错，
#: 拿不到「断言级」的红。数值与 `trigger_engine.CHILD_LIVE_RECONCILE_LIMIT` 同值。
_SCAN_WINDOW = 50
#: `reconcile_position` 的取数窗口上限（与 `protection.py` 的
#: `_RECONCILE_WINDOW_LIMIT` 同值；不导入私有常量，保证「基线旧码 + 本用例」
#: 的注入跑能正常收集（A1 第 13 轮 A13-1））。
_RECONCILE_WINDOW = 200


def _shallow_book(depth: int) -> BookView:
    """买盘只有 `depth` 股的盘口：卖单吃不完委托量 → 部分成交（`partial`）。"""
    return BookView(
        code="600000",
        bids=(BookLevel(Decimal("9.99"), depth),),
        asks=(BookLevel(Decimal("10.00"), 1000),),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


async def _seed_child_live_legs(
    account_id: uuid.UUID,
    count: int,
    *,
    child_status: OrderStatus,
    reserved: int = 100,
    filled_qty: int = 0,
) -> list[int]:
    """批量种 `count` 条 `child_live` 腿（各自带一张子单），不经引擎认领/下单。

    用于构造「扫描窗口被占满」的前缀：`child_status` 在途 = 无须收口的正常稳态腿，
    `child_status` 终态 = 真正需要被扫描收口的错配腿。按调用顺序自增 id。
    """
    ids: list[int] = []
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        for _ in range(count):
            child = await repo.add_order(
                Order(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    price=Decimal("9.00"),
                    qty=100,
                    status=child_status,
                    filled_qty=filled_qty,
                    filled_amount=Decimal("9.99") * filled_qty,
                    reason="A1 第 11 轮 G11-1 探针子单",
                    idempotency_key=f"probe:{uuid.uuid4()}",
                    submitted_at=NOW,
                    filled_at=NOW if child_status is OrderStatus.FILLED else None,
                    cancelled_at=NOW if child_status is OrderStatus.CANCELLED else None,
                    origin="risk_trigger",
                    priority=10,
                )
            )
            leg = await repo.add_trigger(
                OrderTrigger(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    kind=TriggerKind.STOP_LOSS,
                    status=TriggerStatus.CHILD_LIVE,
                    qty=100,
                    reserved_qty=reserved,
                    trigger_spec={"field": "price", "op": "lte", "value": "9.00"},
                    action_spec={"type": "order", "price": "market", "qty": 100},
                    child_order_id=child.id,
                    child_idempotency_key=f"protect:probe:{uuid.uuid4()}",
                    fire_seq=1,
                    armed_at=NOW,
                    triggered_at=NOW,
                )
            )
            assert child.id is not None and leg.id is not None
            ids.append(leg.id)
    return ids


async def _leg_reserved(trigger_id: int) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text("select reserved_qty from oms_order_trigger where id = :tid"),
                {"tid": trigger_id},
            )
        ).scalar_one()


async def _leg_block_reason(trigger_id: int) -> str | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text("select last_block_reason from oms_order_trigger where id = :tid"),
                {"tid": trigger_id},
            )
        ).scalar_one()


async def _position_qty_total(account_id: uuid.UUID) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "select qty_total from oms_position"
                    " where account_id = :aid and code = :code"
                ),
                {"aid": account_id, "code": CODE},
            )
        ).scalar_one_or_none() or 0


class _FailOnCommitRepo(SqlTradingRepository):
    """`commit()` 直接抛错：模拟恢复批次落库失败（第 11 轮 G11-3 注入点）。

    注入位置在「终态回写已 flush、事务未提交」之后——回滚会把写全部撤销，
    汇总计数却已经在 `summary.recovered` 里留着，与第 4 轮 P2-C 同形。
    """

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.commit_attempts = 0

    async def commit(self):
        self.commit_attempts += 1
        raise RuntimeError("injected commit failure (A1 第 11 轮 G11-3)")


def _repo_class_engine(repo_cls) -> TriggerEngine:
    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            yield repo_cls(session)

    return TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings())


async def test_child_live_scan_reaches_leg_beyond_the_healthy_prefix() -> None:
    """第 11 轮 G11-1（甲）：50 条「child_live + 子单在途」的正常稳态腿不得饿死第 51 条已终态腿。

    基线缺陷：`_reconcile_live_legs` 的候选来自
    `list_triggers_by_status([CHILD_LIVE], limit=50)`——`ORDER BY id ASC + LIMIT 50`
    之后才在 Python 侧逐条过滤掉「子单仍在途」的腿。而 child_live + 子单在途正是
    保护腿的**正常稳态**（子单挂在盘口等成交），这批行的 id 恒排在前面，每轮窗口
    都被它们占满 → id 更晚的「子单已终态、真正需要收口」的腿永远进不了候选集，
    第 9 轮承诺的「最迟一个恢复周期收敛」不成立，错配成为永久稳态。

    变异守卫（改回旧查询应变红）：候选查询退回
    `list_triggers_by_status([CHILD_LIVE], limit=50)` → 第 51 条腿停在 child_live，
    断言 `'child_live' == 'filled'` 红。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    try:
        healthy = await _seed_child_live_legs(
            account_id, _SCAN_WINDOW, child_status=OrderStatus.SUBMITTED
        )
        (needy,) = await _seed_child_live_legs(
            account_id, 1, child_status=OrderStatus.FILLED, filled_qty=100
        )
        assert needy > max(healthy), "探针腿必须排在窗口之后（id 更大）"

        engine = _plain_engine()
        summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, summary)

        status, _retry, _child, _seq = await _trigger_state(needy)
        assert status == "filled", (
            f"id 排在 50 条在途腿之后的终态腿没被扫到（停在 {status}）："
            "候选集被定长前缀饿死（基线在此红）"
        )
        assert summary.recovered == 1, summary.as_dict()
        # 在途腿不受牵连：本次扫描只收终态错配，不改正常稳态腿。
        for leg_id in healthy:
            assert (await _trigger_state(leg_id))[0] == "child_live", leg_id
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_child_live_scan_rotates_past_blocked_head() -> None:
    """第 11 轮 G11-1（乙）：首批账户锁忙（整窗被占）时，后面的腿必须被轮转扫到，且截断要留痕。

    基线缺陷同甲，且更进一步：即使把过滤下推、窗口里只剩「待收口」的腿，只要单轮
    取满上限，`ORDER BY id ASC` 的定长前缀仍会把排在前面的「账户 advisory 被占 →
    本轮跳过」的腿反复算进窗口，尾部永远进不来。修法要同时给轮转（游标推到批尾、
    下一轮从之后接着扫，扫到尾再回绕）和可观测信号（取满上限记 gap + health 计数）。

    变异守卫与首红的映射（A1 第 13 轮 A13-8 三条注入现跑，命令与日志登记在
    `docs/changelog.md` 第 13 轮段）：
    ① 候选查询退回定长前缀（回 `list_triggers_by_status([CHILD_LIVE], limit=50)`，
    游标参数随之下线）→ 本用例首红落在**下方尾腿收口断言**（`child_live != filled`），
    甲用例首红落在其「终态腿没被扫到」断言——「第 51 条腿永不被扫」在两用例都成立，
    红的断言位置不同；
    ② 只撤游标轮转、保留下推与 capped 留痕（取候选时 `after_id` 恒置空）→
    本用例首红同样落在**下方尾腿收口断言**（旧句「断言 `still child_live != filled`
    红」对这一形成立）；
    ③ 完整回退 `b58fcd78`（无下推、无轮转、也无 capped 留痕）→ 首红落在**上一段
    的 capped 留痕断言**（「截断必须留痕」），被引尾腿消息串在该基线日志零出现
    ——第 11 轮 changelog/PR 转录的「基线红」正是这一形，原文错把首红记到尾腿断言
    （A1 第 13 轮 A13-6 订正）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    blocked_account = await _seed_account(principal_id)
    tail_account = await _seed_account(principal_id)
    try:
        blocked_legs = await _seed_child_live_legs(
            blocked_account,
            _SCAN_WINDOW,
            child_status=OrderStatus.FILLED,
            filled_qty=100,
        )
        (tail_leg,) = await _seed_child_live_legs(
            tail_account, 1, child_status=OrderStatus.FILLED, filled_qty=100
        )
        assert tail_leg > max(blocked_legs)

        engine = _plain_engine()
        held = asyncio.Event()
        release = asyncio.Event()
        holder = asyncio.create_task(
            _hold_advisory(blocked_account, held=held, release=release)
        )
        round1 = TriggerRunSummary()
        try:
            await asyncio.wait_for(held.wait(), timeout=10)
            async with session_scope() as session:
                await engine._recover(SqlTradingRepository(session), NOW, round1)
            # 首批整窗被占：本轮只累加 blocked，尾腿仍未收口（基线与修复后同形）。
            assert round1.blocked == _SCAN_WINDOW, round1.as_dict()
            assert (await _trigger_state(tail_leg))[0] == "child_live"
            # 截断必须留痕（基线在此红：定长前缀被静默吃掉）。
            assert any("child_live.capped" in gap for gap in round1.gaps), round1.gaps
            health = engine.health(NOW)
            assert health.get("reconcile_capped") == 1, health

            release.set()
            await asyncio.wait_for(holder, timeout=10)
            holder = None

            # 第二轮：游标已推到批尾，尾腿必须被扫到并收口。
            round2 = TriggerRunSummary()
            async with session_scope() as session:
                await engine._recover(SqlTradingRepository(session), NOW, round2)
            assert (await _trigger_state(tail_leg))[0] == "filled", (
                "前 50 条账户锁忙的腿把窗口占满后，尾腿仍进不了候选集"
                "（撤轮转/退定长前缀形态在此先红；完整基线 `b58fcd78` 复跑时"
                "首红在上一段 capped 留痕断言，跑不到本行）"
            )
            assert round2.recovered == 1, round2.as_dict()
            # 本轮没取满上限 → 游标复位，截断记号随之清掉（不留「上上轮还忙」的假信号）。
            assert engine.health(NOW).get("reconcile_capped") == 0
        finally:
            release.set()
            if holder is not None:
                await asyncio.gather(holder, return_exceptions=True)

        # 回绕：游标扫到尾后回到头部，被跳过的那批终态错配腿随后也要收干净。
        round3 = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, round3)
        assert round3.recovered >= _SCAN_WINDOW, round3.as_dict()
        assert (await _trigger_state(blocked_legs[0]))[0] == "filled"
        assert (await _trigger_state(blocked_legs[-1]))[0] == "filled"
    finally:
        await _cleanup(blocked_account, principal_id, security_inserted=security_inserted)
        await _cleanup(tail_account, principal_id, security_inserted=False)


class _MissedReconcileRepo(SqlTradingRepository):
    """第 11 轮 G11-2 探针：子单提交后先让「别会话部分成交」整笔跑完，再继续我们的回写。

    与第 9 轮的 `_ChildTerminalRaceRepo` 方向相反：那边把对方冻在「反查完毕、提交
    之前」，让**我们**先落 `child_live`——于是对方的 `reconcile_position` 反而看得见
    腿、把预留缩掉。这里要复现的是「腿还停在 `firing` 时部分成交已整笔提交」：
    `reconcile_position` 的取数状态集合是 `[armed, paused, child_live]`
    （`protection.py` 的 `reconcile_position` 里 `list_triggers_by_account` 调用），
    firing 的本腿不在里面，预留因此从没被缩。钩子只挂
    第一次 `commit()`（`place_order` 的子单提交；此后事务级 advisory 已随提交释放，
    对方拿得到锁），等对方整笔结束才返回，回写随后按入队快照把腿落成
    「child_live + 预留 100 + 持仓只剩 60」的超发形态。
    """

    def __init__(self, session: AsyncSession, *, trigger_id: int, other) -> None:
        super().__init__(session)
        self._trigger_id = trigger_id
        self._other = other
        self._armed = True
        self.other_error: Exception | None = None

    async def commit(self):
        await super().commit()
        if not self._armed:
            return
        self._armed = False
        child_order_id = (
            await self.session.execute(
                text("select id from oms_order where parent_trigger_id = :tid"),
                {"tid": self._trigger_id},
            )
        ).scalar_one()
        try:
            await asyncio.wait_for(self._other(child_order_id), timeout=20)
        except Exception as exc:  # noqa: BLE001 - 记下来交用例断言，不在钩子里静默
            self.other_error = exc


def _missed_reconcile_engine(
    trigger_id: int, *, other
) -> tuple[TriggerEngine, list[_MissedReconcileRepo]]:
    created: list[_MissedReconcileRepo] = []

    @asynccontextmanager
    async def scope():
        async with session_scope() as session:
            repo = _MissedReconcileRepo(session, trigger_id=trigger_id, other=other)
            created.append(repo)
            yield repo

    return (
        TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings()),
        created,
    )


async def _race_partial_fill(account_id: uuid.UUID, stop_id: int) -> int:
    """跑一次「腿仍 firing 时别会话部分成交子单」的交错，返回子单 id。

    交错成立的前提在用例里逐条钉住：子单落 `partial`（已成交 40）、本腿仍带着
    下单时的预留 100 被回写成 `child_live`、持仓只剩 60——即「预留 > 余仓」的
    不变式违反已经真实落库，后面所有断言都发生在这个事实上。
    """
    async def other_partial_fill(child_order_id: int) -> None:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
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
                book=_shallow_book(40),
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

    async with session_scope() as session:
        stop = await SqlTradingRepository(session).get_trigger(stop_id)
    claimed = await _plain_engine()._claim(stop, _quote(), NOW)
    assert claimed is not None

    race_engine, repos = _missed_reconcile_engine(stop_id, other=other_partial_fill)
    await race_engine._fire(claimed, Decimal("9.00"), NOW, TriggerRunSummary())
    assert repos and repos[0].other_error is None, repos[0].other_error

    status, _retry, child_ref, _seq = await _trigger_state(stop_id)
    assert status == "child_live", f"交错前提未成立：腿停在 {status}"
    assert child_ref is not None
    async with session_scope() as session:
        child = await SqlTradingRepository(session).get_order(child_ref)
    assert child is not None and child.status is OrderStatus.PARTIAL, (
        "注入前提未成立：子单未落 partial"
    )
    assert child.filled_qty == 40, f"注入前提未成立：已成交量 {child.filled_qty}"
    assert await _leg_reserved(stop_id) == 100, (
        "注入前提未成立：firing 窗口里的部分成交应当没缩本腿预留"
    )
    assert await _position_qty_total(account_id) == 60, "交错后持仓应剩 60"
    return child_ref

async def test_partial_fill_then_cancel_rearms_leg_with_reserved_capped_to_remaining() -> None:
    """第 11 轮 G11-2（全链路）：部分成交 → 撤余量 → 再次评估，回 armed 必须按余仓校正预留。

    基线缺陷：`on_child_terminal` 撤/废分支回 `armed` 时原样保留 `reserved_qty`
    （`protection.py` 的 `on_child_terminal` 撤/废分支），且该路径不经
    `reconcile_position`。当部分成交落在
    腿仍 `firing` 的窗口里（G9-1 那个反查失败窗口），预留从没被缩过 → 撤掉余量后
    腿带着「预留 100 / 余仓 60」回 armed。下一轮评估取 `qty = reserved_qty or qty`
    （`trigger_engine.py` 的 `_evaluate_one`）与 `position.sellable_qty` 比，恒被
    `t1.unsellable`（`domain/trigger.py` 的 T1 可售量判据）拦住——腿永久出不去单，止损/止盈
    保护静默失效，且没有任何状态变化提示。

    变异守卫（还原撤/废分支应变红）：把 `reserved_qty=keep` 去掉 → 预留停在 100，
    断言 `100 == 60` 红，且评估轮 `blocked == 1`、`last_block_reason == t1.unsellable`。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)
    try:
        child_ref = await _race_partial_fill(account_id, stop_id)

        # 撤掉剩余 60（此时 child_order_id 已回写，反查得到腿 → 走 on_child_terminal）。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.try_lock_account(account_id)
            order = await repo.get_order_for_update(child_ref)
            assert order is not None
            account = await repo.get_account(account_id, for_update=True)
            assert account is not None
            await cancel_order_locked(
                repo, order, account, now=NOW, protection_enabled=True
            )
            await repo.commit()

        status, retry, child_ref2, _seq = await _trigger_state(stop_id)
        assert status == "armed", f"撤余量后腿应回 armed（实得 {status}）"
        assert retry == 1 and child_ref2 is None
        reserved = await _leg_reserved(stop_id)
        assert reserved == 60, (
            f"撤/废回 armed 未按余仓校正预留：{reserved} > 余仓 60（基线在此红）"
        )

        # 再次评估：预留已等于余仓，腿必须重新可评估（不再被 t1.unsellable 永拦）。
        async with session_scope() as session:
            inner = SqlTradingRepository(session)
            leg = await inner.get_trigger(stop_id)
            position = await inner.get_position(account_id, CODE)
        assert leg is not None and position is not None
        eval_summary = TriggerRunSummary()
        await _plain_engine()._evaluate_one(leg, position, NOW, eval_summary)
        assert eval_summary.blocked == 0, (
            f"评估轮被拦（基线在此红：超发预留 → t1.unsellable）："
            f"{eval_summary.as_dict()} / last_block_reason="
            f"{await _leg_block_reason(stop_id)}"
        )
        assert await _leg_block_reason(stop_id) != "t1.unsellable"
        assert (await _trigger_state(profit_id))[0] == "armed", "兄弟腿随收口 resume"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_child_live_leg_with_stale_reserved_is_rebalanced_by_scan() -> None:
    """第 11 轮 G11-2（扫描侧）：错过部分成交的 child_live 腿，对账扫描须在账户锁内按余仓重算整组预留。

    基线缺陷：`_reconcile_live_legs` 对「子单仍在途」的腿整体 `continue`、零写入，
    于是「腿 child_live、预留 100、余仓 60」的超发预留会一直挂着——组预留总量超过
    `position.qty_total` 违反 `reconcile_position` docstring 自述的不变式，还会挤掉
    同账户同代码其它组的可用余量（`_ordered_group` 从旧到新分配 remaining）。

    变异守卫应变红：删掉扫描里的 `reconcile_position` 调用 → 预留停在 100，
    断言 `100 == 60` 红；同时兄弟腿（paused，已被 matcher 缩到 60）不受影响。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    stop_id, profit_id = await _seed_oco(account_id)
    try:
        child_ref = await _race_partial_fill(account_id, stop_id)

        engine = _plain_engine()
        summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, summary)

        # 子单仍在途 → 状态与子单引用都不动（只补预留，绝不提前终结活腿）。
        status, _retry, child_ref2, _seq = await _trigger_state(stop_id)
        assert status == "child_live", f"在途子单不得被扫描终结（实得 {status}）"
        assert child_ref2 == child_ref
        reserved = await _leg_reserved(stop_id)
        assert reserved == 60, (
            f"错过部分成交的腿没被按余仓重算预留：{reserved} > 余仓 60（基线在此红）"
        )
        assert summary.recovered == 1, summary.as_dict()
        # 整组口径：同组兄弟腿（paused）一并对齐到余仓。
        assert await _leg_reserved(profit_id) == 60, "整组预留必须一起重算"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_recover_commit_failure_reports_no_uncommitted_recovered() -> None:
    """第 11 轮 G11-3：恢复批次 commit 失败时 `recovered` 不得计数（与第 4 轮 P2-C 同形）。

    基线缺陷：`_recover` 里 `summary.recovered += 1` 发生在 `run_once` 的
    `await repo.commit()` 之前，外层 `except` 只 `summary.errors += 1`、不回退计数
    → 整批回滚（库里什么都没改）之后，health / 日志 / 事件负载向 ops 报「已恢复 N 条」，
    与 `oms_order_trigger` 实况对不上。

    变异守卫（把计数挪回 commit 前应红）：注入点在 `commit()` 本身——断言
    `1 == 0` 红，且腿仍停在 child_live（回滚确实发生）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    try:
        (needy,) = await _seed_child_live_legs(
            account_id, 1, child_status=OrderStatus.FILLED, filled_qty=100
        )
        repos: list[_FailOnCommitRepo] = []

        @asynccontextmanager
        async def scope():
            async with session_scope() as session:
                repo = _FailOnCommitRepo(session)
                repos.append(repo)
                yield repo

        engine = TriggerEngine(scope, FakeMarket(_quote(), _book()), _settings())
        summary = await engine.run_once(NOW)

        assert repos and repos[0].commit_attempts >= 1, "注入点未命中 commit()"
        assert summary.recovered == 0, (
            f"批次回滚后汇总仍报 recovered={summary.recovered}："
            f"计数早于 commit（基线在此红）/{summary.as_dict()}"
        )
        assert summary.errors == 1, summary.as_dict()
        assert (await _trigger_state(needy))[0] == "child_live", "回滚后库内状态不变"
        health = engine.health(NOW)
        assert health["recovered"] == 0, health
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def _seed_armed_legs(
    account_id: uuid.UUID, count: int, *, reserved: int = 100
) -> list[int]:
    """批量种 `count` 条同账户同代码的 `armed` 腿（无子单），用于占满
    `reconcile_position` 的 id 降序取数窗口（A1 第 13 轮 A13-1 探针）。"""
    ids: list[int] = []
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        for _ in range(count):
            leg = await repo.add_trigger(
                OrderTrigger(
                    account_id=account_id,
                    code=CODE,
                    side=Side.SELL,
                    kind=TriggerKind.STOP_LOSS,
                    status=TriggerStatus.ARMED,
                    qty=100,
                    reserved_qty=reserved,
                    trigger_spec={"field": "price", "op": "lte", "value": "9.00"},
                    action_spec={"type": "order", "price": "market", "qty": 100},
                    armed_at=NOW,
                )
            )
            assert leg.id is not None
            ids.append(leg.id)
    return ids


class _NoFocusRowRepo(SqlTradingRepository):
    """探针：定向补取按 id 取不到焦点腿行（模拟补取失败），覆盖判定必须为 False。

    生产不可达路径——引擎调用点此刻持该行行锁，行不会消失；本夹具只为把
    「未覆盖不计数」的守卫钉住（A1 第 13 轮 A13-1 甲/乙取舍里保留的失败出口）。
    """

    def __init__(self, session: AsyncSession, hidden_id: int) -> None:
        super().__init__(session)
        self._hidden_id = hidden_id

    async def get_trigger(self, trigger_id: int):
        if trigger_id == self._hidden_id:
            return None
        return await super().get_trigger(trigger_id)


async def test_child_live_reconcile_focus_leg_outside_window_gets_targeted_fetch() -> None:
    """A1 第 13 轮 A13-1：超发腿落在 `reconcile_position` 200 取数窗口之外时必须被定向补取收口，且「计数=真实回写」。

    基线缺陷：形态 2 分支调 `reconcile_position` 后**无条件** `return True`，
    调用方随即 `summary.recovered += 1`；而取数窗口是账户活跃腿 id 降序前 200
    条（跨代码共享），同账户同代码活跃腿超过 200 条且候选腿 id 落在窗口之外时，
    本腿没有任何写入仍被计一次「恢复」——与第 11 轮 G11-3 刚钉死的「汇总只报
    已提交批次/计数=真实回写」口径相悖（登记残余②的同形截断在计数侧的交互）。

    修法（乙案）：`reconcile_position` 增 `focus_trigger_id`，本腿不在窗口内时
    按 id 定向补取并入重算集合，返回值即覆盖判定；引擎仅在覆盖为真时计数。
    本用例构造 200 条窗口内 armed 腿把焦点腿挤出窗口：改前焦点腿预留停在 100
    （断言 `100 == 60` 红，且 `recovered == 1` 是零写入的假计数）；改后预留被
    收口到余仓 60、计数与回写一致（绿）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=60)
    try:
        (focus,) = await _seed_child_live_legs(
            account_id, 1, child_status=OrderStatus.SUBMITTED, reserved=100
        )
        padded = await _seed_armed_legs(account_id, _RECONCILE_WINDOW)
        assert min(padded) > focus, "补位腿必须全部排在焦点腿之后（id 更大）"

        engine = _plain_engine()
        summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, summary)

        reserved = await _leg_reserved(focus)
        assert reserved == 60, (
            f"焦点腿预留仍为 {reserved}：同账户活跃腿超过 200 条窗口上限时本腿被"
            "挤出 `reconcile_position` 取数集合，基线对它零写入仍计入 recovered"
            "（基线在此红）"
        )
        assert summary.recovered == 1, summary.as_dict()
        # 候选活腿本身不被终结（形态 2 口径），子单引用保留。
        status, _retry, child_ref, _seq = await _trigger_state(focus)
        assert status == "child_live" and child_ref is not None
        # §5.6 联动：焦点腿吃满余仓 60 后，窗口内更晚的 armed 组 `keep==0`
        # 整组落 cancelled——「只改预留、不动状态」只对候选腿成立（A13-2）。
        pad_status, *_ = await _trigger_state(padded[0])
        assert pad_status == "cancelled", (
            f"窗口内其余组未按 §5.6 重算：padded[0]={pad_status}"
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_child_live_reconcile_uncovered_focus_is_not_counted() -> None:
    """A1 第 13 轮 A13-1 失败出口守卫：覆盖判定为 False 时零计数、记 gap。

    由守卫钉住，非可达路径：引擎调用点持焦点腿行锁，定向补取在生产不会
    取不到行；本用例用 `_NoFocusRowRepo` 强行让补取返回 None，验证「未覆盖
    绝不计数」的账目口径（改前无覆盖判定、无条件计数，本用例断言红）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=60)
    try:
        (focus,) = await _seed_child_live_legs(
            account_id, 1, child_status=OrderStatus.SUBMITTED, reserved=100
        )
        await _seed_armed_legs(account_id, _RECONCILE_WINDOW)

        engine = _plain_engine()
        summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(
                _NoFocusRowRepo(session, hidden_id=focus), NOW, summary
            )

        assert summary.recovered == 0, summary.as_dict()
        assert any(
            f"trigger:{focus}:reconcile.uncovered" in gap for gap in summary.gaps
        ), summary.gaps
        assert await _leg_reserved(focus) == 100, "未覆盖时本腿必须零写入"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def _seed_oco_child_live_pair(account_id: uuid.UUID) -> tuple[int, int, uuid.UUID]:
    """种一对同 OCO 组、都带超发预留 100 的腿（A1 第 15 轮 A15-1 探针夹具）。

    形态取自第 11 轮 G11-2 的真实交错结果：`stop` 已回写成 `child_live`（子单在途、
    部分成交落在它仍 `firing` 的窗口里，预留从没被缩过），`profit` 停在 `paused`
    （认领时被 `pause_siblings` 按住，预留仍是绑定时的 100）。两腿先落库、id 排在
    补位腿之前，因此会**一起**被 `reconcile_position` 的 id 降序 200 窗口挤出。
    返回 `(stop_id, profit_id, oco_group)`。
    """
    group = uuid.uuid4()
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        child = await repo.add_order(
            Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("9.00"),
                qty=100,
                status=OrderStatus.SUBMITTED,
                reason="A1 第 15 轮 A15-1 探针子单",
                idempotency_key=f"probe:{uuid.uuid4()}",
                submitted_at=NOW,
                origin="risk_trigger",
                priority=10,
            )
        )
        stop = await repo.add_trigger(
            replace(
                _leg(account_id, group, OcoRole.STOP),
                status=TriggerStatus.CHILD_LIVE,
                child_order_id=child.id,
                child_idempotency_key=f"protect:probe:{uuid.uuid4()}",
                fire_seq=1,
                triggered_at=NOW,
            )
        )
        profit = await repo.add_trigger(
            replace(_leg(account_id, group, OcoRole.PROFIT), status=TriggerStatus.PAUSED)
        )
        assert child.id is not None and stop.id is not None and profit.id is not None
        return stop.id, profit.id, group


async def _group_legs(group: uuid.UUID) -> dict[int, tuple[str, int]]:
    """该 OCO 组全部腿的 `{id: (status, reserved_qty)}`。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select id, status, reserved_qty from oms_order_trigger"
                    " where oco_group = :g"
                ),
                {"g": group},
            )
        ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


#: `_reconcilable_leg` / 窗口取数的状态口径（与 `protection._RECONCILE_ACTIVE_STATUSES`
#: 同值）。这里写死字面量而不 import 私有常量：注入跑用的是基线旧码，那个常量在
#: 基线上不存在，import 会让整文件在收集期报错、拿不到「断言级」的红。
_GROUP_ACTIVE_STATUSES = ("armed", "paused", "child_live")


async def test_child_live_reconcile_pulls_whole_oco_group_into_recalculation() -> None:
    """A1 第 15 轮 A15-1：焦点腿与同组兄弟一起被挤出取数窗口时，整组必须一并进入重算。

    基线缺陷（第 13 轮 A13-1 修法的残余）：形态 2 的定向补取只 `get_trigger(focus)`
    补**焦点这一行**，`_ordered_group` 与 `_group_reserved`（取组内
    `max(reserved_qty)`）因此在这份残缺集合上算组预留。同组兄弟与焦点一起被 200 窗口
    挤出时，本轮对它零写入——它的旧超发值既不进 `_group_reserved`、也不被写回，
    于是库内真实组预留 = max(焦点新值 60, 兄弟旧值 100) = **100 > `position.qty_total`
    60**，直接违反 `reconcile_position` docstring 自述的那条不变式。更糟的是
    `resume_siblings` 只把 `paused` 翻回 `armed`、**完全不碰 `reserved_qty`**，兄弟会带着
    超发值重新参与触发；在该账户活跃腿降到 200 以下之前没有任何路径自愈。

    不变式口径（为什么断言用「组内 max」而不是「组内求和」）：本仓的保护预留对 OCO 组
    取 **max** 而非求和——`_group_reserved` 就是 `max(t.reserved_qty for t in legs)`，
    且 `remaining -= keep` 每组只扣一次；OCO 语义下同组只会有一条腿真正出单，两腿各自
    `reserved_qty=60` 时该组占用的可售余量是 60 股、不是 120 股。所以「组内所有活跃腿
    reserved 之和 ≤ qty_total」在**修好的代码上也不成立**（本例修好后两腿都是 60、和为
    120 > 60），它不是本函数维护的不变式；成立的判据是「组预留（max）≤ qty_total」且
    「组内每条活跃腿各自 ≤ qty_total」，本用例按这两条钉，同时把和值 120 作为
    max 语义的反证留在下面一行断言里。

    变异守卫（还原为「只补焦点一行」应变红）：删掉按 `oco_group` 并入兄弟的那段 →
    兄弟预留停在 100，`sorted(...) == [60, 60]` 与组 max 判据两条同时红；焦点腿与
    `recovered` 计数不受牵连（第 13 轮 A13-1 的既有断言仍绿），说明本轮新增判据确实
    只钉「整组进集合」这一件事。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=60)
    try:
        focus, sibling, group = await _seed_oco_child_live_pair(account_id)
        padded = await _seed_armed_legs(account_id, _RECONCILE_WINDOW)
        assert min(padded) > max(focus, sibling), (
            "补位腿必须全部排在两腿之后（id 更大），否则两腿不会一起被挤出窗口"
        )

        engine = _plain_engine()
        summary = TriggerRunSummary()
        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, summary)

        # 焦点腿按第 13 轮口径收口（回归不变的一防线）。
        assert summary.recovered == 1, summary.as_dict()
        legs = await _group_legs(group)
        assert legs[focus][1] == 60, f"焦点腿预留 {legs[focus][1]}，未按余仓 60 收口"

        # 本轮新判据：被挤出窗口的同组兄弟必须一起被重算写回。
        assert legs[sibling][1] == 60, (
            f"同组兄弟腿预留仍为 {legs[sibling][1]}：基线只补取焦点一行，兄弟被取数窗口"
            "挤出后既不参与 `_group_reserved`、也不被写回，库内真实组预留 100 > 余仓 60"
            "（基线在此红）"
        )
        active_reserved = [q for st, q in legs.values() if st in _GROUP_ACTIVE_STATUSES]
        assert sorted(active_reserved) == [60, 60], (
            f"组内活跃腿预留不是逐腿对齐到余仓：{active_reserved} / {legs}"
        )
        assert max(active_reserved) <= await _position_qty_total(account_id), (
            f"组预留（max）{max(active_reserved)} 仍超过 position.qty_total"
        )
        # max 语义的反证：两腿各 60、和 120 > 余仓 60 是**预期**结果，不是残余缺陷。
        assert sum(active_reserved) == 120, (
            f"组内求和 {sum(active_reserved)} 变了：本例假定 OCO 组预留按 max 记账，"
            "若改成求和口径，上面两条判据与本行要一并重估"
        )
        # 状态侧不受牵连：焦点仍 child_live（子单在途，不提前终结），兄弟仍 paused。
        assert legs[focus][0] == "child_live", legs
        assert legs[sibling][0] == "paused", (
            f"兄弟腿状态被改成 {legs[sibling][0]}：keep=60 ≠ 0，本轮只该缩预留"
        )
        # §5.6 联动不变：窗口内更晚的补位组 `keep == 0` 整组落 cancelled。
        assert (await _trigger_state(padded[0]))[0] == "cancelled"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def _manual_sell_settle(account_id: uuid.UUID, qty: int) -> None:
    """人工卖单全额成交（真 `settle_fills` 链）：把持仓卖掉 `qty` 股（A1 第 17 轮 Q1）。

    卖单不挂任何保护腿（parent_trigger_id 为空，反查落空）。`settle_fills` 同事务
    调 `reconcile_position`——它的重算状态口径是 `[armed, paused, child_live]`，
    `firing` 腿不在里面。这正是 Q1 失效链的前置：「firing 窗口内持仓下降、firing
    腿预留纹丝不动」。
    """
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        order = await repo.add_order(
            Order(
                account_id=account_id,
                code=CODE,
                side=Side.SELL,
                price=Decimal("9.99"),
                qty=qty,
                status=OrderStatus.SUBMITTED,
                reason="A1 第 17 轮 Q1 人工卖出",
                idempotency_key=f"sell:{uuid.uuid4()}",
                submitted_at=NOW,
                origin="agent",
                priority=1,
            )
        )
        assert order.id is not None
        order_id = order.id
        await session.commit()

    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        assert await repo.try_lock_account(account_id)
        order = await repo.get_order_for_update(order_id)
        assert order is not None
        account = await repo.get_account(account_id, for_update=True)
        assert account is not None
        position = await repo.get_position(account_id, CODE, for_update=True)
        assert position is not None
        plan = plan_fills(
            side=Side.SELL,
            limit_price=order.price,
            remaining_qty=order.remaining_qty,
            book=_shallow_book(qty),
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


async def test_recover_dead_child_rearms_with_reserved_capped_to_position() -> None:
    """A1 第 17 轮 Q1（`_recover_one` 死子单分支）：回 armed 前必须按余仓夹预留。

    基线缺陷：`_recover_one` 的子单已撤/废分支回 `armed` 时不碰 `reserved_qty`，
    该路径不经 `reconcile_position`；`firing` 腿又不在重算状态集合里，认领窗口内
    持仓下降（人工卖出/部分成交）后，腿带着「预留 100 > 余仓 60」回 `armed`，
    下一轮 `_evaluate_one` 取 `qty = reserved_qty or qty` 与 `sellable_qty` 比，
    恒被 `t1.unsellable` 拦住——保护静默不出单且无状态变化可查。第 11 轮 G11-2
    只修了 `on_child_terminal` 的撤/废回 armed，本分支（超时恢复）漏了。

    变异守卫：去掉本分支回 armed 前的夹值 → 预留停在 100，断言 `100 == 60` 红；
    评估轮 `blocked == 1`、`last_block_reason == t1.unsellable`。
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

        # firing 窗口内人工卖出 40：持仓 100 → 60。reconcile_position 同步 paused
        # 兄弟腿到 60，firing 的本腿预留不动——注入前提逐条钉住。
        await _manual_sell_settle(account_id, qty=40)
        assert (await _trigger_state(stop_id))[0] == "firing", "本腿须先停在 firing"
        assert await _leg_reserved(stop_id) == 100, (
            "注入前提未成立：firing 窗口内的持仓下降不该缩本腿预留"
        )
        assert await _position_qty_total(account_id) == 60, "交错后持仓应剩 60"
        assert (await _trigger_state(profit_id))[0] == "paused"
        assert await _leg_reserved(profit_id) == 60, (
            "注入前提未成立：paused 兄弟腿应已被 reconcile_position 缩到余仓"
        )

        # 死子单：幂等键与认领一致、状态已是终态 cancelled——模拟「认领后崩溃、
        # 子单被撤/废」的恢复输入（构造同第 3 轮 P2-2 用例）。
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
                    reason="A1 第 17 轮 Q1 死子单",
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

        status, retry, _child, _seq = await _trigger_state(stop_id)
        assert status == "armed", status
        assert retry == 1, "死子单恢复与正常终态一致消耗一次重试"
        reserved = await _leg_reserved(stop_id)
        assert reserved == 60, (
            f"`_recover_one` 死子单分支回 armed 未按余仓校正预留：{reserved} > 余仓 60"
            "（基线在此红）"
        )

        # 再次评估：预留已等于余仓，腿必须重新可评估（不再被 t1.unsellable 永拦）。
        async with session_scope() as session:
            inner = SqlTradingRepository(session)
            leg = await inner.get_trigger(stop_id)
            position = await inner.get_position(account_id, CODE)
        assert leg is not None and position is not None
        eval_summary = TriggerRunSummary()
        await _plain_engine()._evaluate_one(leg, position, NOW, eval_summary)
        assert eval_summary.blocked == 0, (
            f"评估轮被拦（基线在此红：超发预留 → t1.unsellable）："
            f"{eval_summary.as_dict()} / last_block_reason="
            f"{await _leg_block_reason(stop_id)}"
        )
        assert await _leg_block_reason(stop_id) != "t1.unsellable"
        assert (await _trigger_state(profit_id))[0] == "armed", "兄弟腿随收口 resume"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_child_rejected_rearms_with_reserved_capped_to_position() -> None:
    """A1 第 17 轮 Q1（`on_child_rejected` 可重试分支）：回 armed 前必须按余仓夹预留。

    基线缺陷：`on_child_rejected` 的可重试回 `armed` 分支不动 `reserved_qty`，
    同样不经 `reconcile_position`。firing 窗口内持仓下降后走拒单回写：子单申报
    `qty = reserved_qty or qty = 100` 超过持仓 60，`place_order` 的
    `validate_sell_qty`（可卖量检查之前）先报 `risk.bad_qty`——不在
    `TERMINAL_REJECTIONS`，按可重试拒因回 `armed` → 腿带着「预留 100 > 余仓 60」
    回 armed → 下一轮评估恒被 `t1.unsellable` 拦住，保护静默失效。

    变异守卫：去掉本分支回 armed 前的夹值 → 预留停在 100，断言 `100 == 60` 红；
    评估轮 `blocked == 1`、`last_block_reason == t1.unsellable`。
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
        assert (await _trigger_state(stop_id))[0] == "firing"
        assert (await _trigger_state(profit_id))[0] == "paused"

        # firing 窗口内人工卖出 40：持仓 100 → 60，本腿预留仍 100（同形前置）。
        await _manual_sell_settle(account_id, qty=40)
        assert await _leg_reserved(stop_id) == 100
        assert await _position_qty_total(account_id) == 60

        # 拒单回写：申报 100 > 持仓 60 → `risk.bad_qty`（可重试）→ 回 armed。
        fire_summary = TriggerRunSummary()
        await engine._fire(claimed, Decimal("9.99"), NOW, fire_summary)

        status, retry, child_ref, _seq = await _trigger_state(stop_id)
        assert status == "armed", f"可重试拒单应回 armed（实得 {status}）"
        assert retry == 1 and child_ref is None
        reserved = await _leg_reserved(stop_id)
        assert reserved == 60, (
            f"`on_child_rejected` 回 armed 未按余仓校正预留：{reserved} > 余仓 60"
            "（基线在此红）"
        )

        # 再次评估：预留已等于余仓，不再被 t1.unsellable 永拦。
        async with session_scope() as session:
            inner = SqlTradingRepository(session)
            leg = await inner.get_trigger(stop_id)
            position = await inner.get_position(account_id, CODE)
        assert leg is not None and position is not None
        eval_summary = TriggerRunSummary()
        await _plain_engine()._evaluate_one(leg, position, NOW, eval_summary)
        assert eval_summary.blocked == 0, (
            f"评估轮被拦（基线在此红：超发预留 → t1.unsellable）："
            f"{eval_summary.as_dict()} / last_block_reason="
            f"{await _leg_block_reason(stop_id)}"
        )
        assert await _leg_block_reason(stop_id) != "t1.unsellable"
        assert (await _trigger_state(profit_id))[0] == "armed", "兄弟腿随收口 resume"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_child_live_capped_gap_not_double_counted_when_summary_spans_rounds() -> None:
    """A1 第 17 轮 Q6：`trigger:child_live.capped` 追加必须与其余 gap 同形去重。

    基线缺陷：第 15 轮 A15-2 声明「`TriggerRunSummary.gaps` 追加未去重……改为
    同形去重」，但当轮只把 `reconcile.uncovered` 分支改成守卫写法，同函数族的
    `capped` 记号仍是裸 `summary.gaps.append("trigger:child_live.capped")`。
    `capped` 是常量串、非 id 作用域，同轮也**必然**只该出现一次；一旦 summary
    的生命周期超出一轮（`_recover` 的 summary 由调用方传入），跨轮复用把同串计多次，
    `as_dict()["gaps"]` 把它读成「截断发生了 N 次」。

    用例形态：同一 `summary` 连跑两轮 `_recover`，共 100 条待收口 child_live 腿
    （每轮候选恰好吃满 50 条上限、游标轮转切走 50）——基线两轮各裸 append 一次
    → 计数 2，去重后恒 1。

    变异守卫：把 `capped` 的 append 退回裸写 → 第二轮断言 `2 == 1` 红。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        await _seed_child_live_legs(
            account_id,
            2 * _SCAN_WINDOW,
            child_status=OrderStatus.FILLED,
            filled_qty=100,
        )
        engine = _plain_engine()
        summary = TriggerRunSummary()

        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, summary)
        assert summary.recovered == _SCAN_WINDOW, summary.as_dict()
        assert summary.gaps.count("trigger:child_live.capped") == 1, summary.gaps

        # 同一 summary 跨第二轮复用：游标已推到批尾，后 50 条恰好吃满上限。
        async with session_scope() as session:
            await engine._recover(SqlTradingRepository(session), NOW, summary)
        assert summary.recovered == 2 * _SCAN_WINDOW, summary.as_dict()
        capped = summary.gaps.count("trigger:child_live.capped")
        assert capped == 1, (
            f"同一 summary 跨轮复用把 `trigger:child_live.capped` 记了 {capped} 次："
            "裸 append 双计（基线在此红）"
        )
        assert summary.as_dict()["gaps"].count("trigger:child_live.capped") == 1
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ---------------------------------------------------------------------------
# 第 19 轮 P1-1：firing 腿另两条「回 armed」分支（无子单恢复 / release_claim）
# 也要按余仓夹预留
# ---------------------------------------------------------------------------


class _NoPositionRowRepo(SqlTradingRepository):
    """`get_position` 恒返回 None：模拟持仓行缺失（第 19 轮 P1-1「缺失不夹」臂）。"""

    async def get_position(self, account_id, code, *, for_update: bool = False):
        return None


async def test_recover_no_child_rearms_with_reserved_capped_to_position() -> None:
    """A1 第 19 轮 P1-1（`_recover_one` 无子单分支）：回 armed 前必须按余仓夹预留。

    基线缺陷：`_recover_one` 的 `if child is None:` 分支回 `armed` 时只清
    `firing_since`，不碰 `reserved_qty`；该路径不经 `reconcile_position`，且
    `firing` 腿不在重算状态集合里——认领窗口内持仓下降（人工卖出/部分成交）后，
    腿带着「预留 100 > 余仓 60」回 `armed`，下一轮 `_evaluate_one` 取
    `qty = reserved_qty or qty` 与 `sellable_qty` 比，恒被 `t1.unsellable`
    （`domain/trigger.py:269-271`）拦住——保护静默不出单且无状态变化可查。第 17
    轮 Q1 只覆盖了死子单分支与 `on_child_rejected`，本分支（超时恢复、无子单）
    漏了；`_maybe_position` 在该分支之后才调，本分支须另取一次持仓。

    变异守卫：去掉本分支回 armed 前的夹值 → 预留停在 100，断言 `100 == 60` 红；
    评估轮 `blocked == 1`、`last_block_reason == t1.unsellable`。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    async with session_scope() as session:
        leg = await SqlTradingRepository(session).add_trigger(_lonely_leg(account_id))
    assert leg.id is not None
    trigger_id = leg.id
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            trigger = await SqlTradingRepository(session).get_trigger(trigger_id)
        assert trigger is not None
        claimed = await engine._claim(trigger, _quote(), NOW)
        assert claimed is not None
        expected_key = f"protect:{trigger_id}:1"
        assert claimed.child_idempotency_key == expected_key
        assert (await _trigger_state(trigger_id))[0] == "firing"

        # firing 窗口内人工卖出 40：持仓 100 → 60，本腿预留仍 100（同形前置）。
        await _manual_sell_settle(account_id, qty=40)
        assert (await _trigger_state(trigger_id))[0] == "firing", "本腿须先停在 firing"
        assert await _leg_reserved(trigger_id) == 100, (
            "注入前提未成立：firing 窗口内的持仓下降不该缩本腿预留"
        )
        assert await _position_qty_total(account_id) == 60, "交错后持仓应剩 60"

        # 无子单（不落 oms_order）：超时恢复走 `child is None` 分支回 armed。
        later = NOW + timedelta(seconds=FIRE_CLAIM_TIMEOUT_SECONDS + 1)
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            summary = TriggerRunSummary()
            await engine._recover(repo, later, summary)
            await repo.commit()
        assert summary.recovered == 1, summary.as_dict()

        status, retry, child_ref, seq = await _trigger_state(trigger_id)
        assert status == "armed", status
        assert retry == 0, "无子单恢复不消耗重试预算"
        assert child_ref is None
        assert seq == 1, "无子单恢复保留幂等键（租约），fire_seq 不推进"
        assert await _trigger_key(trigger_id) == expected_key
        reserved = await _leg_reserved(trigger_id)
        assert reserved == 60, (
            f"`_recover_one` 无子单分支回 armed 未按余仓校正预留：{reserved} > 余仓 60"
            "（基线在此红）"
        )

        # 再次评估：预留已等于余仓，腿必须重新可评估（不再被 t1.unsellable 永拦）。
        async with session_scope() as session:
            inner = SqlTradingRepository(session)
            leg_now = await inner.get_trigger(trigger_id)
            position = await inner.get_position(account_id, CODE)
        assert leg_now is not None and position is not None
        eval_summary = TriggerRunSummary()
        await _plain_engine()._evaluate_one(leg_now, position, NOW, eval_summary)
        assert eval_summary.blocked == 0, (
            f"评估轮被拦（基线在此红：超发预留 → t1.unsellable）："
            f"{eval_summary.as_dict()} / last_block_reason="
            f"{await _leg_block_reason(trigger_id)}"
        )
        assert await _leg_block_reason(trigger_id) != "t1.unsellable"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_release_claim_rearms_with_reserved_capped_to_position() -> None:
    """A1 第 19 轮 P1-1（`protection.release_claim`）：回 armed 前必须按余仓夹预留。

    基线缺陷：`release_claim` 的 `replace(...)` 写回 `status=ARMED,
    firing_since=None, triggered_at=None`，不碰 `reserved_qty`。该路径同样不经
    `reconcile_position`，且 `firing` 腿不在重算状态集合里——锁竞争退回认领的
    窗口内若有部分成交/人工卖出，腿带着「预留 100 > 余仓 60」回 `armed`，下一轮
    评估恒被 `t1.unsellable` 拦住，保护静默失效。用例走生产调用链
    `TriggerEngine._release_claim → protection.release_claim`（前置账户 advisory
    与令牌守卫由引擎侧完成）。

    变异守卫：去掉 `release_claim` 里按余仓夹值 → 预留停在 100，断言 `100 == 60`
    红；评估轮 `blocked == 1`、`last_block_reason == t1.unsellable`。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    async with session_scope() as session:
        leg = await SqlTradingRepository(session).add_trigger(_lonely_leg(account_id))
    assert leg.id is not None
    trigger_id = leg.id
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            trigger = await SqlTradingRepository(session).get_trigger(trigger_id)
        assert trigger is not None
        claimed = await engine._claim(trigger, _quote(), NOW)
        assert claimed is not None
        assert (await _trigger_state(trigger_id))[0] == "firing"

        # firing 窗口内人工卖出 40：持仓 100 → 60，本腿预留仍 100（同形前置）。
        await _manual_sell_settle(account_id, qty=40)
        assert (await _trigger_state(trigger_id))[0] == "firing", "本腿须先停在 firing"
        assert await _leg_reserved(trigger_id) == 100, (
            "注入前提未成立：firing 窗口内的持仓下降不该缩本腿预留"
        )
        assert await _position_qty_total(account_id) == 60, "交错后持仓应剩 60"

        # 锁竞争退回认领：advisory 空闲、令牌守卫通过，经 `release_claim` 回 armed。
        release_summary = TriggerRunSummary()
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            await engine._release_claim(repo, claimed, NOW, release_summary)
        assert release_summary.blocked == 1, release_summary.as_dict()
        assert any("account.busy" in gap for gap in release_summary.gaps), (
            release_summary.gaps
        )

        status, retry, child_ref, seq = await _trigger_state(trigger_id)
        assert status == "armed", status
        assert retry == 0, "锁竞争退回认领不消耗重试预算"
        assert child_ref is None
        assert seq == 1
        reserved = await _leg_reserved(trigger_id)
        assert reserved == 60, (
            f"`release_claim` 回 armed 未按余仓校正预留：{reserved} > 余仓 60"
            "（基线在此红）"
        )

        # 再次评估：预留已等于余仓，腿必须重新可评估（不再被 t1.unsellable 永拦）。
        async with session_scope() as session:
            inner = SqlTradingRepository(session)
            leg_now = await inner.get_trigger(trigger_id)
            position = await inner.get_position(account_id, CODE)
        assert leg_now is not None and position is not None
        eval_summary = TriggerRunSummary()
        await _plain_engine()._evaluate_one(leg_now, position, NOW, eval_summary)
        assert eval_summary.blocked == 0, (
            f"评估轮被拦（基线在此红：超发预留 → t1.unsellable）："
            f"{eval_summary.as_dict()} / last_block_reason="
            f"{await _leg_block_reason(trigger_id)}"
        )
        assert await _leg_block_reason(trigger_id) != "t1.unsellable"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_no_child_recover_and_release_claim_keep_reserved_when_position_row_missing() -> (
    None
):
    """A1 第 19 轮 P1-1（缺失不夹臂）：持仓行不存在时两条分支都保持原预留。

    口径与 `release_claim` / `on_child_rejected` 一致（A1 第 21 轮戊订正指代）：
    `if position is not None` 才夹。用 `_NoPositionRowRepo` 让 `get_position` 恒返回 None：走
    「无子单恢复」与 `release_claim` 两条分支回 armed 后 `reserved_qty` 必须仍是
    100（写成「无持仓按 0 夹」会把它清成 0；写成无条件 `position.qty_total` 会
    在缺失臂抛 AttributeError）。
    """
    principal_id = OWNER_PRINCIPAL_ID
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=100)
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        leg_a = await repo.add_trigger(_lonely_leg(account_id))
        leg_b = await repo.add_trigger(_lonely_leg(account_id))
    assert leg_a.id is not None and leg_b.id is not None
    try:
        engine = _plain_engine()
        async with session_scope() as session:
            a = await SqlTradingRepository(session).get_trigger(leg_a.id)
            b = await SqlTradingRepository(session).get_trigger(leg_b.id)
        assert a is not None and b is not None
        claimed_a = await engine._claim(a, _quote(), NOW)
        assert claimed_a is not None

        # 无子单恢复（持仓行缺失）：保留原预留 100。
        later = NOW + timedelta(seconds=FIRE_CLAIM_TIMEOUT_SECONDS + 1)
        async with session_scope() as session:
            summary = TriggerRunSummary()
            await engine._recover(_NoPositionRowRepo(session), later, summary)
            await session.commit()
        assert summary.recovered == 1, summary.as_dict()
        status_a, _retry_a, _child_a, seq_a = await _trigger_state(leg_a.id)
        assert (status_a, seq_a) == ("armed", 1), (status_a, seq_a)
        assert await _leg_reserved(leg_a.id) == 100, (
            "持仓行缺失时无子单恢复不该改预留（缺失不夹口径）"
        )

        # release_claim（持仓行缺失）：保留原预留 100。
        claimed_b = await engine._claim(b, _quote(), NOW)
        assert claimed_b is not None
        async with session_scope() as session:
            release_summary = TriggerRunSummary()
            await engine._release_claim(
                _NoPositionRowRepo(session), claimed_b, NOW, release_summary
            )
        assert release_summary.blocked == 1, release_summary.as_dict()
        status_b, retry_b, child_b, seq_b = await _trigger_state(leg_b.id)
        assert (status_b, retry_b, child_b, seq_b) == ("armed", 0, None, 1), (
            status_b,
            retry_b,
            child_b,
            seq_b,
        )
        assert await _leg_reserved(leg_b.id) == 100, (
            "持仓行缺失时 release_claim 不该改预留（缺失不夹口径）"
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_recover_no_child_resumes_oco_sibling() -> None:
    """A1 第 21 轮甲（P1）：`_recover_one` 无子单分支退回 armed 时必须收 OCO 兄弟腿。

    基线缺陷（第 20 轮两路独立真库探针同形复现，形态 `after_claim firing paused`
    → `after_recover armed paused`）：`_claim` 认领时 `pause_siblings` 把 OCO 兄弟腿
    置 `paused`；`_recover_one` 的 `child is None` 分支保存本腿 `armed` 后直接
    `return True`，同函数的 `resume_siblings` 只在死子单分支执行——本腿超时且无子单
    退回 armed 后，兄弟腿停在 `paused`；本腿若不再触发，另一条保护腿永远进不了
    评估/下单。

    修法与 `release_claim` / 死子单分支同形：同一事务（账户 advisory + 本腿行锁
    已持有）内 `protection.resume_siblings(repo, fresh, now=now)`，只把兄弟腿从
    `paused` 放回 `armed`；本腿保留的 `child_idempotency_key` / `fire_seq` 不动
    （迟到子单与本腿新尝试仍由同键幂等回放合并成同一张子单）。

    变异守卫：删掉无子单分支的 `resume_siblings` → 兄弟腿仍是 "paused"，核心断言红。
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
        assert stop is not None
        claimed = await engine._claim(stop, _quote(), NOW)
        assert claimed is not None
        expected_key = f"protect:{stop_id}:1"
        assert claimed.child_idempotency_key == expected_key
        assert (await _trigger_state(stop_id))[0] == "firing"
        assert (await _trigger_state(profit_id))[0] == "paused", (
            "认领后兄弟腿应先 paused（`_claim` 的 `pause_siblings`）"
        )

        # 无子单（不落 oms_order）：超时恢复走 `child is None` 分支回 armed。
        later = NOW + timedelta(seconds=FIRE_CLAIM_TIMEOUT_SECONDS + 1)
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            summary = TriggerRunSummary()
            await engine._recover(repo, later, summary)
            await repo.commit()
        assert summary.recovered == 1, summary.as_dict()

        status, retry, child_ref, seq = await _trigger_state(stop_id)
        assert (status, retry, child_ref, seq) == ("armed", 0, None, 1), (
            status,
            retry,
            child_ref,
            seq,
        )
        assert await _trigger_key(stop_id) == expected_key, (
            "无子单恢复保留幂等键（租约），下一轮 `_claim` 复用同键同 fire_seq"
        )
        assert (await _trigger_state(profit_id))[0] == "armed", (
            "无子单恢复漏 resume_siblings，OCO 兄弟腿停在 paused（基线在此红）"
        )

        # 重入幂等：本腿已非 firing，第二轮 recover 不再改任何状态。
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            again = TriggerRunSummary()
            await engine._recover(repo, later + timedelta(seconds=1), again)
            await repo.commit()
        assert again.recovered == 0, again.as_dict()
        assert (await _trigger_state(stop_id))[0] == "armed"
        assert (await _trigger_state(profit_id))[0] == "armed"
        assert await _trigger_key(stop_id) == expected_key
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
