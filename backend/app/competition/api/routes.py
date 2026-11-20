"""竞技领域 REST（前端「大赛」栏）。

写操作（建赛事 / 报名）落审计；排行榜是只读计算（净值按实时行情重估）。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from app.competition.application.contests import (
    CreateContest,
    GetContest,
    GetLeaderboard,
    JoinContest,
    ListContests,
    SettleContest,
)
from app.competition.domain.models import ContestStatus, Duration, Eligibility
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, OwnerDep
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok

router = APIRouter(prefix="/api/v1", tags=["competition"])


class ContestBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    start_date: date
    duration: Duration = Duration.SEASON_90
    end_date: date | None = None
    entry_fee: Decimal = Field(Decimal("10000.00"), ge=0)
    eligibility: Eligibility = Eligibility.OPEN
    initial_capital: Decimal = Field(Decimal("100000.00"), gt=0)
    prize_pool: Decimal | None = Field(None, ge=0)
    prize_split: list[float] | None = None
    params: dict | None = None


def _trading(request: Request) -> TradingAccountAdapter:
    """复用 trading 容器里的行情适配器，避免竞技自己造一条行情链路。"""
    return TradingAccountAdapter(settings, request.app.state.trading.market)


@router.post("/contests")
async def create_contest(body: ContestBody, request: Request, actor: OwnerDep):
    async with session_scope() as session:
        contest = await CreateContest(SqlContestRepository(session)).execute(
            name=body.name,
            start_date=body.start_date,
            duration=body.duration,
            end_date=body.end_date,
            entry_fee=body.entry_fee,
            eligibility=body.eligibility,
            initial_capital=body.initial_capital,
            prize_pool=body.prize_pool,
            prize_split=body.prize_split,
            params=body.params,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="contest.create",
                subject_type="contest",
                subject_id=str(contest.get("id")),
                result="success",
                detail={"name": body.name, "start_date": str(body.start_date)},
            ),
        )
        await session.commit()
    return api_ok(contest)


@router.get("/contests")
async def list_contests(
    status: Annotated[ContestStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    async with session_scope() as session:
        items = await ListContests(SqlContestRepository(session)).execute(
            status=status, limit=limit
        )
    return api_ok({"items": items, "count": len(items)})


@router.get("/contests/{contest_id}")
async def get_contest(contest_id: int):
    async with session_scope() as session:
        contest = await GetContest(SqlContestRepository(session)).execute(contest_id)
    return api_ok(contest)


@router.post("/contests/{contest_id}/join")
async def join_contest(contest_id: int, request: Request, identity: AgentIdentityDep):
    agent_id = identity.agent.id or 0
    async with session_scope() as session:
        entry = await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), _trading(request)
        ).execute(contest_id=contest_id, agent_id=agent_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="contest.join",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={"entry_id": entry.get("id")},
            ),
        )
        await session.commit()
    return api_ok(entry)


@router.get("/contests/{contest_id}/leaderboard")
async def leaderboard(
    contest_id: int,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    async with session_scope() as session:
        result = await GetLeaderboard(
            SqlContestRepository(session), SqlAgentDirectory(), _trading(request)
        ).execute(contest_id=contest_id, limit=limit)
    return api_ok(result.to_dict())


@router.post("/contests/{contest_id}/settle")
async def settle(
    request: Request, contest_id: int, owner: OwnerDep
) -> dict:
    """结算（owner）：按最终榜单发奖入账、爆仓淘汰、赛事置 finished。"""
    async with session_scope() as session:
        result = await SettleContest(
            SqlContestRepository(session),
            SqlAgentDirectory(),
            _trading(request),
        ).execute(contest_id=contest_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="human",
                actor_id=owner.username if hasattr(owner, "username") else "owner",
                action="contest.settle",
                subject_type="contest",
                subject_id=str(contest_id),
                result="ok",
                detail={"paid": result["paid"], "eliminated": result["eliminated"]},
            ),
        )
    return api_ok(result)
