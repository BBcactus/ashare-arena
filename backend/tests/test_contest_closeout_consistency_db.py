"""item 109（roadmap #28/#29/#30）真库：收口一致性 + 报名资金口径。

为什么必须真库：这批缺陷都落在「多段独立事务」的交界处——退报名费、release 账户、
entry 状态与奖金池是三条各自的提交路径，Fake 只能证明「调了哪个方法」，看不出
「退费已提交、奖金池却回滚」的账实不一致，也造不出「折算提交 → 归档提交」窗口里
落进一笔新成交的真实形态。

覆盖：
- 取消赛事「先 release 后统一退费」（审计 P2-4 / roadmap #28）：第 2 条 release 抛错时
  一分报名费都没退、奖金池与净入金一致；重试取消自愈。
- 「账户已归档但报名仍 ACTIVE」在榜单/爆仓扫描/名次快照/结算里按异常处理，
  不按 -100% 爆仓计入、不写 bust 战绩（审计 P2-12 / roadmap #29）。
- 收口窗口里的并发成交：归档前二次折算吸收新持仓，不在归档账户里留钱（审计 P2-14）。
- 建户后改 initial_capital 的重试按旧本金静默少注资 → 409（审计 P2-14 / roadmap #30）。

seed/cleanup 复用 `test_contest_entry_fee_pool` 与 `test_contest_settlement_db` 的基础设施。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contest_autonomy import ContestSessionClose
from app.competition.application.contests import (
    CancelContest,
    JoinContest,
    ScanContestBusts,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, DataUnavailable
from tests.calendar_fixtures import close_round_gate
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
    _leaderboard,
    _records,
    _settle,
    _write_snapshot,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


# ---------------------------------------------------------------- 造数与读回


async def _join(contest_id: int, agent_id: uuid.UUID, trading=None) -> dict:
    async with session_scope() as session:
        return await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), trading or _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)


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


async def _prize_pool(contest_id: int) -> Decimal:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT prize_pool FROM contest WHERE id = :cid"),
                {"cid": contest_id},
            )
        ).scalar_one()


async def _contest_status(contest_id: int) -> str:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT status FROM contest WHERE id = :cid"),
                {"cid": contest_id},
            )
        ).scalar_one()


async def _account_archived_for(contest_id: int, agent_id: uuid.UUID) -> bool:
    async with session_scope() as session:
        value = (
            await session.execute(
                text(
                    "SELECT archived_at FROM capital_account "
                    "WHERE contest_id = :cid AND owner_agent_id = :aid"
                ),
                {"cid": contest_id, "aid": agent_id},
            )
        ).scalar_one_or_none()
    return value is not None


async def _archive_account_raw(contest_id: int, agent_id: uuid.UUID) -> uuid.UUID:
    """直接把比赛账户打成「已归档 + 清零」，模拟两段收口不一致的历史形态。

    真实的 `release_contest_account` 会把报名一起收口；这里故意只动账户，制造
    「账户已归档但报名仍 ACTIVE」的脏状态，用来钉读路径的异常识别。
    """
    async with session_scope() as session:
        account_id = (
            await session.execute(
                text(
                    "SELECT id FROM capital_account "
                    "WHERE contest_id = :cid AND owner_agent_id = :aid"
                ),
                {"cid": contest_id, "aid": agent_id},
            )
        ).scalar_one()
        await session.execute(
            text(
                "UPDATE capital_account SET archived_at = now(), cash = 0, "
                "initial_capital = 0 WHERE id = :id"
            ),
            {"id": account_id},
        )
        await session.commit()
    return account_id


async def _cleanup(contest_id: int, *seeds: Seeded) -> None:
    """清理本用例造的全部数据：先删 `agent_record` / `leaderboard_snapshot`（`_drop`
    不覆盖这两张表——结算写战绩、收盘写快照，留着会污染跨场聚合与真库口径用例），
    再走 `_drop` 按外键反向清赛事与账户。"""
    async with session_scope() as session:
        for table in ("leaderboard_snapshot", "agent_record"):
            await session.execute(
                text(f"DELETE FROM {table} WHERE contest_id = :cid"), {"cid": contest_id}
            )
        await session.commit()
    await _drop([contest_id], None)
    for seed in seeds:
        await _drop([], seed)


async def _fee_refunds(principal_id: uuid.UUID, contest_id: int) -> list[tuple]:
    """该 principal 的「报名费退款」流水（按业务键 note 精确匹配，排除归档退回本金池）。"""
    note = f"contest:{contest_id}:entry:refund"
    return [row for row in await _transfers(principal_id) if row[2] == note]


async def _change_initial_capital(contest_id: int, value: Decimal) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest SET initial_capital = :v WHERE id = :cid"),
            {"v": value, "cid": contest_id},
        )
        await session.commit()


async def _top_up_pool(principal_id: uuid.UUID, total: Decimal, available: Decimal) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE user_capital SET total_capital = GREATEST(total_capital, :total), "
                "available_capital = :available WHERE principal_id = :pid"
            ),
            {"total": total, "available": available, "pid": principal_id},
        )
        await session.commit()


class _ReleaseFailsOnSecond(TradingAccountAdapter):
    """第 2 次 release 抛错（模拟某条报名持仓折算缺行情）。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.release_calls = 0

    async def release_contest_account(
        self, account_id, *, note: str = "", dedupe_prefix: str | None = None
    ):
        self.release_calls += 1
        if self.release_calls == 2:
            raise DataUnavailable(
                "模拟收口失败：持仓折算缺价格", code="contest.price_unavailable"
            )
        return await super().release_contest_account(
            account_id, note=note, dedupe_prefix=dedupe_prefix
        )


