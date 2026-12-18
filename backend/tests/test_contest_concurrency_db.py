"""item 87 评审补强：报名/取消/结算的行锁交错与重放幂等（真实事务）。

为什么必须真库：这批判定全在「行锁何时释放」上——

- P2-01 报名曾把提交拆成两段：第一段提交即放锁，结算在窗口里落库后，报名费
  已扣、joined 事件却随第二段回滚，客户端拿到 409 还没有退款；
- P2-02 重放结算把已归档赛事翻回 finished；
- P2-03 取消报名不拿行锁，用陈旧 `prize_pool` 整行回写，吞掉并发报名的报名费；
- P2-04 上述锁语义此前没有任何自动化覆盖。

Fake 证明不了「另一个事务真的被锁挡住」，所以这里用 `asyncio.Event` 在仓储
方法里设闸门：让一个事务停在 commit 前（或读到旧值之后），另一个事务必然撞锁，
再按事件顺序断言。闸门只在指定钩子点触发一次。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text

import app.competition.application.contests as contests_module
from app.competition.application.contests import (
    CancelContest,
    CancelEntry,
    JoinContest,
)
from app.competition.domain.models import Contest, ContestStatus, Duration
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import CN_TZ, now_cn
from tests.test_contest_entry_fee_pool import (
    FEE,
    INITIAL,
    Seeded,
    _drop,
    _pool_state,
    _seed_agent,
    _trading,
    _transfers,
)
from tests.test_contest_settlement_db import (
    _create_running_contest,
    _end_contest,
    _settle,
    _settled_at,
    _write_snapshot,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

# 固定交易日（2026-12-15 周二，非休市日）与当日盘中时钟：结算/报名日断言不随真实运行日漂移。
FIXED_TRADING_DAY = date(2026, 12, 15)
FIXED_TRADING_NOW = datetime(2026, 12, 15, 10, 0, tzinfo=CN_TZ)


# ---------------------------------------------------------------- 造数与读回


async def _create_applying_contest(
    *, entry_fee: Decimal = Decimal("0.00"), prize_pool: Decimal = Decimal("0.00")
) -> int:
    """报名中（phase=applying）：报名与取消报名都放行。"""
    today = now_cn().date()
    contest = Contest(
        id=None,
        name="item87 取消并发用例赛",
        start_date=today + timedelta(days=7),
        end_date=today + timedelta(days=37),
        duration=Duration.SPRINT_30,
        status=ContestStatus.APPLYING,
        entry_fee=entry_fee,
        initial_capital=INITIAL,
        prize_pool=prize_pool,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
    assert created.id is not None
    return created.id


async def _entries(contest_id: int) -> dict[uuid.UUID, tuple[str, uuid.UUID | None]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, status, account_id FROM contest_entry "
                    "WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


async def _contest_status(contest_id: int) -> str:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT status FROM contest WHERE id = :cid"),
                {"cid": contest_id},
            )
        ).scalar_one()


async def _join_with(contest_id: int, agent_id: uuid.UUID, repo_factory) -> dict:
    async with session_scope() as session:
        return await JoinContest(
            repo_factory(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)


async def _cancel_entry_with(
    contest_id: int, agent_id: uuid.UUID, repo_factory
) -> dict:
    async with session_scope() as session:
        return await CancelEntry(repo_factory(session), _trading()).execute(
            contest_id=contest_id, agent_id=agent_id
        )


async def _cancel_contest_with(contest_id: int, repo_factory=None) -> dict:
    async with session_scope() as session:
        repo = (repo_factory or SqlContestRepository)(session)
        return await CancelContest(repo, _trading()).execute(contest_id=contest_id)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded() -> Seeded:
    created = await _seed_agent(pool_available=INITIAL)
    try:
        yield created
    finally:
        await _drop([], created)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded_room() -> Seeded:
    """池子够一次报名（初始资金 + 报名费），用于验证被拒时一分钱没动。"""
    created = await _seed_agent(pool_available=INITIAL + FEE)
    try:
        yield created
    finally:
        await _drop([], created)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded_room_pair():
    first = await _seed_agent(pool_available=INITIAL + FEE)
    second = await _seed_agent(pool_available=INITIAL + FEE)
    try:
        yield first, second
    finally:
        await _drop([], first)
        await _drop([], second)


# ---------------------------------------------------------------- 事务闸门


class _GatedRepo(SqlContestRepository):
    """在指定钩子点停住，让测试按事件顺序编排两个事务。

    `gate` 在钩子点置位（测试据此启动第二个事务）；`release` 由测试放行。
    只触发一次——重试/后续 commit 不再停。
    """

    def __init__(
        self, session, *, gate: asyncio.Event, release: asyncio.Event
    ) -> None:
        super().__init__(session)
        self._gate = gate
        self._release = release
        self._fired = False

    async def _hold(self) -> None:
        if self._fired:
            return
        self._fired = True
        self._gate.set()
        try:
            await asyncio.wait_for(self._release.wait(), timeout=10)
        except TimeoutError:  # pragma: no cover - 防测试自身挂死
            pass


class _CommitGateRepo(_GatedRepo):
    """commit 前停住：此时事务已写完、行锁仍在手里。"""

    async def commit(self) -> None:
        await self._hold()
        await super().commit()


class _GetEntryGateRepo(_GatedRepo):
    """读到报名行之后停住：模拟「取消报名读完旧值、并发报名随后提交」。"""

    async def get_entry(self, contest_id: int, agent_id: uuid.UUID):
        result = await super().get_entry(contest_id, agent_id)
        await self._hold()
        return result


class _Clock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


async def _wait(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=10)


# ---------------------------------------------------------------- P2-01 / P2-04②


async def test_join_lock_blocks_settle_until_commit_and_settle_sees_entry(
    seeded: Seeded, monkeypatch
) -> None:
    """报名持锁到唯一一次提交：结算在锁上等，提交后能看到这条报名（不再有 409 窗口）。

    确定性交错：报名事务在 commit 前被闸门停住（锁未放），测试把时钟拨到跨日、
    启动结算并断言它没有返回；放行后报名提交，结算拿到锁并结算**这条**报名。
    旧实现第一段 commit 就放锁，结算会在窗口里先落库，报名随后二次校验抛
    `contest.settled`——报名费已扣、entry 回滚，客户端只拿到 409。
    """
    today = FIXED_TRADING_DAY
    contest_id = await _create_running_contest(
        prize_pool=Decimal("1000.00"), end_date=today, today=today
    )
    gate, release = asyncio.Event(), asyncio.Event()
    try:
        await _write_snapshot(
            contest_id,
            seeded.agent_id,
            trade_date=today,
            rank=1,
            return_pct="0.1000",
            equity="110000.00",
        )
        # 赛末当天报名：phase=running，闸门放行。
        clock = _Clock(FIXED_TRADING_NOW)
        monkeypatch.setattr(contests_module, "now_cn", clock)
        join_task = asyncio.create_task(
            _join_with(
                contest_id,
                seeded.agent_id,
                lambda session: _CommitGateRepo(session, gate=gate, release=release),
            )
        )
        await _wait(gate)
        # 报名事务停在 commit 前（行锁未放）；把时钟拨到跨日，结算视角 phase=settling。
        clock.value = FIXED_TRADING_NOW + timedelta(days=1)
        settle_task = asyncio.create_task(_settle(contest_id, today=today))
        await asyncio.sleep(0.3)
        assert not settle_task.done(), "结算在报名提交前就返回了：行锁没有持有到 commit"

        release.set()
        await asyncio.wait_for(join_task, timeout=10)
        result = await asyncio.wait_for(settle_task, timeout=10)

        assert result["already_settled"] is False
        # 结算看到了已提交的报名：按冻结快照发奖，而不是空赛结算。
        assert [item["agent_id"] for item in result["paid"]] == [seeded.agent_id]
        entries = await _entries(contest_id)
        # 结算看到了这条报名并发奖；赛后报名置 finished 终态（审计 P2-11），不是 active。
        assert entries[seeded.agent_id][0] == "finished"
        assert await _contest_status(contest_id) == "finished"
    finally:
        await _drop([contest_id], seeded)


async def test_join_after_settle_is_rejected_without_charging(seeded_room: Seeded) -> None:
    """结算先提交 → 报名必须 409 `contest.settled`，且不落 entry、不动本金池。"""
    contest_id = await _create_running_contest(entry_fee=FEE)
    try:
        await _end_contest(contest_id)
        await _settle(contest_id)
        before = await _pool_state(seeded_room.owner_principal_id)

        with pytest.raises(Conflict) as exc:
            await _join_with(
                contest_id, seeded_room.agent_id, SqlContestRepository
            )

        assert exc.value.code == "contest.settled"
        assert await _entries(contest_id) == {}
        assert await _pool_state(seeded_room.owner_principal_id) == before
    finally:
        await _drop([contest_id], seeded_room)


# ---------------------------------------------------------------- P2-04①


async def test_settle_waits_for_contest_row_lock_holder(seeded: Seeded) -> None:
    """另一事务持 `FOR UPDATE` 时，结算必须在锁上等待，释放后才完成。"""
    contest_id = await _create_running_contest()
    try:
        await _end_contest(contest_id)
        async with session_scope() as session:
            await session.execute(
                text("SELECT id FROM contest WHERE id = :cid FOR UPDATE"),
                {"cid": contest_id},
            )
            settle_task = asyncio.create_task(_settle(contest_id))
            await asyncio.sleep(0.3)
            assert not settle_task.done(), "结算没有等待行锁：FOR UPDATE 被绕过了"
            await session.commit()

        result = await asyncio.wait_for(settle_task, timeout=10)
        assert result["already_settled"] is False
        assert await _contest_status(contest_id) == "finished"
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------------------------------- P2-02


async def test_replayed_settle_keeps_archived_status(seeded: Seeded) -> None:
    """FINISHED → ARCHIVED 后重放结算：幂等补收口，不能把归档翻回 finished。"""
    contest_id = await _create_running_contest()
    try:
        await _end_contest(contest_id)
        await _settle(contest_id)
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET status = 'archived' WHERE id = :cid"),
                {"cid": contest_id},
            )
            await session.commit()
        settled_at = await _settled_at(contest_id)

        result = await _settle(contest_id)

        assert result["already_settled"] is True
        assert result["status"] == "archived"
        assert await _contest_status(contest_id) == "archived"
        assert await _settled_at(contest_id) == settled_at
    finally:
        await _drop([contest_id], seeded)


# ---------------------------------------------------------------- P2-03


async def test_cancel_entry_and_join_serialize_on_contest_lock(
    seeded_room_pair,
) -> None:
    """取消报名 × 并发报名：奖金池按锁内最新值扣减，不能被陈旧整行回写吞掉。

    确定性交错：取消事务在 `get_entry` 后停住（旧实现此时已读完 prize_pool 且没锁），
    并发报名随后提交；取消放行后必须看到「池子里有 A、B 两份报名费」再扣 A 的。
    旧实现用陈旧值回写，最终 prize_pool 变成 0（B 的报名费凭空消失）。
    """
    first, second = seeded_room_pair
    contest_id = await _create_applying_contest(entry_fee=FEE)
    gate, release = asyncio.Event(), asyncio.Event()
    try:
        await _join_with(contest_id, first.agent_id, SqlContestRepository)
        assert (await _entries(contest_id))[first.agent_id][0] == "active"
        cancel_task = asyncio.create_task(
            _cancel_entry_with(
                contest_id,
                first.agent_id,
                lambda session: _GetEntryGateRepo(session, gate=gate, release=release),
            )
        )
        await _wait(gate)
        join_task = asyncio.create_task(
            _join_with(contest_id, second.agent_id, SqlContestRepository)
        )
        await asyncio.sleep(0.3)
        assert not join_task.done(), "取消报名没有持锁：并发报名在取消提交前就完成了"

        release.set()
        await asyncio.wait_for(cancel_task, timeout=10)
        await asyncio.wait_for(join_task, timeout=10)

        entries = await _entries(contest_id)
        assert entries[first.agent_id][0] == "cancelled"
        assert entries[second.agent_id][0] == "active"
        # 奖金池 = 仅剩的在册报名费（B 的一份）；旧实现这里是 0。
        async with session_scope() as session:
            pool = (
                await session.execute(
                    text("SELECT prize_pool FROM contest WHERE id = :cid"),
                    {"cid": contest_id},
                )
            ).scalar_one()
        assert pool == FEE
    finally:
        await _drop([contest_id], first)
        await _drop([contest_id], second)


# ---------------------------------------------------------------- P2-04③


async def test_settle_and_cancel_contest_only_one_wins(seeded: Seeded) -> None:
    """结算与整场取消抢同一把行锁：先提交者赢，后到者看到终态后拒绝。"""
    settle_first = await _create_running_contest()
    cancel_first = await _create_running_contest()
    try:
        # 方向一：结算先提交 → 取消必须看到 settled_at 并拒绝。
        await _end_contest(settle_first)
        gate, release = asyncio.Event(), asyncio.Event()
        settle_task = asyncio.create_task(
            _settle(
                settle_first,
                repo_factory=lambda session: _CommitGateRepo(
                    session, gate=gate, release=release
                ),
            )
        )
        await _wait(gate)
        cancel_task = asyncio.create_task(_cancel_contest_with(settle_first))
        await asyncio.sleep(0.3)
        assert not cancel_task.done(), "取消在结算提交前就返回了：两者没有串行化"
        release.set()
        await asyncio.wait_for(settle_task, timeout=10)
        with pytest.raises(Conflict) as exc:
            await asyncio.wait_for(cancel_task, timeout=10)
        assert exc.value.code == "contest.settled"
        assert await _contest_status(settle_first) == "finished"

        # 方向二：取消先提交 → 结算必须看到 cancelled 并拒绝。
        await _end_contest(cancel_first)
        gate, release = asyncio.Event(), asyncio.Event()
        cancel_task = asyncio.create_task(
            _cancel_contest_with(
                cancel_first,
                lambda session: _CommitGateRepo(session, gate=gate, release=release),
            )
        )
        await _wait(gate)
        settle_task = asyncio.create_task(_settle(cancel_first))
        await asyncio.sleep(0.3)
        assert not settle_task.done(), "结算在取消提交前就返回了：两者没有串行化"
        release.set()
        await asyncio.wait_for(cancel_task, timeout=10)
        with pytest.raises(Conflict) as exc:
            await asyncio.wait_for(settle_task, timeout=10)
        assert exc.value.code == "contest.not_finished"
        assert await _contest_status(cancel_first) == "cancelled"
        assert await _settled_at(cancel_first) is None
    finally:
        await _drop([settle_first, cancel_first], seeded)


# ---------------------------------------------------------------- P3


async def test_refund_pool_fee_without_dedupe_key_moves_money(seeded: Seeded) -> None:
    """`dedupe_key=None` 时退款不再静默空操作：按 amount 直接动钱（评审 P3-01）。"""
    trading = _trading()
    before = await _pool_state(seeded.owner_principal_id)
    assert await trading.charge_pool_fee(
        seeded.owner_principal_id, FEE, note="p3-none", dedupe_key=None
    )
    assert await _pool_state(seeded.owner_principal_id) == (
        before[0] - FEE,
        before[1] - FEE,
    )
    assert await trading.refund_pool_fee(
        seeded.owner_principal_id, FEE, note="p3-none", dedupe_key=None
    )
    assert await _pool_state(seeded.owner_principal_id) == before
    rows = [row for row in await _transfers(seeded.owner_principal_id) if row[2] == "p3-none"]
    assert [(row[0], row[1]) for row in rows] == [("fee", FEE), ("refund", FEE)]


async def test_settlement_records_gap_for_prize_winner_without_account(
    seeded: Seeded,
) -> None:
    """有冻结名次与奖金、却没有比赛账户：不发钱，但必须记 gap（评审 P3-05）。"""
    contest_id = await _create_running_contest(prize_pool=Decimal("1000.00"))
    try:
        await _join_with(contest_id, seeded.agent_id, SqlContestRepository)
        await _end_contest(contest_id)
        await _write_snapshot(
            contest_id,
            seeded.agent_id,
            trade_date=previous_trading_day(now_cn().date()),
            rank=1,
            return_pct="0.1000",
            equity="110000.00",
        )
        async with session_scope() as session:
            await session.execute(
                text(
                    "UPDATE contest_entry SET account_id = NULL "
                    "WHERE contest_id = :cid AND agent_id = :aid"
                ),
                {"cid": contest_id, "aid": seeded.agent_id},
            )
            await session.commit()

        result = await _settle(contest_id)

        assert result["paid"] == []
        assert f"agent:{seeded.agent_id}.account.missing" in result["gaps"]
    finally:
        await _drop([contest_id], seeded)
