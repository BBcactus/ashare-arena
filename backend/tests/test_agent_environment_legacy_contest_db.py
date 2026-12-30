"""Regression: legacy contest prompt with advisory must still select eligibility."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.models import ContestEntry as ContestEntryRow
from app.identity.infrastructure.agent_environment import _contests
from app.shared.infra.db import session_scope

pytestmark = [pytest.mark.asyncio(loop_scope="session")]


async def test_environment_contests_handles_legacy_prompt_with_eligibility() -> None:
    agent_id = uuid4()
    start = date.today()
    async with session_scope() as session:
        row = ContestRow(
            name="旧提示词回归赛",
            status="running",
            duration="sprint_30",
            start_date=start,
            end_date=start + timedelta(days=30),
            entry_fee=Decimal("10000.00"),
            eligibility="open",
            initial_capital=Decimal("100000.00"),
            prize_pool=Decimal("0.00"),
            prize_split=[0.5, 0.3, 0.2],
            params={"allow_boards": "all", "forbidden": ["ST"]},
            prompt_version=2,
            prompt_text="本月目标：不熟不做，保守等待，连续空仓也可以。",
        )
        session.add(row)
        await session.flush()
        contest_id = row.id
        session.add(ContestEntryRow(contest_id=contest_id, agent_id=agent_id, status="active"))
        await session.commit()
    try:
        gaps: list[str] = []
        async with session_scope() as session:
            contests = await _contests(session, agent_id=agent_id, gaps=gaps)
        assert len(contests) == 1
        item = contests[0]
        assert item["contest_id"] == contest_id
        assert "不熟不做" not in item["prompt_text"]
        assert item["prompt_text"]
        assert item["account_ok"] is False
        assert any("参赛记录异常" in g for g in gaps)
    finally:
        async with session_scope() as session:
            await session.execute(
                delete(ContestEntryRow).where(ContestEntryRow.contest_id == contest_id)
            )
            await session.execute(delete(ContestRow).where(ContestRow.id == contest_id))
            await session.commit()