class _QuoteBook:
    """只回答价格的最小行情源。"""

    def __init__(self, prices: dict[str, str]) -> None:
        self._prices = {code: Decimal(price) for code, price in prices.items()}

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        now = datetime.now()
        return {
            code: Quote(
                code=code,
                name=code,
                price=price,
                change_pct=Decimal(0),
                prev_close=price,
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
            for code in codes
            if (price := self._prices.get(code)) is not None
        }


async def _two_agents_in_applying_contest() -> tuple[int, Seeded, Seeded]:
    """一场报名中的比赛 + 两个各带本金池的 agent，都报名成功。"""
    first = await _seed_agent(pool_available=POOL)
    second = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=False)
    await _join(contest_id, first.agent_id)
    await _join(contest_id, second.agent_id)
    return contest_id, first, second


# ------------------------------------- 1. 取消赛事：release 失败不退费、重试自愈


async def test_cancel_contest_release_failure_refunds_no_fee_and_retry_heals() -> None:
    """审计 P2-4 / roadmap #28：第 2 条 release 抛错时，一分报名费都不许退。

    旧顺序（先退费后 release）下，两条报名费都已提交退回、entry 与奖金池却整批回滚：
    prize_pool 记着 4000、实际净入金 0，管理员若不重试而直接结算就是凭空发奖。
    """
    contest_id, first, second = await _two_agents_in_applying_contest()
    # 两名 agent 各扣一份报名费进奖金池
    assert await _prize_pool(contest_id) == FEE * 2
    try:
        with pytest.raises(DataUnavailable) as caught:
            async with session_scope() as session:
                await CancelContest(
                    SqlContestRepository(session), _ReleaseFailsOnSecond(settings, None)
                ).execute(contest_id=contest_id, reason="人数不足")
        assert caught.value.code == "contest.price_unavailable"

        # 关键不变量：退费一笔都没发生（旧顺序会有两笔 fee refund），奖金池与净入金一致
        assert await _fee_refunds(first.owner_principal_id, contest_id) == []
        assert await _fee_refunds(second.owner_principal_id, contest_id) == []
        # entry 与奖金池整批回滚：报名仍 ACTIVE、赛事未取消
        assert await _entry_status(contest_id, first.agent_id) == "active"
        assert await _entry_status(contest_id, second.agent_id) == "active"
        assert await _prize_pool(contest_id) == FEE * 2
        assert await _contest_status(contest_id) == "applying"

        # 重试取消（release 恢复正常）：自愈到一致终态
        async with session_scope() as session:
            result = await CancelContest(
                SqlContestRepository(session), _trading()
            ).execute(contest_id=contest_id, reason="人数不足")
        assert result["refunded"] == 2
        assert await _contest_status(contest_id) == "cancelled"
        assert await _prize_pool(contest_id) == Decimal("0.00")
        assert await _entry_status(contest_id, first.agent_id) == "cancelled"
        assert await _entry_status(contest_id, second.agent_id) == "cancelled"
        # 两位选手的报名费都只退了一次、比赛本金都回了池
        for seeded in (first, second):
            assert len(await _fee_refunds(seeded.owner_principal_id, contest_id)) == 1
            assert await _account_archived_for(contest_id, seeded.agent_id)
        assert await _pool_state(first.owner_principal_id) == (POOL, POOL)
        assert await _pool_state(second.owner_principal_id) == (POOL, POOL)
    finally:
        await _cleanup(contest_id)
        await _drop([], first)
        await _drop([], second)


# -------------------------- 2. 「账户已归档但报名仍 ACTIVE」读路径按异常识别


async def _running_contest_with_archived_agent() -> tuple[int, Seeded, uuid.UUID]:
    """一场进行中的比赛 + 一个正常报名、一个「账户已归档但报名 ACTIVE」的报名。"""
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_running_contest()
    await _join(contest_id, seeded.agent_id)
    account_id = (await _entry(contest_id))[1]
    assert account_id is not None
    await _archive_account_raw(contest_id, seeded.agent_id)
    return contest_id, seeded, account_id


