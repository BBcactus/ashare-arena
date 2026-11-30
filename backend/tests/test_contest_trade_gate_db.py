"""真库：比赛账户交易闸门的只读投影（item 361）。

`SqlTradingRepository.contest_trade_gate` 跨域读 `contest` 表（table() 投影，不 import
比赛域 ORM），把六列映射成 `ContestTradeGate`，phase 口径与 `Contest.phase` 一致。
FakeRepo 用的是手写 gate，测不到这里；投影列名写错（比如 `settled_at` 拼错）只有在
真库上才会炸，所以必须有这条用例。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import delete

from app.competition.domain.models import DURATION_DAYS, Contest, ContestStatus, Duration
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.trading.infrastructure.sql_repository import SqlTradingRepository

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _cleanup(contest_id: int) -> None:
    async with session_scope() as session:
        await session.execute(delete(ContestRow).where(ContestRow.id == contest_id))


async def _seed_contest(
    *, status: ContestStatus, start_date: date, end_date: date
) -> int:
    contest = Contest(
        id=None,
        name="闸门投影用例赛",
        start_date=start_date,
        end_date=end_date,
        duration=Duration.SPRINT_30,
        status=status,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
    assert created.id is not None
    return created.id


async def test_contest_trade_gate_maps_columns_and_phase():
    start = date.today() + timedelta(days=3)
    end = start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30])
    contest_id = await _seed_contest(
        status=ContestStatus.APPLYING, start_date=start, end_date=end
    )
    try:
        async with session_scope() as session:
            gate = await SqlTradingRepository(session).contest_trade_gate(contest_id)

        assert gate is not None
        assert gate.contest_id == contest_id
        assert gate.name == "闸门投影用例赛"
        assert gate.status == "applying"
        assert gate.start_date == start
        assert gate.end_date == end
        assert gate.settled_at is None
        # 报名期：开赛日之前一律 applying
        assert gate.phase(start - timedelta(days=1)) == "applying"
        assert gate.phase(start) == "running"
        assert gate.phase(end) == "running"
        assert gate.phase(end + timedelta(days=1)) == "settling"
    finally:
        await _cleanup(contest_id)


async def test_contest_trade_gate_missing_contest_returns_none():
    async with session_scope() as session:
        gate = await SqlTradingRepository(session).contest_trade_gate(2_147_483_000)
    assert gate is None
