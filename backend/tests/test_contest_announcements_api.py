"""真库：本场提示词的下发状态按事件聚合（item 173）。

为什么值得一条真库用例：`contest.announced` 的**事实来源是事件表**（item 160 落库），
页面上的「已下发 / 未下发」是把事件按 `subject_type + subject_id` 读回来拼的。
这条 SQL 一旦写错（少 cond、`subject_id` 类型不对），单测用 Fake 看不出来、
页面也不会报错，只会所有人一片「未下发」。所以这里走真库：

1. 开赛通知真的落库，读回来人人一行、带下发时间；
2. 重复触发（管理员重试）不新增事件，状态里也不多出行；
3. 未报名的人不出现在列表里；未开赛时全员未下发。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.competition.application.contests import AnnounceContest
from app.competition.domain.contest_prompt import (
    CONTEST_PROMPT_VERSION,
    render_contest_prompt,
)
from app.competition.domain.models import (
    DURATION_DAYS,
    Contest,
    ContestStatus,
    Duration,
    EntryStatus,
)
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.models import ContestEntry as EntryRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.events.infrastructure.models import Event, WakePolicy, WakeQueue
from app.shared.infra.db import session_scope
from tests.identity_fixtures import account_uuid, agent_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")

# 合成 agent id：避开真库里真实 agent 的订阅与唤醒记录。
AGENT_A = agent_uuid(9_990_001)
AGENT_B = agent_uuid(9_990_002)
AGENT_IDS = (AGENT_A, AGENT_B)
# 合成账户 id：报名必须有账户才会被下发（`account_id is not None`）。
ACCOUNT_BASE = 9_900_000


async def _cleanup(contest_ids: list[int]) -> None:
    async with session_scope() as session:
        events = (
            await session.scalars(
                select(Event).where(
                    Event.type == "contest.announced",
                    Event.subject_type == "contest",
                    Event.subject_id.in_([str(cid) for cid in contest_ids]),
                )
            )
        ).all()
        event_ids = [event.id for event in events]
        if event_ids:
            await session.execute(delete(WakeQueue).where(WakeQueue.event_id.in_(event_ids)))
            await session.execute(delete(Event).where(Event.id.in_(event_ids)))
        for cid in contest_ids:
            await session.execute(delete(EntryRow).where(EntryRow.contest_id == cid))
            await session.execute(delete(ContestRow).where(ContestRow.id == cid))
        await session.execute(
            delete(WakePolicy).where(WakePolicy.agent_id.in_(list(AGENT_IDS)))
        )


async def _seed(*, started: bool) -> int:
    """建一场带两个 active 报名的比赛，返回 contest_id。"""
    start = date.today() - timedelta(days=1) if started else date.today() + timedelta(days=7)
    contest = Contest(
        id=None,
        name="下发状态用例赛",
        start_date=start,
        end_date=start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30]),
        duration=Duration.SPRINT_30,
        status=ContestStatus.RUNNING if started else ContestStatus.PUBLISHED,
    )
    contest.prompt_version = CONTEST_PROMPT_VERSION
    contest.prompt_text = render_contest_prompt(contest)
    async with session_scope() as session:
        repo = SqlContestRepository(session)
        created = await repo.create_contest(contest)
        assert created.id is not None
        for index, agent_id in enumerate(AGENT_IDS):
            await session.execute(
                EntryRow.__table__.insert().values(
                    contest_id=created.id,
                    agent_id=agent_id,
                    account_id=account_uuid(ACCOUNT_BASE + index),
                    status=EntryStatus.ACTIVE.value,
                )
            )
        return created.id


async def _announce(contest_id: int) -> dict:
    async with session_scope() as session:
        return await AnnounceContest(SqlContestRepository(session)).execute(
            contest_id=contest_id
        )


async def _status(client, contest_id: int) -> dict:
    response = await client.get(f"/api/v1/contests/{contest_id}/announcements")
    assert response.status_code == 200, response.text
    return response.json()


async def test_announcement_status_reads_events_back_per_agent(api_client) -> None:
    contest_id = await _seed(started=True)
    try:
        # 开赛前：报名在册，但一条通知都没有 → 人人未下发，版本仍给本场绑定的那版。
        before = await _status(api_client, contest_id)
        assert before["data"]["contest_id"] == contest_id
        assert before["data"]["count"] == 2
        assert before["data"]["announced_count"] == 0
        assert before["data"]["prompt_version"] == CONTEST_PROMPT_VERSION
        assert [item["announced"] for item in before["data"]["items"]] == [False, False]
        assert [item["announced_at"] for item in before["data"]["items"]] == [None, None]

        announced = await _announce(contest_id)
        assert announced["created"] == 2

        after = await _status(api_client, contest_id)
        items = {item["agent_id"]: item for item in after["data"]["items"]}
        assert set(items) == {str(a) for a in AGENT_IDS}
        assert after["data"]["announced_count"] == 2
        for agent_id in AGENT_IDS:
            assert items[str(agent_id)]["announced"] is True
            assert items[str(agent_id)]["announced_at"]  # 北京时间 ISO 串，页面直接显示
            assert items[str(agent_id)]["prompt_version"] == CONTEST_PROMPT_VERSION
    finally:
        await _cleanup([contest_id])


async def test_announcement_status_keeps_single_row_on_repeat(api_client) -> None:
    contest_id = await _seed(started=True)
    try:
        await _announce(contest_id)
        again = await _announce(contest_id)
        # 幂等：第二次触发只命中已有事件，不入队、不新增。
        assert again["created"] == 0

        status = await _status(api_client, contest_id)
        assert status["data"]["count"] == 2
        assert status["data"]["announced_count"] == 2
        agent_ids = [item["agent_id"] for item in status["data"]["items"]]
        assert sorted(agent_ids) == sorted(map(str, AGENT_IDS))  # 每人一行，没有重复行
    finally:
        await _cleanup([contest_id])


async def test_announcement_status_unknown_contest_is_404(api_client) -> None:
    response = await api_client.get("/api/v1/contests/999999999/announcements")

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "contest.not_found"


async def test_manual_dispatch_retries_dedupe_and_latest_status(api_client) -> None:
    from uuid import UUID

    from app.competition.application.contests import PushContestAnnouncement

    contest_id = await _seed(started=True)
    request_id = UUID("44444444-4444-4444-4444-444444444444")
    try:
        async with session_scope() as session:
            result = await PushContestAnnouncement(SqlContestRepository(session)).execute(
                contest_id=contest_id, request_id=request_id, message="主动推送测试",
            )
            assert result["created"] == 2
        async with session_scope() as session:
            retry = await PushContestAnnouncement(SqlContestRepository(session)).execute(
                contest_id=contest_id, request_id=request_id, message="主动推送测试",
            )
            assert retry["created"] == 0
        status = await _status(api_client, contest_id)
        assert status["data"]["announced_count"] == 2
        async with session_scope() as session:
            events = (await session.scalars(select(Event).where(
                Event.type == "contest.announced", Event.subject_id == str(contest_id),
            ))).all()
            assert len(events) == 2
            assert all(row.payload["message"] == "主动推送测试" for row in events)
    finally:
        await _cleanup([contest_id])