async def test_archived_active_entry_not_busted_in_live_leaderboard() -> None:
    """审计 P2-12：账户清零但报名 ACTIVE，榜单不能按 -100% 爆仓计入。"""
    contest_id, seeded, _ = await _running_contest_with_archived_agent()
    try:
        board = await _leaderboard(contest_id)
        row = next(item for item in board["items"] if item["agent_id"] == seeded.agent_id)
        assert row["return_pct"] is None
        assert row["bust"] is False
        assert row["rank"] is None
        assert row["prize"] is None
        assert any(
            gap == f"agent:{seeded.agent_id}.account.archived" for gap in board["gaps"]
        )
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)


async def test_archived_active_entry_not_eliminated_by_bust_scan() -> None:
    """审计 P2-12：爆仓巡检不能把已归档（清零）账户淘汰掉。"""
    contest_id, seeded, _ = await _running_contest_with_archived_agent()
    try:
        async with session_scope() as session:
            result = await ScanContestBusts(
                SqlContestRepository(session), SqlAgentDirectory(), _trading()
            ).execute()
        assert result["eliminated"] == []
        assert any(
            gap == f"agent:{seeded.agent_id}.account.archived" for gap in result["gaps"]
        )
        assert await _entry_status(contest_id, seeded.agent_id) == "active"
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)


async def test_archived_active_entry_not_written_into_rank_snapshot() -> None:
    """审计 P2-12：收盘作业不能把归档账户的 0 净值写进名次快照（否则结算按此爆仓）。"""
    contest_id, seeded, _ = await _running_contest_with_archived_agent()
    try:
        async with session_scope() as session:
            result = await ContestSessionClose(
                SqlContestRepository(session), SqlAgentDirectory(), _trading()
            ).execute(**close_round_gate())
        assert any(
            gap == f"agent:{seeded.agent_id}.account.archived" for gap in result["gaps"]
        )
        async with session_scope() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM leaderboard_snapshot "
                        "WHERE contest_id = :cid AND agent_id = :aid"
                    ),
                    {"cid": contest_id, "aid": seeded.agent_id},
                )
            ).scalar_one()
        assert rows == 0
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)


async def test_settlement_does_not_bust_archived_active_entry() -> None:
    """审计 P2-12 / roadmap #29：结算不按归档清零的 -100% 快照给在册选手写爆仓战绩。"""
    contest_id, seeded, _ = await _running_contest_with_archived_agent()
    try:
        # 正常选手（应结算、拿战绩）与异常选手（已归档，不应写爆仓战绩）
        healthy = await _seed_agent(pool_available=POOL)
        await _join(contest_id, healthy.agent_id)
        await _end_contest(contest_id)
        # 冻结快照：健康选手 +10%；异常选手是归档后写坏的 -100%（历史残留形态）
        async with session_scope() as session:
            contest_end = (
                await session.execute(
                    text("SELECT end_date FROM contest WHERE id = :cid"),
                    {"cid": contest_id},
                )
            ).scalar_one()
        await _write_snapshot(
            contest_id, healthy.agent_id, trade_date=contest_end, rank=1,
            return_pct="0.100000", equity="110000.0000",
        )
        await _write_snapshot(
            contest_id, seeded.agent_id, trade_date=contest_end, rank=2,
            return_pct="-1.000000", equity="0.0000",
        )
        try:
            result = await _settle(contest_id)
        finally:
            await _drop([], healthy)
        assert all(item["agent_id"] != seeded.agent_id for item in result["eliminated"])
        assert any(
            gap == f"agent:{seeded.agent_id}.account.archived" for gap in result["gaps"]
        )
        records = await _records(contest_id)
        # 健康选手有战绩；异常选手不写战绩（否则永久背一场爆仓败绩）
        assert healthy.agent_id in records
        assert seeded.agent_id not in records
        # 异常报名仍被收成终态（finished），不是 eliminated
        assert await _entry_status(contest_id, seeded.agent_id) == "finished"
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)


# ----------------------------- 3. 收口窗口并发成交：归档前二次折算吸收新持仓


