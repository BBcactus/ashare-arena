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
    AnnounceContest,
    JoinContest,
    ListContests,
    ScanContestBusts,
    _frozen_ranks,
)
from app.competition.domain.models import (
    Contest,
    ContestEntry,
    ContestRankRecord,
    ContestStatus,
    Duration,
    EntryStatus,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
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


# ---------------------------------------------------------------- 评审收口 P1：列表窗口（真库）


async def test_list_contests_status_filter_survives_200_plus_rows_db() -> None:
    """>200 场时按状态过滤仍能取到老赛事（评审 P1：候选不得先截窗再过滤）。

    形态取自对抗性评审：10 running + 10 archived（id 小）+ 220 finished（id 小），
    再垫 210 draft（id 大）。旧实现先取「最新 200 行」再按相位过滤，
    三种 status 都返回 0 行；基线（全表按 status 取最新一页）返回非空。

    前缀带本次运行随机段（六轮 P2-1）：别的轮次崩在半路留下的同旧前缀行，既不再
    参与这里的断言（按 id 圈范围），也不会被这里的清理误删（LIKE 只按本次前缀）。
    """
    name_prefix = f"p2b-window-{uuid.uuid4().hex[:8]}-"
    created: dict[str, list[int]] = {"running": [], "archived": [], "finished": []}
    try:
        for status in ("running", "archived", "finished"):
            count = 220 if status == "finished" else 10
            async with session_scope() as session:
                ids = (
                    (
                        await session.execute(
                            text(
                                "INSERT INTO contest (name, status, duration, start_date, end_date) "
                                "SELECT :prefix || :status || '-' || g, :status, 'season_90', "
                                "CURRENT_DATE - INTERVAL '1 day', CURRENT_DATE + INTERVAL '30 days' "
                                "FROM generate_series(1, :count) g RETURNING id"
                            ),
                            {"prefix": name_prefix, "status": status, "count": count},
                        )
                    )
                    .scalars()
                    .all()
                )
                await session.commit()
            created[status] = [int(cid) for cid in ids]
        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO contest (name, status, duration, start_date, end_date) "
                    "SELECT :prefix || 'draft-' || g, 'draft', 'season_90', "
                    "CURRENT_DATE + INTERVAL '5 days', CURRENT_DATE + INTERVAL '35 days' "
                    "FROM generate_series(1, 210) g"
                ),
                {"prefix": name_prefix},
            )
            await session.commit()

        async with session_scope() as session:
            repo = SqlContestRepository(session)
            running = await ListContests(repo).execute(status="running", limit=200)
            archived = await ListContests(repo).execute(status="archived", limit=200)
            finished = await ListContests(repo).execute(status="finished", limit=50)
        # 六轮 P2-1：断言只圈「本次创建的 id」。共享测试库会被其它流的残留行污染，
        # 对 running/archived 返回集做精确相等会把别人的行算成这里的失败（四轮全量
        # 首轮 30 红即此因）。窗口 bug 要钉的不变量本来就是「我们垫的小 id 行必须
        # 全在页内」——旧实现先取最新 200 行再按相位过滤，210 条后插的 draft 占满窗口、
        # 这些一律返回 0 行，超集断言照样红；「返回集没有别人」不是本用例的契约。
        assert set(created["running"]) <= {item["id"] for item in running}
        assert set(created["archived"]) <= {item["id"] for item in archived}
        # 终态按 status 全表取最新一页：limit=50 必须返回满 50 行（基线口径）。
        # 原先「这一页全部是本次行」的子集断言已撤——残留流若有更新的 finished 行会
        # 合法占页，判它红是误报；截窗形态由 len==50 与上面两条超集共同兜住。
        assert len(finished) == 50
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM contest WHERE name LIKE :prefix"),
                {"prefix": f"{name_prefix}%"},
            )
            await session.commit()
        # 残留不变量：断言已改为按 id 圈范围，库脏不再红——清库责任回落到本用例：
        # 本次前缀的行删完必须归零，否则下一轮/别的用例拿到的是被污染的数据面。
        # 注入反证（六轮）：摘掉上面的 DELETE 或只删一半，这条断言必须红。
        async with session_scope() as session:
            left = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM contest WHERE name LIKE :prefix"),
                        {"prefix": f"{name_prefix}%"},
                    )
                ).scalar_one()
            )
        assert left == 0, f"本次前缀 {name_prefix!r} 残留 {left} 行未清"


# ---------------------------------------------------------------- 评审收口 P2-1：快照精度 round-trip


