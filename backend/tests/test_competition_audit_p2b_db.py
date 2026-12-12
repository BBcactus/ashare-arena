"""竞赛域审计 P2 第二批 A（Orca 跟踪项 109）真库用例：P2-05 列表口径 / P2-06 推进+下发 / P2-08 作业窗口。

为什么必须真库：这三条都发生在「库内行 + 事务 + 事件表」的交界处——

- P2-05：`GET /contests?status=running` 的过滤口径要与返回体按日期推导的相位一致，
  要真库行才能证明 SQL 读出的 status 与应用层 phase 不再两套话；
- P2-06：赛期推进要把库内 status 写回、投 `contest.status_changed`、给已报名者
  `contest.announced`（进事件表并入 wake_policy），重复跑只此一条——Fake repo 的
  dedupe 只是内存集合，证明不了事件表唯一约束真的挡住重放；
- P2-08：旧实现 `list_contests(limit=200, order id desc)` 的截窗发生在 SQL 里，
  必须在 200+ 行真表上证明「最早的长期赛事仍在候选」，以及
  `settled_at IS NULL + status` 的 SQL 过滤与终态集合口径一致。

临时库（`arena_fix109_*`）跑，seed/cleanup 复用 `test_contest_entry_fee_pool` 的
基础设施；所有测试行名带 `p2b-` 前缀，便于兜底清理。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.competition.application.contests import (
    AdvanceContestPhases,
    JoinContest,
    ListContests,
    ScanContestBusts,
)
from app.competition.domain.models import (
    Contest,
    ContestStatus,
    Duration,
    EntryStatus,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from tests.test_competition import FakeDirectory, FakeTrading
from tests.test_contest_entry_fee_pool import (
    FEE,
    INITIAL,
    POOL,
    Seeded,
    _drop,
    _seed_agent,
    _trading,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _today() -> date:
    return now_cn().date()


async def _create_contest_row(
    *,
    name: str,
    status: ContestStatus,
    start: date,
    end: date,
    settled_at: datetime | None = None,
) -> int:
    contest = Contest(
        id=None,
        name=name,
        start_date=start,
        end_date=end,
        duration=Duration.SPRINT_30,
        status=status,
        entry_fee=FEE,
        initial_capital=INITIAL,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
        if settled_at is not None:
            await session.execute(
                text("UPDATE contest SET settled_at = :ts WHERE id = :cid"),
                {"ts": settled_at, "cid": created.id},
            )
        await session.commit()
        assert created.id is not None
        return created.id


async def _event_count(event_type: str, contest_id: int, *, to: str | None = None) -> int:
    async with session_scope() as session:
        sql = (
            "SELECT count(*) FROM event WHERE type = :type AND subject_type = 'contest' "
            "AND subject_id = :cid"
        )
        params: dict = {"type": event_type, "cid": str(contest_id)}
        if to is not None:
            sql += " AND payload->>'to' = :to"
            params["to"] = to
        return int((await session.execute(text(sql), params)).scalar_one())


async def _contest_status(contest_id: int) -> str:
    async with session_scope() as session:
        return str(
            (
                await session.execute(
                    text("SELECT status FROM contest WHERE id = :cid"), {"cid": contest_id}
                )
            ).scalar_one()
        )


# ---------------------------------------------------------------- P2-05 列表口径（真库）


async def test_list_contests_real_db_filters_by_phase_and_carries_stored_status() -> None:
    """到期未推进的赛事：库里 applying、显示 running，`status=running` 过滤查得到。

    旧实现在 SQL 按 `contest.status` 过滤（`running` 查 0 行），返回体却是 phase
    （`running`）——同一接口两套口径（审计 P2-05）。
    """
    due = await _create_contest_row(
        name="p2b-到期未推进", status=ContestStatus.APPLYING,
        start=_today(), end=_today() + timedelta(days=20),
    )
    future = await _create_contest_row(
        name="p2b-未到期", status=ContestStatus.APPLYING,
        start=_today() + timedelta(days=5), end=_today() + timedelta(days=35),
    )
    try:
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            running = await ListContests(repo).execute(status="running", limit=200)
            ids = {item["id"] for item in running}
            assert due in ids
            assert future not in ids
            row = next(item for item in running if item["id"] == due)
            assert row["status"] == "running"
            assert row["stored_status"] == "applying"

            applying = await ListContests(repo).execute(status="applying", limit=200)
            applying_ids = {item["id"] for item in applying}
            assert future in applying_ids
            assert due not in applying_ids
    finally:
        await _drop([due, future], None)


# ---------------------------------------------------------------- P2-06 赛期推进（真库）


@pytest_asyncio.fixture(loop_scope="session")
async def seeded_agent() -> Seeded:
    return await _seed_agent(pool_available=POOL)


async def test_advance_due_contest_starts_and_announces_once(seeded_agent: Seeded) -> None:
    """到期赛事被推进为 running；已报名者收到**一条** announce + status_changed；重跑幂等。

    审计 P2-06：phase 自动 running、闸门放行，但库内 status 停在 applying，事件表里
    `contest.announced` / `contest.status_changed` 一条都不会有。
    """
    cid = await _create_contest_row(
        name="p2b-待自动开赛", status=ContestStatus.APPLYING,
        start=_today(), end=_today() + timedelta(days=20),
    )
    try:
        async with session_scope() as session:
            await JoinContest(
                SqlContestRepository(session), SqlAgentDirectory(), _trading()
            ).execute(contest_id=cid, agent_id=seeded_agent.agent_id)

        async with session_scope() as session:
            result = await AdvanceContestPhases(
                SqlContestRepository(session), _trading()
            ).execute()
        assert {"contest_id": cid, "from": "applying", "to": "running"} in result["advanced"]
        assert await _contest_status(cid) == "running"
        assert await _event_count("contest.status_changed", cid, to="running") == 1
        assert await _event_count("contest.announced", cid) == 1

        # 重复跑：赛事不再是候选，事件表不多发（dedupe 键在真库唯一索引上兜底）。
        async with session_scope() as session:
            second = await AdvanceContestPhases(
                SqlContestRepository(session), _trading()
            ).execute()
        assert all(item["contest_id"] != cid for item in second["advanced"])
        assert await _event_count("contest.status_changed", cid, to="running") == 1
        assert await _event_count("contest.announced", cid) == 1
        # 老场补绑路径：announce 时把模板提示词写回本场（P2-06 复用同一实现）。
        async with session_scope() as session:
            bound = (
                await session.execute(
                    text("SELECT prompt_text IS NOT NULL FROM contest WHERE id = :cid"),
                    {"cid": cid},
                )
            ).scalar_one()
        assert bound is True
    finally:
        await _drop([cid], seeded_agent)


# ---------------------------------------------------------------- P2-08 作业候选窗口（真库）


async def test_list_unsettled_contests_sql_filter_no_window() -> None:
    """SQL 候选 = 未结算 + 生命周期状态；无 200 截窗、终态/已结算不进。"""
    ids: dict[str, int] = {}
    for label, status, offset_start, offset_end, settled in (
        ("applying-到期", ContestStatus.APPLYING, -1, 20, None),
        ("running-期内", ContestStatus.RUNNING, -5, 15, None),
        ("settling-期后", ContestStatus.SETTLING, -40, -1, None),
        ("running-已结算", ContestStatus.RUNNING, -5, 15, now_cn()),
        ("applying-已取消", ContestStatus.CANCELLED, -5, 15, None),
        ("applying-已归档", ContestStatus.ARCHIVED, -5, 15, None),
    ):
        ids[label] = await _create_contest_row(
            name=f"p2b-候选-{label}",
            status=status,
            start=_today() + timedelta(days=offset_start),
            end=_today() + timedelta(days=offset_end),
            settled_at=settled,
        )
    # 300 行 running 期内填充：证明没有「最新 200 场」窗口。
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO contest (name, status, duration, start_date, end_date) "
                "SELECT 'p2b-填充-' || g, 'running', 'season_90', "
                "CURRENT_DATE - INTERVAL '2 days', CURRENT_DATE + INTERVAL '88 days' "
                "FROM generate_series(1, 300) g"
            )
        )
        await session.commit()
    try:
        async with session_scope() as session:
            rows = await SqlContestRepository(session).list_unsettled_contests()
        returned = {row.id for row in rows}
        assert ids["applying-到期"] in returned
        assert ids["running-期内"] in returned
        assert ids["settling-期后"] in returned  # settling 未结算仍是候选（结算作业也要跑）
        assert ids["running-已结算"] not in returned
        assert ids["applying-已取消"] not in returned
        assert ids["applying-已归档"] not in returned
        # id 升序（最早创建的长期赛事排最前，不会被截掉）。
        assert list(rows) == sorted(rows, key=lambda row: row.id or 0)
        assert len(returned) > 300  # 无 200 窗口
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM contest WHERE name LIKE 'p2b-填充-%'")
            )
            await session.commit()
        await _drop(list(ids.values()), None)


async def test_scan_busts_reaches_oldest_contest_in_real_db(
    seeded_agent: Seeded,
) -> None:
    """200+ 场赛事时，最早创建的长期赛仍能爆仓出局（审计 P2-08 的真实形态）。"""
    # 第 1 步：先建「老」的长期赛（id 最小），报名。
    old = await _create_contest_row(
        name="p2b-长期年赛", status=ContestStatus.APPLYING,
        start=_today() - timedelta(days=100), end=_today() + timedelta(days=200),
    )
    async with session_scope() as session:
        entry = await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=old, agent_id=seeded_agent.agent_id)
    # 第 2 步：垫 210 场更新的 running 赛事（把老赛挤出旧实现的 limit=200 窗口）。
    filler_ids: list[int] = []
    async with session_scope() as session:
        result = await session.execute(
            text(
                "INSERT INTO contest (name, status, duration, start_date, end_date) "
                "SELECT 'p2b-年赛填充-' || g, 'running', 'season_90', "
                "CURRENT_DATE - INTERVAL '1 day', CURRENT_DATE + INTERVAL '89 days' "
                "FROM generate_series(1, 210) g RETURNING id"
            )
        )
        filler_ids = [int(row[0]) for row in result.fetchall()]
        await session.commit()
    try:
        # 账户净值 -92%（低于默认爆仓线 -90%）；行情源不参与（持仓 0）。
        trading = FakeTrading()
        from app.competition.domain.ports import AccountSnapshot

        account_id = uuid.UUID(str(entry["account_id"]))
        trading.snapshots[account_id] = AccountSnapshot(
            account_id=account_id,
            initial_capital=INITIAL,
            cash=Decimal("8000.00"),
            market_value=Decimal("0.00"),
            equity=Decimal("8000.00"),
            positions=0,
            trades=0,
        )
        async with session_scope() as session:
            scan = await ScanContestBusts(
                SqlContestRepository(session), FakeDirectory(), trading
            ).execute()
        assert scan["scanned_contests"] >= 211
        # 对账字段：未结算候选总数 ≥ 当天 running 数（差值 = 未到期/已过赛期）。
        assert scan["unsettled_total"] >= scan["scanned_contests"]
        async with session_scope() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM contest_entry WHERE contest_id = :cid"),
                    {"cid": old},
                )
            ).scalar_one()
            elim_events = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM event WHERE type = 'contest.eliminated' "
                        "AND subject_id = :cid"
                    ),
                    {"cid": str(old)},
                )
            ).scalar_one()
        assert status == EntryStatus.ELIMINATED.value
        assert elim_events == 1
    finally:
        await _drop([old], seeded_agent)
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM contest WHERE id = ANY(:ids)"), {"ids": filler_ids}
            )
            await session.commit()
