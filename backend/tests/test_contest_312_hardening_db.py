"""PR #312 评审收口真库用例（对抗评审 P1-1 / P2-1..P2-5，Orca 跟踪项 109）。

对抗评审（`/tmp/review-312-adversarial.md`）的 10 条攻击在修复后收成仓库用例，
逐条红→绿。为什么必须真库：这些缺陷都落在「多段独立事务 + 幂等键 + 冻结快照」的
交界处——Fake 只证明调了哪个方法，看不出「同一票第二次折算被清零却不入账」这种
账实不符，也造不出「退费中途失败后结算」的库存形态。

覆盖：
- P1  二次折算与第一遍共用 dedupe_prefix → 同票窗口成交/重试买入被清零却不入账（钱蒸发）。
- P2-1 取消赛事退费段中途失败 → 奖金池与净入金分叉；结算缺「奖池 vs 实收」一致性闸门。
- P2-2 结算剔除归档报名 → 名次上移、奖金与冻结榜不符。
- P2-3 final_date 取自全部快照（含被剔除者）→ 结算整体空转且 settled_at 不可逆。
- P2-4 管理端三端点闸门判据分叉 / P2-5 DELETE 无比赛闸门（在 test_admin_contest_account_gate 覆盖）。
- P3-1 取消赛事回执透传 release 结果。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contests import CancelContest, JoinContest
from app.competition.infrastructure.adapters import (
    SqlAgentDirectory,
    TradingAccountAdapter,
)
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.trading.application.binding import ArchiveAccount
from app.trading.application.liquidation import LiquidateAccountAtMarket
from tests.test_contest_entry_fee_pool import (
    FEE,
    INITIAL,
    POOL,
    Seeded,
    _account_archived,
    _create_contest,
    _drop,
    _entry,
    _pool_state,
    _seed_agent,
    _seed_position,
    _trading,
    _transfers,
)
from tests.test_contest_settlement_db import (
    _create_running_contest,
    _end_contest,
    _prize_ledger,
    _records,
    _settle,
    _settled_at,
    _write_snapshot,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600001"
CODE_OTHER = "000002"
Q12 = {"600001": "12.00", "000002": "12.00"}


# ---------------------------------------------------------------- 造数与读回


async def _join(contest_id: int, agent_id: uuid.UUID, trading=None) -> dict:
    async with session_scope() as session:
        return await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), trading or _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)


async def _cash(account_id: uuid.UUID) -> Decimal:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT cash FROM capital_account WHERE id = :id"), {"id": account_id}
            )
        ).scalar_one()


async def _pos_qty(account_id: uuid.UUID, code: str) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT qty_total FROM oms_position WHERE account_id = :aid AND code = :code"
                ),
                {"aid": account_id, "code": code},
            )
        ).scalar_one_or_none() or 0


async def _liquidation_rows(prefix: str) -> list[Decimal]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT delta_cash FROM oms_ledger WHERE type = 'liquidate' "
                    "AND dedupe_key LIKE :pat ORDER BY id"
                ),
                {"pat": f"{prefix}:%"},
            )
        ).scalars().all()
    return [Decimal(str(v)) for v in rows]


async def _prize_pool(contest_id: int) -> Decimal:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT prize_pool FROM contest WHERE id = :cid"), {"cid": contest_id}
            )
        ).scalar_one()


async def _contest_status(contest_id: int) -> str:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT status FROM contest WHERE id = :cid"), {"cid": contest_id}
            )
        ).scalar_one()


async def _entry_status(contest_id: int, agent_id: uuid.UUID) -> str | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT status FROM contest_entry WHERE contest_id = :cid AND agent_id = :aid"
                ),
                {"cid": contest_id, "aid": agent_id},
            )
        ).scalar_one_or_none()


async def _end_date(contest_id: int):
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT end_date FROM contest WHERE id = :cid"), {"cid": contest_id}
            )
        ).scalar_one()


async def _window_fill(account_id: uuid.UUID, *, code: str, qty: int, price: Decimal) -> None:
    """模拟「折算 commit → 归档 commit」窗口里的一笔买单成交：现金出、持仓进。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE capital_account SET cash = cash - :amt WHERE id = :aid"),
            {"amt": price * qty, "aid": account_id},
        )
        await session.execute(
            text(
                "INSERT INTO oms_position (account_id, code, qty_total, qty_available, "
                " frozen_qty, cost_price, last_price) "
                "VALUES (:aid, :code, :qty, :qty, 0, :price, :price) "
                "ON CONFLICT (account_id, code) DO UPDATE "
                "SET qty_total = oms_position.qty_total + :qty, "
                "    qty_available = oms_position.qty_available + :qty, "
                "    last_price = :price"
            ),
            {"aid": account_id, "code": code, "qty": qty, "price": price},
        )
        await session.commit()


