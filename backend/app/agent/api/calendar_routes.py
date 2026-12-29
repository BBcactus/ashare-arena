"""用户视角的日历（只读）：`GET /calendar?from=&to=&agent_id=`。

身份只来自登录 JWT（`UserDep`）：不传 `agent_id` 就是「我的全部 agent 的并集」，
传了就**必须先过归属检查**——别人的 agent 一律 404，不暴露它存不存在。

这是聚合读：不建表、不写库、不落审计（CLAUDE.md 铁律 6 管的是写操作）。
"""
from __future__ import annotations

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.agent.application.calendar import GetCalendar
from app.agent.infrastructure.calendar_repository import SqlCalendarRepository
from app.identity.api.deps import UserDep
from app.identity.application.users import GetMyAgent, ListMyAgents
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1", tags=["calendar"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


@router.get("/calendar")
async def calendar(
    user: UserDep,
    from_: Annotated[date, Query(alias="from", description="起始日（含），北京日期")],
    to: Annotated[date, Query(description="结束日（含），北京日期，最多 62 天")],
    agent_id: Annotated[
        UUID | None, Query(description="只看某个 agent；不传=我的全部 agent 并集")
    ] = None,
) -> dict:
    """按月取日历：每天是否交易日 + 当天条目（笔记/计划/议程/唤醒）+ 当天盈亏。"""
    async with session_scope() as session:
        identity = SqlIdentityRepository(session)
        if agent_id is None:
            agent_ids = [
                agent.id
                for agent in await ListMyAgents(identity).execute(
                    user.user.id, include_deleted=True
                )
            ]
        else:
            # 归属检查：不是我的 agent → NotFound（404），与「不存在」同一个口径
            await GetMyAgent(identity).execute(
                user.user.id, agent_id, include_deleted=True
            )
            agent_ids = [agent_id]
        # 同一个仓储同时实现条目聚合与权益快照两个只读端口，共用一个 session
        repository = SqlCalendarRepository(session)
        result = await GetCalendar(repository, repository).execute(
            agent_ids, start=from_, end=to
        )
    # 与用户侧其它读接口一致：`data` 就是 fact 本身（gaps 在 fact 里），不套一层
    return api_ok(result.fact)


@router.get("/calendar/portfolio")
async def calendar_portfolio(user: UserDep, day: date, agent_id: UUID | None = None) -> dict:
    """选中日的收益持仓卡片，与月历使用相同的 owner 归属检查。"""
    from app.agent.application.calendar_portfolio import GetCalendarPortfolio

    async with session_scope() as session:
        identity = SqlIdentityRepository(session)
        if agent_id is None:
            agent_ids = [
                agent.id
                for agent in await ListMyAgents(identity).execute(
                    user.user.id, include_deleted=True
                )
            ]
        else:
            await GetMyAgent(identity).execute(
                user.user.id, agent_id, include_deleted=True
            )
            agent_ids = [agent_id]
        result = await GetCalendarPortfolio(SqlCalendarRepository(session)).execute(agent_ids, day=day)
    return api_ok(result)
