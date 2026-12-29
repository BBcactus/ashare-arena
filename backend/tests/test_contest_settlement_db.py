"""item 87 真库回归：结算冻结快照 / 淘汰不复活 / 无快照不发奖 / 结算权与补收口。

为什么必须真库：这批缺陷都发生在「真实事务 + 归档清零 + 流水去重」的交界处：

- P1-01 归档把比赛账户的 `cash` / `initial_capital` 清零，赛后榜单按实时行情重估
  就变成全员 -100% 爆仓；
- P1-02 已淘汰账户还能继续交易，结算按**结算时点**净值重新判爆仓，回升后就继续拿奖；
- P1-03 账户缺失（快照为 None）的报名行仍按名次拿奖金；
- P1-07 结算按调用时刻行情重估，赛末领先者会被赛后价格翻转改写名次；
- P1-04/08 `settled_at` 最后才写、入口无锁，半途失败重放会把奖发给不同的人，
  短路分支也永不补收口（开发库 contest 1063 的形态）。

Fake 只能证明「调了哪个方法」，所以这些都在临时库上用真仓储 + 真适配器复现。
seed/cleanup 复用 `test_contest_entry_fee_pool` 的基础设施。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.competition.application.contests import (
    GetLeaderboard,
    JoinContest,
    SettleContest,
)
from app.competition.domain.models import (
    Contest,
    ContestStatus,
    Duration,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import now_cn
from tests.calendar_fixtures import FakeCalendarPort
from tests.test_contest_entry_fee_pool import (
    FEE,
    INITIAL,
    POOL,
    Seeded,
    _account_archived,
    _drop,
    _entry,
    _pool_state,
    _seed_agent,
    _trading,
    _transfers,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


# ---------------------------------------------------------------- 造数与读回


async def _create_running_contest(
    *,
    prize_pool: Decimal = Decimal("0.00"),
    entry_fee: Decimal = Decimal("0.00"),
    end_date=None,
    today=None,
) -> int:
    """一场进行中的比赛（先报名，报名闸门只放行 applying/running）。

    `today` 可显式传入固定交易日（默认沿用真实时钟，兼容既有依赖日期的用例）。
    """
    base_day = today or now_cn().date()
    contest = Contest(
        id=None,
        name="item87 结算用例赛",
        start_date=base_day - timedelta(days=10),
        end_date=end_date or base_day + timedelta(days=20),
        duration=Duration.SPRINT_30,
        status=ContestStatus.RUNNING,
        entry_fee=entry_fee,
        initial_capital=INITIAL,
        prize_pool=prize_pool,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
    assert created.id is not None
    return created.id


async def _end_contest(contest_id: int) -> None:
    """把赛期推成「已结束」（phase=settling），结算只允许发生在赛末。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest SET end_date = :end WHERE id = :cid"),
            {"end": previous_trading_day(now_cn().date()), "cid": contest_id},
        )
        await session.commit()


async def _join(contest_id: int, agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)


async def _write_snapshot(
    contest_id: int,
    agent_id: uuid.UUID,
    *,
    trade_date,
    rank: int,
    return_pct: str,
    equity: str,
) -> None:
    """直接落一行赛末冻结快照（15:10 收盘作业的产物）。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO leaderboard_snapshot "
                "(contest_id, agent_id, trade_date, rank, return_pct, equity) "
                "VALUES (:cid, :aid, :day, :rank, :ret, :equity)"
            ),
            {
                "cid": contest_id,
                "aid": agent_id,
                "day": trade_date,
                "rank": rank,
                "ret": Decimal(return_pct),
                "equity": Decimal(equity),
            },
        )
        await session.commit()


async def _set_entry_status(contest_id: int, agent_id: uuid.UUID, status: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE contest_entry SET status = :status, eliminated_at = now() "
                "WHERE contest_id = :cid AND agent_id = :aid"
            ),
            {"status": status, "cid": contest_id, "aid": agent_id},
        )
        await session.commit()


async def _set_entry_account(
    contest_id: int, agent_id: uuid.UUID, account_id: uuid.UUID
) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE contest_entry SET account_id = :acc "
                "WHERE contest_id = :cid AND agent_id = :aid"
            ),
            {"acc": account_id, "cid": contest_id, "aid": agent_id},
        )
        await session.commit()


async def _set_contest_cash(
    contest_id: int, agent_id: uuid.UUID, cash: Decimal
) -> None:
    """改比赛账户现金（模拟赛末/结算时点的实时净值与冻结快照不一致）。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE capital_account SET cash = :cash "
                "WHERE contest_id = :cid AND owner_agent_id = :aid"
            ),
            {"cash": cash, "cid": contest_id, "aid": agent_id},
        )
        await session.commit()