def _inject_fill_after_first_pass(monkeypatch, account_id, *, code, qty, price):
    """在第 1 次折算返回后（= 折算已提交、尚未归档）塞一笔窗口成交。"""
    original = LiquidateAccountAtMarket.execute
    state = {"n": 0}

    async def patched(self, *, account_id, now=None):
        outcome = await original(self, account_id=account_id, now=now)
        state["n"] += 1
        if state["n"] == 1:
            await _window_fill(account_id, code=code, qty=qty, price=price)
        return outcome

    monkeypatch.setattr(LiquidateAccountAtMarket, "execute", patched)
    return state


class _QuoteBookX:
    def __init__(self) -> None:
        self._prices = {c: Decimal(p) for c, p in Q12.items()}

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        now = datetime.now()
        return {
            code: Quote(
                code=code, name=code, price=price, change_pct=Decimal(0),
                prev_close=price, limit_up=None, limit_down=None, volume=0,
                amount=Decimal(0), as_of=now, ingested_at=now,
            )
            for code in codes
            if (price := self._prices.get(code)) is not None
        }


class _PrincipalGoneFor(TradingAccountAdapter):
    """模拟「某 agent 的归属用户解不出来」——退费段 `user_principal` 返回 None。"""

    def __init__(self, target: uuid.UUID, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.target = target
        self.armed = False

    async def user_principal(self, agent_id: uuid.UUID):
        if self.armed and agent_id == self.target:
            return None
        return await super().user_principal(agent_id)


async def _cleanup_contest(contest_id: int, *seeds: Seeded) -> None:
    async with session_scope() as session:
        for table in ("leaderboard_snapshot", "agent_record"):
            await session.execute(
                text(f"DELETE FROM {table} WHERE contest_id = :cid"), {"cid": contest_id}
            )
        await session.commit()
    await _drop([contest_id], None)
    for seed in seeds:
        await _drop([], seed)


# ===================================================== P1：二次折算增量入账（钱不蒸发）


async def test_release_window_same_code_fill_is_credited(monkeypatch) -> None:
    """窗口里同一只票的新成交必须按增量折算入账，不能命中旧键清零却不入账。

    基线（修前）：第二遍沿用同一 `dedupe_prefix`，`get_ledger_by_dedupe` 命中第一遍的
    `{prefix}:600001` → 跳过入账、仍把 qty 清零 → 只退 99000（6000 蒸发）。
    修后：第二遍按代际键 `{prefix}:600001:g2` 增量入账 → 退 105000。
    """
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    prefix = f"contest:{contest_id}:cancelled:{seeded.agent_id}"
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        assert account_id is not None
        await _seed_position(account_id, code=CODE, qty=1000, cost=Decimal("8.00"))
        assert await _cash(account_id) == Decimal("92000.00")

        _inject_fill_after_first_pass(
            monkeypatch, account_id, code=CODE, qty=500, price=Decimal("10.00")
        )
        released = await _trading(market=_QuoteBookX()).release_contest_account(
            account_id, note="赛事取消收口", dedupe_prefix=prefix
        )
        assert released is not None
        # 92000 + 12000（第一遍 1000@12）- 5000（窗口买 500@10）+ 6000（第二遍 500@12）= 105000
        assert released.refunded == Decimal("105000.00")
        assert await _pool_state(seeded.owner_principal_id) == (
            Decimal("105000.00"),
            Decimal("105000.00"),
        )
        # 两笔折算都真入账（没有「清零不入账」）
        assert await _liquidation_rows(prefix) == [Decimal("12000.00"), Decimal("6000.00")]
        assert await _pos_qty(account_id, CODE) == 0
        # 回执自洽：converted 等于各持仓折算额之和（不再 18000 vs 12000 自相矛盾）
        assert released.converted == sum(
            (Decimal(p["value"]) for p in released.positions), Decimal(0)
        )
        assert "liquidate.converted_mismatch" not in released.gaps
    finally:
        await _cleanup_contest(contest_id, seeded)


async def test_release_retry_after_archive_failure_credits_new_buy(monkeypatch) -> None:
    """无需并发：第一次收口在归档前失败（account.busy），期间 agent 又买同一只票，
    重试沿同一前缀也必须把那笔新成交入账（修前同样得 99000，静默吞 6000）。"""
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    prefix = f"contest:{contest_id}:cancelled:{seeded.agent_id}"
    calls = {"archive": 0}
    real_archive = ArchiveAccount.archive

    async def busy_once(self, *, account_id):
        calls["archive"] += 1
        if calls["archive"] == 1:
            raise Conflict("账户正在记账（撮合结算中），请稍后重试", code="account.busy")
        return await real_archive(self, account_id=account_id)

    monkeypatch.setattr(ArchiveAccount, "archive", busy_once)
    trading = _trading(market=_QuoteBookX())
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        assert account_id is not None
        await _seed_position(account_id, code=CODE, qty=1000, cost=Decimal("8.00"))

        with pytest.raises(Conflict) as first:
            await trading.release_contest_account(
                account_id, note="取消收口", dedupe_prefix=prefix
            )
        assert first.value.code == "account.busy"
        # 第一次失败后账户没归档、持仓已折过一遍（第一遍键占），期间又买了同票
        assert await _account_archived(contest_id) is None
        await _window_fill(account_id, code=CODE, qty=500, price=Decimal("10.00"))

        released = await trading.release_contest_account(
            account_id, note="取消收口重试", dedupe_prefix=prefix
        )
        assert released is not None
        assert released.refunded == Decimal("105000.00")
        assert await _pos_qty(account_id, CODE) == 0
    finally:
        await _cleanup_contest(contest_id, seeded)


async def test_release_window_other_code_control_still_full(monkeypatch) -> None:
    """对照：窗口成交的是另一只票（不撞键）→ 一直正确（修前后都应 105000）。"""
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    prefix = f"contest:{contest_id}:cancelled:{seeded.agent_id}"
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        assert account_id is not None
        await _seed_position(account_id, code=CODE, qty=1000, cost=Decimal("8.00"))
        _inject_fill_after_first_pass(
            monkeypatch, account_id, code=CODE_OTHER, qty=500, price=Decimal("10.00")
        )
        released = await _trading(market=_QuoteBookX()).release_contest_account(
            account_id, note="取消收口", dedupe_prefix=prefix
        )
        assert released is not None
        assert released.refunded == Decimal("105000.00")
    finally:
        await _cleanup_contest(contest_id, seeded)


# ================================ P2-1：取消赛事退费段不再让奖金池虚高 / 结算前一致性闸门


async def test_cancel_partial_refund_marks_cancelled_and_reports_failure() -> None:
    """退费段单笔失败：取消**完成**（终态+清池先落库），失败报名费记 gap，不卡死整场。

    修前：第二段 refund 抛错 → 整场回滚 → 奖金池仍记 6000、净实收只有 4000，
    管理员「不重试直接结算」会走到零发奖、零战绩、settled_at 不可逆的终态。
    修后：终态先落库（结算对已取消赛事 409），失败只表现为「已扣未退」并上报。
    """
    a1 = await _seed_agent(pool_available=POOL)
    a2 = await _seed_agent(pool_available=POOL)
    a3 = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    try:
        for seeded in (a1, a2, a3):
            await _join(contest_id, seeded.agent_id)
        assert await _prize_pool(contest_id) == FEE * 3

        broken = _PrincipalGoneFor(a2.agent_id, settings, None)
        broken.armed = True
        async with session_scope() as session:
            result = await CancelContest(SqlContestRepository(session), broken).execute(
                contest_id=contest_id, reason="管理员取消"
            )
        # 取消成功落库：状态 cancelled、奖金池清零、所有可退的报名费都退了
        assert await _contest_status(contest_id) == "cancelled"
        assert await _prize_pool(contest_id) == Decimal("0.00")
        assert result["refunded"] == 2
        assert result["refund_failed"] == [str(a2.agent_id)]
        assert any(g.endswith(".refund_failed") for g in result.get("gaps", []))
        # 结算被终态挡住：不会再按虚高奖金池发奖、也不会把「无人可发」写成不可逆终态
        with pytest.raises(Conflict) as blocked:
            await _settle(contest_id)
        assert blocked.value.code == "contest.not_finished"
        # 正常的两笔报名费确实回池了
        assert await _pool_state(a1.owner_principal_id) == (POOL, POOL)
        assert await _pool_state(a3.owner_principal_id) == (POOL, POOL)
    finally:
        await _cleanup_contest(contest_id, a1, a2, a3)


async def test_cancel_retry_reconciles_failed_refund() -> None:
    """退费失败的报名费：再次调用取消（status=cancelled）时按净额补退，自愈到一致。"""
    a1 = await _seed_agent(pool_available=POOL)
    a2 = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    try:
        for seeded in (a1, a2):
            await _join(contest_id, seeded.agent_id)
        broken = _PrincipalGoneFor(a2.agent_id, settings, None)
        broken.armed = True
        async with session_scope() as session:
            first = await CancelContest(SqlContestRepository(session), broken).execute(
                contest_id=contest_id, reason="取消"
            )
        assert first["refund_failed"] == [str(a2.agent_id)]
        # a2 的报名费仍未退：transfer 只有 fee，没有对应退款
        assert _fee_refund_count(await _transfers(a2.owner_principal_id), contest_id) == 0

        # 归属用户恢复（或运维修复）后重试取消：补偿段按业务键净额补退
        async with session_scope() as session:
            second = await CancelContest(
                SqlContestRepository(session), _trading()
            ).execute(contest_id=contest_id, reason="重试")
        assert second.get("already_cancelled") is True
        # 真实不变量：a2 的报名费终于退了 1 次；a1 不会在重放里被二次退款
        assert _fee_refund_count(await _transfers(a2.owner_principal_id), contest_id) == 1
        assert _fee_refund_count(await _transfers(a1.owner_principal_id), contest_id) == 1
        assert await _prize_pool(contest_id) == Decimal("0.00")
    finally:
        await _cleanup_contest(contest_id, a1, a2)


def _fee_refund_count(transfers, contest_id: int) -> int:
    note = f"contest:{contest_id}:entry:refund"
    return sum(1 for kind, _amount, row_note in transfers if kind == "refund" and row_note == note)


async def test_settlement_refuses_when_refunds_outpaced_prize_pool() -> None:
    """存量「退过费却没扣减奖池」形态：结算拒绝，不按虚高奖池发奖、不写 settled_at。"""
    a1 = await _seed_agent(pool_available=POOL)
    a2 = await _seed_agent(pool_available=POOL)
    contest_id = await _create_running_contest(entry_fee=FEE)
    try:
        for seeded in (a1, a2):
            await _join(contest_id, seeded.agent_id)
        assert await _prize_pool(contest_id) == FEE * 2  # 4000
        # 造存量：直接插一条报名费退款流水（不经过 refund_pool_fee，奖池不扣减）
        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO capital_transfer "
                    "(principal_id, kind, amount, pool_balance_after, note, operator, dedupe_key) "
                    "VALUES (:pid, 'refund', :amt, :amt, :note, 'test', :key)"
                ),
                {
                    "pid": str(a1.owner_principal_id),
                    "amt": FEE,
                    "note": f"contest:{contest_id}:entry:refund",
                    "key": f"contest:{contest_id}:entry:{a1.agent_id}:refund:1",
                },
            )
            await session.commit()
        await _end_contest(contest_id)
        end = await _end_date(contest_id)
        await _write_snapshot(contest_id, a1.agent_id, trade_date=end, rank=1,
                             return_pct="0.20", equity="120000.0000")
        await _write_snapshot(contest_id, a2.agent_id, trade_date=end, rank=2,
                             return_pct="0.10", equity="110000.0000")
        with pytest.raises(Conflict) as caught:
            await _settle(contest_id)
        assert caught.value.code == "settlement.prize_pool_unfunded"
        assert caught.value.detail["prize_pool"] == "4000.00"
        assert caught.value.detail["net_entry_fees"] == "2000.00"
        # 没有写 settled_at（可修复后再结）
        async with session_scope() as session:
            settled = (
                await session.execute(
                    text("SELECT settled_at FROM contest WHERE id = :c"), {"c": contest_id}
                )
            ).scalar_one()
        assert settled is None
    finally:
        await _cleanup_contest(contest_id, a1, a2)


