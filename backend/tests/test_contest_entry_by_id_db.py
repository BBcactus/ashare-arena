"""真库：按 id 取报名详情（item 180）。

`SqlContestRepository.get_entry_by_id` 原来写成 `self._entry(row)`——`_entry` 是模块级
函数、类上没有这个属性，所以只要走到就 `AttributeError`。调用方有且只有两条，都是
后台「报名审批」：`POST /api/v1/admin/contests/{cid}/entries/{eid}/approve` /
`.../reject` → `ApproveEntry` / `RejectEntry` → `repo.get_entry_by_id`。路由本身只多包
一层审计，因此这里用真仓储直接跑 `RejectEntry`（拒绝不需要目录/交易端口，链路最短），
覆盖的就是路由那条路径。

**为什么必须是真库用例**：`tests/test_competition.py` 的 `FakeContestRepo` 自己实现了
`get_entry_by_id`，用它永远走不到 SQL 实现——这正是这个 bug 能活到线上的原因。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.competition.application.contests import RejectEntry
from app.competition.domain.models import (
    DURATION_DAYS,
    Contest,
    ContestEntry,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
)
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.models import ContestEntry as EntryRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.events.infrastructure.models import Event, WakeQueue
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")

# 合成 agent id：避开真库里真实 agent 的数据。
AGENT_ID = agent_uuid(9_990_180)


async def _cleanup(contest_id: int) -> None:
    async with session_scope() as session:
        events = (
            await session.scalars(
                select(Event).where(
                    Event.type == "contest.entry_rejected",
                    Event.subject_type == "contest",
                    Event.subject_id == str(contest_id),
                )
            )
        ).all()
        event_ids = [event.id for event in events]
        if event_ids:
            await session.execute(
                delete(WakeQueue).where(WakeQueue.event_id.in_(event_ids))
            )
            await session.execute(delete(Event).where(Event.id.in_(event_ids)))
        await session.execute(delete(EntryRow).where(EntryRow.contest_id == contest_id))
        await session.execute(delete(ContestRow).where(ContestRow.id == contest_id))


async def _seed_pending_entry() -> tuple[int, int]:
    """建一场待审批赛事 + 一条待审批报名，返回 (contest_id, entry_id)。"""
    start = date.today() + timedelta(days=1)
    contest = Contest(
        id=None,
        name="报名详情用例赛",
        start_date=start,
        end_date=start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30]),
        duration=Duration.SPRINT_30,
        status=ContestStatus.PUBLISHED,
        eligibility=Eligibility.APPROVAL,
    )
    async with session_scope() as session:
        repo = SqlContestRepository(session)
        created = await repo.create_contest(contest)
        assert created.id is not None
        entry = await repo.create_entry(
            ContestEntry(
                id=None,
                contest_id=created.id,
                agent_id=AGENT_ID,
                status=EntryStatus.PENDING_APPROVAL,
            )
        )
        assert entry.id is not None
        return created.id, entry.id


async def test_get_entry_by_id_returns_row_from_real_repo(api_client) -> None:
    contest_id, entry_id = await _seed_pending_entry()
    try:
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            entry = await repo.get_entry_by_id(entry_id)
            assert entry is not None
            assert entry.id == entry_id
            assert entry.contest_id == contest_id
            assert entry.agent_id == AGENT_ID
            assert entry.status is EntryStatus.PENDING_APPROVAL
            assert entry.account_id is None
            assert await repo.get_entry_by_id(999_999_999) is None
    finally:
        await _cleanup(contest_id)


async def test_reject_entry_uses_get_entry_by_id_on_real_repo(api_client) -> None:
    """后台拒绝报名的真实链路：`get_entry_by_id` 取数 → 落状态 → 发事件 → 落库。"""
    contest_id, entry_id = await _seed_pending_entry()
    try:
        async with session_scope() as session:
            result = await RejectEntry(SqlContestRepository(session)).execute(
                contest_id=contest_id, entry_id=entry_id, reason="资金不足"
            )
        assert result["id"] == entry_id
        assert result["status"] == EntryStatus.REJECTED.value
        assert result["reason"] == "资金不足"

        async with session_scope() as session:
            row = await session.get(EntryRow, entry_id)
            assert row is not None
            assert row.status == EntryStatus.REJECTED.value
            assert row.reason == "资金不足"
            event = await session.scalar(
                select(Event).where(
                    Event.type == "contest.entry_rejected",
                    Event.subject_type == "contest",
                    Event.subject_id == str(contest_id),
                )
            )
            assert event is not None
            assert event.payload["agent_id"] == str(AGENT_ID)
    finally:
        await _cleanup(contest_id)