async def _settle(
    contest_id: int, *, repo_factory=None, today=None, **kwargs
) -> dict:
    async with session_scope() as session:
        repo = (repo_factory or SqlContestRepository)(session)
        # 本文件的结算日恒为「最近一个交易日」（`_end_contest`）；并发用例会把结算时钟
        # 拨到「跨日后」，届时 end_date 仍要在日历覆盖内。把最近交易日与今天都给出来。
        # `today` 可显式固定交易日，避免用例结论随真实运行日/周末漂移。
        base_day = today or now_cn().date()
        return await SettleContest(
            repo,
            SqlAgentDirectory(),
            _trading(),
            FakeCalendarPort([previous_trading_day(base_day), base_day]),
        ).execute(contest_id=contest_id, **kwargs)


async def _leaderboard(contest_id: int) -> dict:
    async with session_scope() as session:
        result = await GetLeaderboard(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=contest_id)
    return result.fact


async def _prize_ledger(contest_id: int) -> list[tuple[uuid.UUID, Decimal]]:
    """奖金流水：按入账顺序返回 (agent_id, 金额)。

    奖金进的是**个人账户**（`ensure_personal_account(agent.principal_id)`），
    个人账户没有 `owner_agent_id`，要经 `agent.principal_id` 反查。
    """
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT g.id, l.delta_cash FROM oms_ledger l "
                    "JOIN capital_account a ON a.id = l.account_id "
                    "JOIN agent g ON g.principal_id = a.principal_id "
                    "WHERE l.note = :note ORDER BY l.id"
                ),
                {"note": f"contest:{contest_id}:prize"},
            )
        ).all()
    return [(row[0], row[1]) for row in rows]


