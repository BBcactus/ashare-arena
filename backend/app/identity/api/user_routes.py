"""用户通道 REST：注册 / 登录 / 我的 agent。

双路身份：**用户**账号密码换 JWT 走这里，**agent** 用 `sk-xxx` apikey 走 `/agent/*`。
一条铁律：用户只能看到 / 创建**属于自己的** agent（1:n，严格隔离）。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.core.config import settings
from app.identity.api.deps import UserDep, require_owner
from app.identity.application.agents import CreateAgent
from app.identity.application.users import (
    ListMyAgents,
    LoginUser,
    RegisterUser,
)
from app.identity.domain.models import Agent
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound

router = APIRouter(prefix="/api/v1", tags=["auth"])


class RegisterBody(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field("", max_length=64)


class LoginBody(BaseModel):
    username: str = Field(..., min_length=1, max_length=32)
    password: str = Field(..., min_length=1, max_length=128)


class MyAgentBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    role: str = Field("稳健打板手", max_length=64)
    capital: float | None = Field(None, gt=0)
    max_position_pct: float | None = Field(None, gt=0, le=1)
    max_gross_pct: float | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: float | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0)


def _agent_payload(agent: Agent) -> dict[str, object]:
    return {
        "agent_id": agent.id,
        "principal_id": agent.principal_id,
        "name": agent.name,
        "role": agent.role,
        "status": agent.status.value,
        "auto_level": agent.auto_level.value,
        "owner_user_id": agent.owner_user_id,
        "mandate": {
            "capital": float(agent.mandate.capital),
            "max_position_pct": float(agent.mandate.max_position_pct),
            "max_gross_pct": float(agent.mandate.max_gross_pct),
            "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
            "max_trades_per_day": agent.mandate.max_trades_per_day,
        },
    }


@router.post("/auth/register")
async def register(request: Request, body: RegisterBody):
    """自助注册（`user_registration_open=true`）；关掉后改为 owner 通道开户。"""
    if not settings.user_registration_open:
        await require_owner(request)  # 关闭自助注册时，只有 owner 能开户
    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=body.username, password=body.password, display_name=body.display_name
        )
    return api_ok(user.to_payload())


@router.post("/auth/login")
async def login(body: LoginBody):
    async with session_scope() as session:
        token, expires_at, user = await LoginUser(
            SqlIdentityRepository(session),
            jwt_secret=settings.user_jwt_secret,
            ttl_hours=settings.user_jwt_ttl_hours,
        ).execute(username=body.username, password=body.password)
    return api_ok(
        {
            "access_token": token,
            "token_type": "Bearer",
            "expires_at": expires_at.isoformat(),
            "user": user.to_payload(),
        }
    )


@router.get("/auth/me")
async def me(user: UserDep):
    async with session_scope() as session:
        agents = await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)
    return api_ok({**user.to_payload(), "agent_count": len(agents)})


@router.get("/my/agents")
async def my_agents(user: UserDep):
    async with session_scope() as session:
        agents = await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)
    return api_ok({"items": [_agent_payload(a) for a in agents], "count": len(agents)})


@router.post("/my/agents")
async def create_my_agent(user: UserDep, body: MyAgentBody):
    """用户在自己的号下建 agent（归属当前用户，别的用户看不见）。"""
    cap = body.capital if body.capital is not None else settings.default_capital
    async with session_scope() as session:
        agent = await CreateAgent(
            SqlIdentityRepository(session), SqlEventStore(session)
        ).execute(
            name=body.name,
            role=body.role,
            capital=cap,
            max_position_pct=(
                body.max_position_pct
                if body.max_position_pct is not None
                else settings.default_max_position_pct
            ),
            max_gross_pct=(
                body.max_gross_pct
                if body.max_gross_pct is not None
                else settings.default_max_gross_pct
            ),
            max_daily_loss_pct=(
                body.max_daily_loss_pct
                if body.max_daily_loss_pct is not None
                else settings.default_max_daily_loss_pct
            ),
            max_trades_per_day=(
                body.max_trades_per_day
                if body.max_trades_per_day is not None
                else settings.default_max_trades_per_day
            ),
            owner_user_id=user.user.id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.agent.create",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={"name": agent.name, "role": agent.role},
            ),
        )
        await session.commit()
    return api_ok(_agent_payload(agent))


@router.get("/my/agents/{agent_id}")
async def get_my_agent(user: UserDep, agent_id: int):
    async with session_scope() as session:
        agents = await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)
    for agent in agents:
        if agent.id == agent_id:
            return api_ok(_agent_payload(agent))
    # 用 404 而不是 403：不回显「这个 agent 存在但不是你的」，避免枚举他人 id
    raise NotFound("agent 不存在", code="agent.not_owned")