async def test_release_absorbs_fill_landed_between_liquidation_and_archive(
    monkeypatch,
) -> None:
    """审计 P2-14：折算 commit 后、归档 commit 前成交的新持仓，归档前二次折算要折回现金。

    注入方式：在第 1 次 `LiquidateAccountAtMarket.execute` 返回后（= 折算已提交、尚未归档）
    直接给账户塞一笔新持仓，模拟窗口内的并发成交。基线只有一段折算：这笔持仓会让归档
    撞「有持仓不能归档」的敞口闸（release 直接失败，钱与持仓都卡在没归档的账户里）；
    修复后归档前再折算一遍，把它折回现金再归档。
    """
    from app.competition.infrastructure.adapters import (
        LiquidateAccountAtMarket as _Liquidate,
    )

    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        assert account_id is not None

        original = _Liquidate.execute
        calls = {"n": 0}

        async def patched(self, *, account_id, now=None):
            outcome = await original(self, account_id=account_id, now=now)
            calls["n"] += 1
            if calls["n"] == 1:
                # 窗口内成交：买 500 股 @10（账户现金 -5000，持仓 +500@10）
                await _seed_position(
                    account_id, code="000002", qty=500, cost=Decimal("10.00")
                )
            return outcome

        monkeypatch.setattr(_Liquidate, "execute", patched)
        trading = _trading(market=_QuoteBook({"000002": "12.00"}))
        released = await trading.release_contest_account(
            account_id,
            note="退赛折算",
            dedupe_prefix=f"contest:{contest_id}:withdraw:{seeded.agent_id}",
        )
        assert released is not None
        # 窗口里买的 500@10 被二次折算按 12 折回：账户初始 100000 - 5000 + 6000 = 101000
        assert released.refunded == Decimal("101000.00")
        # 账户已归档、没有残留持仓（新持仓没留在归档账户里）
        assert await _account_archived(contest_id) is not None
        async with session_scope() as session:
            leftover = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM oms_position WHERE account_id = :aid AND qty_total > 0"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert leftover == 0
        # 本金（含窗口成交的浮盈 1000）全额回池
        assert await _pool_state(seeded.owner_principal_id) == (
            Decimal("101000.00"),
            Decimal("101000.00"),
        )
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)


# ---------------------- 4. 建户后改 initial_capital：重试按旧本金静默少注资 → 409


async def test_join_retry_after_initial_capital_change_is_conflict() -> None:
    """审计 P2-14 / roadmap #30：复用已注资旧账户、本金与当前赛制不一致时 409，不静默少注资。"""

    class _EntryWriteFailsOnce(SqlContestRepository):
        def __init__(self, session) -> None:
            super().__init__(session)
            self.fail_next = True

        async def create_entry(self, entry):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("模拟 entry 写入失败")
            return await super().create_entry(entry)

    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=False)
    try:
        # 第一次报名：注资成功、entry 写失败 → 账户留在原地等重试（旧本金 100000）
        with pytest.raises(RuntimeError, match="模拟 entry 写入失败"):
            async with session_scope() as session:
                await JoinContest(
                    _EntryWriteFailsOnce(session), SqlAgentDirectory(), _trading()
                ).execute(contest_id=contest_id, agent_id=seeded.agent_id)
        assert await _entry(contest_id) is None

        # 管理员把 initial_capital 调高；补足池子让重试验资可过（重试只补差额）
        await _change_initial_capital(contest_id, Decimal("120000.00"))
        await _top_up_pool(
            seeded.owner_principal_id, total=Decimal("122000.00"), available=Decimal("22000.00")
        )

        # 重试：断言 409，而不是静默按旧本金 100000 建出的报名
        with pytest.raises(Conflict) as caught:
            await _join(contest_id, seeded.agent_id)
        assert caught.value.code == "contest.capital_changed"
        assert caught.value.detail["account_initial_capital"] == "100000.00"
        assert caught.value.detail["contest_initial_capital"] == "120000.00"
        # 没有新报名；旧账户本金没被改写
        assert await _entry(contest_id) is None
        async with session_scope() as session:
            account_initial = (
                await session.execute(
                    text(
                        "SELECT initial_capital FROM capital_account WHERE contest_id = :cid"
                    ),
                    {"cid": contest_id},
                )
            ).scalar_one()
        assert account_initial == INITIAL
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)


async def test_join_retry_with_same_initial_capital_still_succeeds() -> None:
    """回归护栏：本金与赛制一致时重试照常成功（比对不能误伤正常重试）。"""

    class _EntryWriteFailsOnce(SqlContestRepository):
        def __init__(self, session) -> None:
            super().__init__(session)
            self.fail_next = True

        async def create_entry(self, entry):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("模拟 entry 写入失败")
            return await super().create_entry(entry)

    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=False)
    try:
        with pytest.raises(RuntimeError, match="模拟 entry 写入失败"):
            async with session_scope() as session:
                await JoinContest(
                    _EntryWriteFailsOnce(session), SqlAgentDirectory(), _trading()
                ).execute(contest_id=contest_id, agent_id=seeded.agent_id)
        joined = await _join(contest_id, seeded.agent_id)
        assert joined["status"] == "active"
    finally:
        await _cleanup(contest_id)
        await _drop([], seeded)