async def _records(contest_id: int) -> dict[uuid.UUID, tuple]:
    """agent_record：agent_id → (return_pct, rank, win_rate, bust_rate)。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, return_pct, rank, win_rate, bust_rate "
                    "FROM agent_record WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return {
        row[0]: (Decimal(str(row[1])), row[2], Decimal(str(row[3])), Decimal(str(row[4])))
        for row in rows
    }


async def _settled_at(contest_id: int):
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT settled_at FROM contest WHERE id = :cid"),
                {"cid": contest_id},
            )
        ).scalar_one()


async def _contest_prize_pool(contest_id: int) -> Decimal:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT prize_pool FROM contest WHERE id = :cid"),
                {"cid": contest_id},
            )
        ).scalar_one()


@pytest_asyncio.fixture(loop_scope="session")
async def seeded() -> Seeded:
    created = await _seed_agent(pool_available=INITIAL)
    try:
        yield created
    finally:
        await _drop([], created)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded_pair():
    first = await _seed_agent(pool_available=INITIAL)
    second = await _seed_agent(pool_available=INITIAL)
    try:
        yield first, second
    finally:
        await _drop([], first)
        await _drop([], second)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded_fee():
    """多给一份初始资金做余量：重试时的验资只看池子，不知道本金已在账户里。"""
    created = await _seed_agent(pool_available=POOL + INITIAL)
    try:
        yield created
    finally:
        await _drop([], created)


# ---------------------------------------------------------------- P1-01


async def test_settled_leaderboard_reads_frozen_snapshot_not_archived_accounts(
    seeded: Seeded,
) -> None:
    """结算归档把账户清零后，榜单仍按赛末冻结快照给出收益/名次，而不是 -100% 爆仓。"""
    contest_id = await _create_running_contest()
    try:
        await _join(contest_id, seeded.agent_id)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            seeded.agent_id,
            trade_date=final_day,
            rank=1,
            return_pct="0.2000",
            equity="120000.00",
        )

        result = await _settle(contest_id)
        assert result["already_settled"] is False
        # 赛后账户已归档清零（P1-01 的触发条件）
        assert await _account_archived(contest_id) is not None
        assert await _entry(contest_id) is not None

        board = await _leaderboard(contest_id)
        row = board["items"][0]
        assert row["rank"] == 1
        assert Decimal(row["return_pct"]) == Decimal("0.2")
        assert Decimal(row["equity"]) == Decimal(120000)
        assert row["bust"] is False
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------------------------------- P1-02


async def test_settlement_excludes_eliminated_entry_even_if_account_recovered(
    seeded_pair,
) -> None:
    """已淘汰者不复活：账户回升到 +20% 也不发奖，战绩 bust_rate 由报名状态推导。"""
    first, second = seeded_pair
    contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
    try:
        await _join(contest_id, first.agent_id)
        await _join(contest_id, second.agent_id)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        # first 早已淘汰（赛程中段），second 是赛末唯一在册选手。
        await _set_entry_status(contest_id, first.agent_id, "eliminated")
        await _write_snapshot(
            contest_id,
            first.agent_id,
            trade_date=final_day - timedelta(days=3),
            rank=1,
            return_pct="-0.2000",
            equity="80000.00",
        )
        await _write_snapshot(
            contest_id,
            second.agent_id,
            trade_date=final_day,
            rank=1,
            return_pct="0.1000",
            equity="110000.00",
        )
        # 淘汰后账户继续交易「涨回来」：结算时点的实时净值反超。
        await _set_contest_cash(contest_id, first.agent_id, Decimal("120000.00"))
        await _set_contest_cash(contest_id, second.agent_id, Decimal("110000.00"))

        result = await _settle(contest_id)

        assert [item["agent_id"] for item in result["paid"]] == [second.agent_id]
        assert await _prize_ledger(contest_id) == [
            (second.agent_id, Decimal("500.00"))
        ]
        records = await _records(contest_id)
        assert records[first.agent_id][3] == Decimal("1.0000")  # bust_rate=1
        assert records[second.agent_id][3] == Decimal("0.0000")
        # 淘汰者的名次/收益取它最后一次快照，不按结算瞬间回升后的净值
        assert records[first.agent_id][0] == Decimal("-0.2000")
    finally:
        await _drop([contest_id], first)
        await _drop([contest_id], second)


# ---------------------------------------------------------------- P1-03


async def test_settlement_skips_entry_without_snapshot_or_account(
    seeded_pair,
) -> None:
    """无快照/账户缺失的报名不赋名次与奖金，只记 gap；不写战绩行。"""
    first, second = seeded_pair
    contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
    try:
        await _join(contest_id, first.agent_id)
        await _join(contest_id, second.agent_id)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            first.agent_id,
            trade_date=final_day,
            rank=1,
            return_pct="0.1000",
            equity="110000.00",
        )
        # second 的比赛账户行已不存在（数据不一致）：快照取不到，但 account_id 仍在。
        await _set_entry_account(contest_id, second.agent_id, uuid.uuid4())

        with pytest.raises(Conflict) as caught:
            await _settle(contest_id)
        assert caught.value.code == "settlement.active_snapshot_missing"
        assert caught.value.detail["entries"] == 1

        result = await _settle(
            contest_id,
            accept_final_day_anomaly=True,
            reason="second 快照漏采人工确认",
        )

        assert "settlement.active_snapshot_waived" in result["gaps"]
        assert [item["agent_id"] for item in result["paid"]] == [first.agent_id]
        assert await _prize_ledger(contest_id) == [
            (first.agent_id, Decimal("500.00"))
        ]
        assert second.agent_id not in await _records(contest_id)
        assert any(
            gap.startswith(f"agent:{second.agent_id}.") for gap in result["gaps"]
        )
    finally:
        await _drop([contest_id], first)
        await _drop([contest_id], second)


# ---------------------------------------------------------------- P1-07


async def test_settlement_ranks_by_frozen_snapshot_not_live_prices(
    seeded_pair,
) -> None:
    """赛末领先者按冻结快照拿奖：结算时点价格翻转不能改写名次与奖金。"""
    first, second = seeded_pair
    contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
    try:
        await _join(contest_id, first.agent_id)
        await _join(contest_id, second.agent_id)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            first.agent_id,
            trade_date=final_day,
            rank=1,
            return_pct="0.2000",
            equity="120000.00",
        )
        await _write_snapshot(
            contest_id,
            second.agent_id,
            trade_date=final_day,
            rank=2,
            return_pct="0.1000",
            equity="110000.00",
        )
        # 结算时点的实时净值翻转：second 反超。
        await _set_contest_cash(contest_id, first.agent_id, Decimal("110000.00"))
        await _set_contest_cash(contest_id, second.agent_id, Decimal("120000.00"))

        result = await _settle(contest_id)

        # 冻结名次：first 第一（50%）、second 第二（30%）——与结算时点的实时净值无关。
        assert [item["agent_id"] for item in result["paid"]] == [
            first.agent_id,
            second.agent_id,
        ]
        assert await _prize_ledger(contest_id) == [
            (first.agent_id, Decimal("500.00")),
            (second.agent_id, Decimal("300.00")),
        ]
        board = await _leaderboard(contest_id)
        assert board["items"][0]["agent_id"] == first.agent_id
        assert board["items"][0]["rank"] == 1
    finally:
        await _drop([contest_id], first)
        await _drop([contest_id], second)


# ---------------------------------------------------------------- P1-08


class _FailFirstCommit(SqlContestRepository):
    """第一次 commit 前崩溃：模拟结算半途失败（奖金已入账、settled_at 未落库）。"""

    def __init__(self, session) -> None:
        super().__init__(session)
        self.failed = False

    async def commit(self) -> None:
        if not self.failed:
            self.failed = True
            raise RuntimeError("simulated crash before settle commit")
        await super().commit()


async def test_settlement_replay_does_not_pay_different_agents(
    seeded_pair,
) -> None:
    """半途失败重放：重放只认同一份冻结快照，奖金 dedupe 保证不因行情翻转改发给别人。"""
    first, second = seeded_pair
    contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
    try:
        await _join(contest_id, first.agent_id)
        await _join(contest_id, second.agent_id)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            first.agent_id,
            trade_date=final_day,
            rank=1,
            return_pct="0.2000",
            equity="120000.00",
        )
        await _write_snapshot(
            contest_id,
            second.agent_id,
            trade_date=final_day,
            rank=2,
            return_pct="0.1000",
            equity="110000.00",
        )
        # 第一次尝试：实时净值 second 领先 → 旧实现会给 second 发奖，随后 commit 崩溃。
        await _set_contest_cash(contest_id, first.agent_id, Decimal("110000.00"))
        await _set_contest_cash(contest_id, second.agent_id, Decimal("120000.00"))
        with pytest.raises(RuntimeError, match="simulated crash"):
            await _settle(contest_id, repo_factory=_FailFirstCommit)
        assert await _settled_at(contest_id) is None

        # 重放前行情再次翻转：first 反超。旧实现会给 first 也发一笔（两个不同的 dedupe key）。
        await _set_contest_cash(contest_id, first.agent_id, Decimal("130000.00"))
        await _set_contest_cash(contest_id, second.agent_id, Decimal("105000.00"))
        result = await _settle(contest_id)

        assert result["already_settled"] is False
        assert await _settled_at(contest_id) is not None
        # 冻结快照里 first 第一、second 第二：两次尝试都按同一份快照发奖，
        # 重放只命中 dedupe，不会因行情翻转改发给别人、也不会多发一笔。
        assert await _prize_ledger(contest_id) == [
            (first.agent_id, Decimal("500.00")),
            (second.agent_id, Decimal("300.00")),
        ]
    finally:
        await _drop([contest_id], first)
        await _drop([contest_id], second)


# ---------------------------------------------------------------- P1-06


class _FailFirstEntry(SqlContestRepository):
    """第一次 create_entry 失败：复现「扣了费但报名没落库 → 补偿退款 → 重试」。"""

    def __init__(self, session) -> None:
        super().__init__(session)
        self.failed = False

    async def create_entry(self, entry):
        if not self.failed:
            self.failed = True
            raise RuntimeError("simulated entry write failure")
        return await super().create_entry(entry)


async def test_retry_after_failed_entry_charges_fee_again(seeded_fee: Seeded) -> None:
    """报名失败→退款→重试：重试必须重新扣费，奖金池与本金池账实一致（审计 P1-06）。"""
    seeded = seeded_fee
    contest_id = await _create_running_contest(entry_fee=FEE)
    try:
        before_total, before_available = await _pool_state(seeded.owner_principal_id)
        with pytest.raises(RuntimeError, match="simulated entry write failure"):
            async with session_scope() as session:
                await JoinContest(
                    _FailFirstEntry(session), SqlAgentDirectory(), _trading()
                ).execute(contest_id=contest_id, agent_id=seeded.agent_id)

        # 第一次失败后：报名没落库，报名费已补偿退回（total 不变），本金已分配进
        # 比赛账户（available 少一份 INITIAL）。
        assert await _entry(contest_id) is None
        assert await _pool_state(seeded.owner_principal_id) == (
            before_total,
            before_available - INITIAL,
        )

        async with session_scope() as session:
            await JoinContest(
                SqlContestRepository(session), SqlAgentDirectory(), _trading()
            ).execute(contest_id=contest_id, agent_id=seeded.agent_id)

        # 重试：本金分配幂等不再动，报名费必须重新扣（total 与 available 同减 FEE）。
        assert await _pool_state(seeded.owner_principal_id) == (
            before_total - FEE,
            before_available - INITIAL - FEE,
        )
        prize_pool = await _contest_prize_pool(contest_id)
        assert prize_pool == FEE
        rows = await _transfers(seeded.owner_principal_id)
        # 顺序：先扣费、再注资（审计 P2-02 调序）；entry 写失败退报名费；
        # 重试只补扣报名费（注资按账户幂等命中，不重复动钱）。
        assert [row[0] for row in rows] == ["fee", "allocate", "refund", "fee"]
        assert [row[1] for row in rows] == [FEE, INITIAL, FEE, FEE]
        # 流水净额（fee − refund）必须等于奖金池：不能出现「钱退了、奖金池还在」。
        net = sum(
            row[1] if row[0] == "fee" else -row[1] if row[0] == "refund" else Decimal(0)
            for row in rows
        )
        assert net == prize_pool
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------------------------------- P1-04


async def test_already_settled_completion_releases_stray_account(
    seeded: Seeded,
) -> None:
    """已结算短路分支补收口：settled_at 已写但账户没归档（报名/结算交错的历史形态）。"""
    contest_id = await _create_running_contest()
    try:
        await _join(contest_id, seeded.agent_id)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            seeded.agent_id,
            trade_date=final_day,
            rank=1,
            return_pct="0.0000",
            equity="100000.00",
        )
        # 模拟「结算时看不到这条报名」：settled_at 已落库，账户仍 active。
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET settled_at = now() WHERE id = :cid"),
                {"cid": contest_id},
            )
            await session.commit()
        assert await _account_archived(contest_id) is None

        result = await _settle(contest_id)

        assert result["already_settled"] is True
        assert result["paid"] == []
        assert await _account_archived(contest_id) is not None
        assert await _pool_state(seeded.owner_principal_id) == (INITIAL, INITIAL)
    finally:
        await _drop([contest_id], seeded)