# ============================== P2-2：结算按冻结名次发奖，归档异常者占位不上移


async def test_settlement_keeps_frozen_rank_when_middle_entry_archived() -> None:
    """中间名归档异常：后面选手维持冻结名次、不上移；异常者份额记 unclaimed，不虚发。"""
    a1 = await _seed_agent(pool_available=POOL)
    a2 = await _seed_agent(pool_available=POOL)
    a3 = await _seed_agent(pool_available=POOL)
    contest_id = await _create_running_contest(entry_fee=FEE)
    try:
        for seeded in (a1, a2, a3):
            await _join(contest_id, seeded.agent_id)
        assert await _prize_pool(contest_id) == FEE * 3  # 6000
        await _end_contest(contest_id)
        end = await _end_date(contest_id)
        await _write_snapshot(contest_id, a1.agent_id, trade_date=end, rank=1,
                             return_pct="0.200000", equity="120000.0000")
        await _write_snapshot(contest_id, a2.agent_id, trade_date=end, rank=2,
                             return_pct="0.100000", equity="110000.0000")
        await _write_snapshot(contest_id, a3.agent_id, trade_date=end, rank=3,
                             return_pct="0.050000", equity="105000.0000")
        await _raw_archive(a2.agent_id, contest_id)

        result = await _settle(contest_id)
        ledger = dict(await _prize_ledger(contest_id))
        # 冻结名次发奖：a1 第 1（0.5×6000=3000）、a3 第 3（0.2×6000=1200）；
        # a3 不再因 a2 被剔除而上移到第 2 拿 1800。
        assert ledger.get(a1.agent_id) == Decimal("3000.00"), ledger
        assert ledger.get(a3.agent_id) == Decimal("1200.00"), ledger
        assert a2.agent_id not in ledger
        # 异常者份额不虚发，记 unclaimed 供对账
        assert any(g == f"agent:{a2.agent_id}.prize.unclaimed" for g in result["gaps"])
        assert a2.agent_id not in await _records(contest_id)
    finally:
        await _cleanup_contest(contest_id, a1, a2, a3)