async def test_snapshot_roundtrip_keeps_rank_and_prize() -> None:
    """`save_rank_snapshots` 写入 →`get_settlement_snapshots` 读回：名次与奖金归属不变。

    评审 P2-1：写入按内存 6 位收益率排名，读回若被列精度截到 4 位，会重排并可能
    把第一名奖金发给另一个人。两组形态：
    - A 列精度截断：X 收益 0.081249（本金 10 万）/ Y 0.081241（本金 20 万）——
      4 位下都塌成 0.0812，旧实现由净值把 Y 顶到第 1；
    - B 净值 4 位差：同为 0.080000 时，净值 108000.004 的 W 必须压过 108000.00 的 Z
      （旧实现 equity 列 2 位把差吃掉、回落到 entry id）。
    """
    cid_a = await _create_contest_row(
        name="p2b-精度A", status=ContestStatus.RUNNING,
        start=_today() - timedelta(days=5), end=_today() + timedelta(days=15),
    )
    cid_b = await _create_contest_row(
        name="p2b-精度B", status=ContestStatus.RUNNING,
        start=_today() - timedelta(days=5), end=_today() + timedelta(days=15),
    )
    x, y, z, w = (uuid.uuid4() for _ in range(4))
    end = _today()
    try:
        async with session_scope() as session:
            await SqlContestRepository(session).save_rank_snapshots(
                [
                    ContestRankRecord(
                        contest_id=cid_a, agent_id=x, trade_date=end, rank=1,
                        return_pct=Decimal("0.081249"), equity=Decimal("108124.90"),
                    ),
                    ContestRankRecord(
                        contest_id=cid_a, agent_id=y, trade_date=end, rank=2,
                        return_pct=Decimal("0.081241"), equity=Decimal("216248.20"),
                    ),
                    ContestRankRecord(
                        contest_id=cid_b, agent_id=z, trade_date=end, rank=1,
                        return_pct=Decimal("0.080000"), equity=Decimal("108000.00"),
                    ),
                    ContestRankRecord(
                        contest_id=cid_b, agent_id=w, trade_date=end, rank=2,
                        return_pct=Decimal("0.080000"), equity=Decimal("108000.004"),
                    ),
                ]
            )
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            frozen_a = await repo.get_settlement_snapshots(cid_a, end)
            frozen_b = await repo.get_settlement_snapshots(cid_b, end)
        # 读回精度与写入一致（列 numeric(9,6) / numeric(18,4)）。
        assert frozen_a[x].return_pct == Decimal("0.081249")
        assert frozen_a[y].return_pct == Decimal("0.081241")
        assert frozen_b[w].equity == Decimal("108000.004")

        entries_a = [
            ContestEntry(id=1, contest_id=cid_a, agent_id=x, status=EntryStatus.ACTIVE),
            ContestEntry(id=2, contest_id=cid_a, agent_id=y, status=EntryStatus.ACTIVE),
        ]
        ranks_a, _ = _frozen_ranks(entries_a, frozen_a)
        assert ranks_a == {x: 1, y: 2}  # 收益率 6 位仍可区分 → X 第 1（奖金 50% 归 X）
        entries_b = [
            ContestEntry(id=1, contest_id=cid_b, agent_id=z, status=EntryStatus.ACTIVE),
            ContestEntry(id=2, contest_id=cid_b, agent_id=w, status=EntryStatus.ACTIVE),
        ]
        ranks_b, _ = _frozen_ranks(entries_b, frozen_b)
        assert ranks_b == {w: 1, z: 2}  # 净值 4 位差保住 → W 第 1
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM leaderboard_snapshot WHERE contest_id = ANY(:ids)"),
                {"ids": [cid_a, cid_b]},
            )
            await session.commit()
        await _drop([cid_a, cid_b], None)


# ---------------------------------------------------------------- 评审收口 P2-2：推进失败回滚（真库）


async def test_advance_failure_rolls_back_partial_writes(
    seeded_agent: Seeded, monkeypatch
) -> None:
    """失败发生在 `save_contest` 之后：库里状态不得变、status_changed 不得发（评审 P2-2）。

    注入 announce 抛 InvalidArgument（正是作业 catch 的类型）：没有每场 savepoint 时，
    失败场的 status 写与事件会随下一场的 commit 被带进库，出现
    「库内 running + status_changed 已投 + announced 0」而回执报 skipped 的假账。
    """
    burned = await _create_contest_row(
        name="p2b-推进失败场", status=ContestStatus.APPLYING,
        start=_today(), end=_today() + timedelta(days=20),
    )
    healthy = await _create_contest_row(
        name="p2b-推进正常场", status=ContestStatus.APPLYING,
        start=_today(), end=_today() + timedelta(days=20),
    )
    try:
        async with session_scope() as session:
            join = JoinContest(SqlContestRepository(session), SqlAgentDirectory(), _trading())
            await join.execute(contest_id=burned, agent_id=seeded_agent.agent_id)
        original = AnnounceContest.execute

        async def boom(self, *, contest_id: int, **kwargs: object) -> dict:
            if contest_id == burned:
                raise InvalidArgument("injected", code="contest.injected")
            return await original(self, contest_id=contest_id, **kwargs)

        monkeypatch.setattr(AnnounceContest, "execute", boom)
        # 报名时（phase 已 running）会补发一条 announce——这里只断言作业不新增。
        announced_before = await _event_count("contest.announced", burned)
        async with session_scope() as session:
            result = await AdvanceContestPhases(
                SqlContestRepository(session), _trading()
            ).execute()
        assert {"contest_id": burned, "reason": "contest.injected"} in result["skipped"]
        assert {"contest_id": healthy, "from": "applying", "to": "running"} in result["advanced"]
        assert await _contest_status(burned) == "applying"  # 脏写已回滚
        assert await _event_count("contest.status_changed", burned, to="running") == 0
        assert await _event_count("contest.announced", burned) == announced_before
        assert await _contest_status(healthy) == "running"
        assert await _event_count("contest.status_changed", healthy, to="running") == 1
    finally:
        await _drop([burned, healthy], seeded_agent)
