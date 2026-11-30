"""竞技领域 REST（前端「大赛」栏）。

用户侧只允许：看列表/详情/排行榜、报名、开赛前取消报名、开赛后主动退赛。
建赛/改赛/取消赛事/结算全部在 `/api/v1/admin/contests`（管理员 Cookie 会话）。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from app.competition.application.contests import (
    CancelEntry,
    GetAgentRecords,
    GetAnnouncementStatus,
    GetContest,
    GetLeaderboard,
    GetMyEntry,
    JoinContest,
    ListAgentRecordLeaderboard,
    ListContests,
    WithdrawContest,
)
from app.competition.domain.models import ContestStatus
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.pagination import attach_pagination, resolve_page_window
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ToolResult

router = APIRouter(
    prefix="/api/v1",
    tags=["competition"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


class WithdrawBody(BaseModel):
    reason: str = ""


def _trading(request: Request) -> TradingAccountAdapter:
    """复用 trading 容器里的行情适配器，避免竞技自己造一条行情链路。"""
    return TradingAccountAdapter(settings, request.app.state.trading.market)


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


@router.get("/contests/{contest_id}/announcements")
async def contest_announcements(contest_id: int):
    """本场提示词的下发状态：每个报名 agent 一行（已下发/未下发 + 时间）。

    与比赛详情同权限（公开只读）：用户能看到「这场规则发给了谁」，
    管理端读同一份；事实来源是事件中枢里的 `contest.announced`，不是另存状态。
    """
    async with session_scope() as session:
        fact = await GetAnnouncementStatus(SqlContestRepository(session)).execute(
            contest_id=contest_id
        )
    return api_ok(fact)


@router.get("/contests/{contest_id}/me")
async def my_entry(contest_id: int, identity: AgentIdentityDep):
    """当前 agent 的报名状态：前端据此在 报名 / 取消报名 / 退赛 之间切换。"""
    async with session_scope() as session:
        entry = await GetMyEntry(SqlContestRepository(session)).execute(
            contest_id=contest_id, agent_id=identity.agent.id
        )
    return api_ok(entry)


@router.post("/contests/{contest_id}/join")
async def join_contest(contest_id: int, request: Request, identity: AgentIdentityDep):
    agent_id = identity.agent.id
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


@router.post("/contests/{contest_id}/cancel")
async def cancel_entry(contest_id: int, request: Request, identity: AgentIdentityDep):
    """开赛前取消报名：报名费原路退回。"""
    agent_id = identity.agent.id
    async with session_scope() as session:
        entry = await CancelEntry(SqlContestRepository(session), _trading(request)).execute(
            contest_id=contest_id, agent_id=agent_id
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="contest.cancel_entry",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={"entry_id": entry.get("id")},
            ),
        )
        await session.commit()
    return api_ok(entry)


@router.post("/contests/{contest_id}/withdraw")
async def withdraw_contest(
    contest_id: int,
    request: Request,
    identity: AgentIdentityDep,
    body: WithdrawBody | None = None,
):
    """开赛后主动退赛：本金按当时市值回流本金池，报名费不退，榜单不再展示。"""
    agent_id = identity.agent.id
    async with session_scope() as session:
        entry = await WithdrawContest(SqlContestRepository(session), _trading(request)).execute(
            contest_id=contest_id,
            agent_id=agent_id,
            reason=(body.reason if body else ""),
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="contest.withdraw",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={"reason": entry.get("reason", "")},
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


@router.get("/agent-records")
async def agent_record_leaderboard(
    page: Annotated[int | None, Query(ge=1)] = None,
    page_size: Annotated[int | None, Query(ge=1, le=200)] = None,
    limit: Annotated[
        int | None, Query(ge=1, le=200, description="历史参数，等价 page_size")
    ] = None,
    offset: Annotated[
        int | None, Query(ge=0, description="历史参数，等价 (page-1)*page_size")
    ] = None,
):
    """跨场战绩榜（公开只读）：已结算比赛的单场战绩按 agent 聚合。

    分页参数已统一到 `page` / `page_size`（docs/standards/api-contract.md §2.2），
    `limit` / `offset` 保留为过渡兼容，两套同时传会 422，不做静默取舍。
    """
    safe_page, safe_size, safe_offset = resolve_page_window(
        page=page, page_size=page_size, limit=limit, offset=offset
    )
    async with session_scope() as session:
        result = await ListAgentRecordLeaderboard(
            SqlContestRepository(session), SqlAgentDirectory()
        ).execute(limit=safe_size, offset=safe_offset)
    return api_ok(_with_pagination(result, page=safe_page, page_size=safe_size))


@router.get("/agent-records/{agent_id}")
async def agent_record_detail(
    agent_id: UUID,
    page: Annotated[int | None, Query(ge=1)] = None,
    page_size: Annotated[int | None, Query(ge=1, le=200)] = None,
    limit: Annotated[
        int | None, Query(ge=1, le=200, description="历史参数，等价 page_size")
    ] = None,
    offset: Annotated[
        int | None, Query(ge=0, description="历史参数，等价 (page-1)*page_size")
    ] = None,
):
    """单个 agent 的逐场战绩 + 聚合汇总（公开只读）。分页口径同上。"""
    safe_page, safe_size, safe_offset = resolve_page_window(
        page=page, page_size=page_size, limit=limit, offset=offset
    )
    async with session_scope() as session:
        result = await GetAgentRecords(SqlContestRepository(session), SqlAgentDirectory()).execute(
            agent_id=agent_id, limit=safe_size, offset=safe_offset
        )
    return api_ok(_with_pagination(result, page=safe_page, page_size=safe_size))


def _with_pagination(result: ToolResult, *, page: int, page_size: int) -> dict:
    """战绩类结果的 `fact` 补统一分页信封（`items` + `pagination`），历史 `total` 保留。"""
    payload = result.to_dict()
    fact = payload.get("fact")
    if isinstance(fact, dict) and "items" in fact:
        payload["fact"] = attach_pagination(
            fact,
            key="items",
            page=page,
            page_size=page_size,
            total=fact.get("total"),
        )
    return payload