async def _raw_archive(agent_id: uuid.UUID, contest_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE capital_account SET archived_at = now(), cash = 0, "
                "initial_capital = 0 WHERE contest_id = :c AND owner_agent_id = :a"
            ),
            {"c": contest_id, "a": agent_id},
        )
        await session.commit()


# ============================== P2-3：final_date 只由合格快照决定，归档者不拖垮结算


async def test_archived_agent_late_snapshot_does_not_settle_on_stale_final_day() -> None:
    """归档者更晚的快照不能把健康选手的冻结日「合法化」：末日缺快照即拒结算。

    P2-3 的旧形态（健康选手最后快照在 end-1、归档者有 end 的快照）此前会按 end-1
    静默发奖；roadmap #21 修后，结算先按交易日历校验末日（end 已有快照才算齐），
    健康选手的合格快照停在 end-1 → `settlement.final_day_snapshot_missing`，
    不写 settled_at、不按旧日发奖。归档者快照仍不得把冻结日推晚（本用例的核心）。
    """
    a1 = await _seed_agent(pool_available=POOL)
    a2 = await _seed_agent(pool_available=POOL)
    contest_id = await _create_running_contest(entry_fee=FEE)
    try:
        for seeded in (a1, a2):
            await _join(contest_id, seeded.agent_id)
        assert await _prize_pool(contest_id) == FEE * 2
        await _end_contest(contest_id)
        end = await _end_date(contest_id)
        from datetime import timedelta

        # 健康选手 a1 的最后一条在 end-1；归档选手 a2 有 end 的快照（旧实现把冻结日推到 end）
        await _write_snapshot(contest_id, a2.agent_id, trade_date=end, rank=1,
                             return_pct="-1.000000", equity="0.0000")
        await _write_snapshot(contest_id, a1.agent_id, trade_date=end - timedelta(days=1),
                             rank=1, return_pct="0.300000", equity="130000.0000")
        await _raw_archive(a2.agent_id, contest_id)

        with pytest.raises(Conflict) as blocked:
            await _settle(contest_id)
        assert blocked.value.code == "settlement.final_day_snapshot_missing"
        assert blocked.value.detail["expected_trade_date"] == end.isoformat()
        assert blocked.value.detail["final_date"] == (end - timedelta(days=1)).isoformat()
        # 拒结算不写幂等锚点、不按更早的冻结日发奖
        assert await _settled_at(contest_id) is None
        assert await _prize_ledger(contest_id) == []
        assert await _records(contest_id) == {}
    finally:
        await _cleanup_contest(contest_id, a1, a2)


# ========================================= P3-1：取消回执透传 release 结果


async def test_cancel_receipt_includes_release_outcome() -> None:
    """取消回执带 released（每位选手的本金回流/折算/撤单/缺口），不再把 release 回执丢掉。"""
    a1 = await _seed_agent(pool_available=POOL)
    a2 = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    try:
        for seeded in (a1, a2):
            await _join(contest_id, seeded.agent_id)
        async with session_scope() as session:
            result = await CancelContest(SqlContestRepository(session), _trading()).execute(
                contest_id=contest_id, reason="取消"
            )
        assert result["refunded"] == 2
        released = result["released"]
        assert len(released) == 2
        for item in released:
            assert Decimal(item["refunded"]) == INITIAL
            assert item["positions"] == []
    finally:
        await _cleanup_contest(contest_id, a1, a2)
