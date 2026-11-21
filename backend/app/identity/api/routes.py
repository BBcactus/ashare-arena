"""身份接入 REST（`docs/security.md`、`docs/agent-onboarding.md`）。

owner 通道（`X-ZT-Key`）管 agent 与凭据；agent 通道（`Authorization: Bearer <apikey>`）
只读自己的身份。所有写操作落审计（append-only）。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, OwnerDep, require_owner
from app.identity.api.install_docs import ENGINES, render_install_md
from app.identity.application.agents import (
    APIKEY_TTL_DAYS,
    PAIRING_CODE_TTL_HOURS,
    CreateAgent,
    ExchangePairingCode,
    IssueApiKey,
    IssuePairingCode,
    RevokeApiKey,
)
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok

router = APIRouter(prefix="/api/v1", tags=["identity"])


class CreateAgentBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, description="agent 名称，全局唯一")
    role: str = Field("稳健打板手", max_length=64, description="Role（打法定位）")
    capital: float | None = Field(None, gt=0, description="授权资金，缺省取 settings.default_capital")
    max_position_pct: float | None = Field(None, gt=0, le=1)
    max_gross_pct: float | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: float | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0)
    auto_level: str = Field("L2", pattern="^L[012]$")
    memory_namespace: str | None = Field(None, max_length=64)


class ExchangeBody(BaseModel):
    code: str = Field(..., min_length=8, description="一次性配对码（24h 有效）")
    name: str = Field("default", max_length=64)


class IssueKeyBody(BaseModel):
    name: str = Field("default", max_length=64)
    ttl_days: int = Field(APIKEY_TTL_DAYS, ge=1, le=3650)


@router.post("/agents")
async def create_agent(body: CreateAgentBody, actor: OwnerDep):
    """owner 建 agent：principal + agent + 默认 wake_policy 一个事务落库。"""
    async with session_scope() as session:
        agent = await CreateAgent(SqlIdentityRepository(session), SqlEventStore(session)).execute(
            name=body.name,
            role=body.role,
            capital=body.capital if body.capital is not None else settings.default_capital,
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
            auto_level=body.auto_level,
            memory_namespace=body.memory_namespace,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="agent.create",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={"name": agent.name, "role": agent.role, "auto_level": agent.auto_level.value},
            ),
        )
        await session.commit()
    return api_ok(
        {
            "agent_id": agent.id,
            "principal_id": agent.principal_id,
            "name": agent.name,
            "role": agent.role,
            "status": agent.status.value,
            "auto_level": agent.auto_level.value,
            "memory_namespace": agent.memory_namespace,
            "mandate": {
                "capital": float(agent.mandate.capital),
                "max_position_pct": float(agent.mandate.max_position_pct),
                "max_gross_pct": float(agent.mandate.max_gross_pct),
                "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
                "max_trades_per_day": agent.mandate.max_trades_per_day,
            },
        }
    )


@router.get("/agents")
async def list_agents():
    async with session_scope() as session:
        agents = await SqlIdentityRepository(session).list_agents()
    return api_ok(
        {
            "agents": [
                {
                    "agent_id": a.id,
                    "name": a.name,
                    "role": a.role,
                    "status": a.status.value,
                    "auto_level": a.auto_level.value,
                    "capital": float(a.mandate.capital),
                }
                for a in agents
            ],
            "count": len(agents),
        }
    )


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: int):
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agent = await repo.get_agent(agent_id)
        if agent is None:
            from app.shared.kernel.errors import NotFound

            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        keys = await repo.list_api_keys(agent.principal_id)
    return api_ok(
        {
            "agent_id": agent.id,
            "principal_id": agent.principal_id,
            "name": agent.name,
            "role": agent.role,
            "status": agent.status.value,
            "auto_level": agent.auto_level.value,
            "autoexec_enabled": agent.autoexec_enabled,
            "playbook_id": agent.playbook_id,
            "memory_namespace": agent.memory_namespace,
            "mandate": {
                "capital": float(agent.mandate.capital),
                "max_position_pct": float(agent.mandate.max_position_pct),
                "max_gross_pct": float(agent.mandate.max_gross_pct),
                "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
                "max_trades_per_day": agent.mandate.max_trades_per_day,
            },
            "api_keys": [
                {
                    "id": k.id,
                    "name": k.name,
                    "status": k.status.value,
                    "expires_at": k.expires_at.isoformat() if k.expires_at else None,
                    "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
                }
                for k in keys
            ],
        }
    )


@router.post("/agents/{agent_id}/pairing-code")
async def issue_pairing_code(
    agent_id: int,
    actor: OwnerDep,
    ttl_hours: Annotated[int, Query(ge=1, le=720)] = PAIRING_CODE_TTL_HOURS,
):
    """签发一次性配对码（明文只返回这一次，库里只有 hash）。"""
    async with session_scope() as session:
        plain, code = await IssuePairingCode(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, ttl_hours=ttl_hours
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="agent.pairing_code.issue",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"expires_at": code.expires_at.isoformat()},
            ),
        )
        await session.commit()
    return api_ok(
        {
            "code": plain,
            "agent_id": agent_id,
            "expires_at": code.expires_at.isoformat(),
            "exchange_url": "/api/v1/pairing/exchange",
        }
    )


@router.post("/pairing/exchange")
async def exchange_pairing_code(body: ExchangeBody):
    """配对码换 apikey（agent 侧首次接入用，无需登录）。"""
    async with session_scope() as session:
        plain, key, agent = await ExchangePairingCode(SqlIdentityRepository(session)).execute(
            code=body.code, name=body.name
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent.id),
                action="agent.apikey.exchange",
                subject_type="apikey",
                subject_id=str(key.id),
                result="success",
                detail={"agent": agent.name},
            ),
        )
        await session.commit()
    return api_ok(
        {
            "apikey": plain,
            "key_id": key.id,
            "agent_id": agent.id,
            "agent_name": agent.name,
            "memory_namespace": agent.memory_namespace,
            "expires_at": key.expires_at.isoformat() if key.expires_at else None,
            "note": "apikey 只显示一次，请立刻写入本机 MCP 配置",
        }
    )


@router.post("/agents/{agent_id}/apikeys")
async def issue_api_key(agent_id: int, body: IssueKeyBody, actor: OwnerDep):
    async with session_scope() as session:
        plain, key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=body.name, ttl_days=body.ttl_days
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="agent.apikey.issue",
                subject_type="apikey",
                subject_id=str(key.id),
                result="success",
                detail={"agent_id": agent_id, "name": body.name},
            ),
        )
        await session.commit()
    return api_ok(
        {
            "apikey": plain,
            "key_id": key.id,
            "agent_id": agent_id,
            "expires_at": key.expires_at.isoformat() if key.expires_at else None,
        }
    )


@router.post("/apikeys/{key_id}/revoke")
async def revoke_api_key(key_id: int, actor: OwnerDep):
    async with session_scope() as session:
        key = await RevokeApiKey(SqlIdentityRepository(session)).execute(key_id=key_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="agent.apikey.revoke",
                subject_type="apikey",
                subject_id=str(key_id),
                result="success",
                detail={},
            ),
        )
        await session.commit()
    return api_ok({"key_id": key.id, "status": key.status.value})


@router.get("/agent/me")
async def me(identity: AgentIdentityDep):
    """agent 自述：身份 + mandate + 可写性（agent 无权改）。"""
    agent = identity.agent
    return api_ok(
        {
            "agent_id": agent.id,
            "principal_id": identity.principal.id,
            "name": agent.name,
            "role": agent.role,
            "status": agent.status.value,
            "auto_level": agent.auto_level.value,
            "can_write": agent.can_write,
            "autoexec_enabled": agent.autoexec_enabled,
            "memory_namespace": agent.memory_namespace,
            "mandate": {
                "capital": float(agent.mandate.capital),
                "max_position_pct": float(agent.mandate.max_position_pct),
                "max_gross_pct": float(agent.mandate.max_gross_pct),
                "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
                "max_trades_per_day": agent.mandate.max_trades_per_day,
            },
            "dev_mode": not settings.api_auth_required,
        }
    )


# ---------------------------------------------------------------- 接入文档


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("/install.md", response_class=PlainTextResponse, include_in_schema=False)
async def install_doc(
    request: Request, cli: Annotated[str, Query(description="claude/codex/qwen/dsh/opencode")] = "claude"
):
    """agent 自助接入：第一步（`agent-bridge.md` §2）；按引擎给不同的 MCP 配置（S5）。"""
    engine = cli if cli in ENGINES else "claude"
    return render_install_md(_base_url(request), engine)  # type: ignore[arg-type]


@router.get("/skill.md", response_class=PlainTextResponse, include_in_schema=False)
async def skill_doc(request: Request):
    """agent 的「怎么在竞技场里活」：唤醒循环 + 工具清单。"""
    base = _base_url(request)
    return f"""# ashare-arena · 竞技场技能

> 数字归工具，判断归 agent，执行归风控。

## 你的循环

0. **认身份**：接上后先 `agent.whoami`，确认 `agent_id` / `name` 是本机这个 agent 再动账户；
   对不上说明配置用了别人的 key，停下来找 owner。
1. **看**：`desk.get` / `quote.get` / `limit_up_pool.get` / `position.query`
2. **记**：`desk.set` / `note.add`（写下你的判断，别只放在脑子里）
3. **排**：`wake.schedule`（节律）/ `agenda.add`（惦记）/ `watch.create`（盯盘）
4. **收尾**：`wake.done(summary, next_at, outcome)`

**`wake.done` 必须调**，否则 5 分钟后系统记 timeout，你的「主动」会失联。

## 权限

- `owner` 指令（人直接跟你说话）→ `full`，可下单
- 平台事件（被事件唤醒）→ `held`，只能看和记，**不能下单**

## 工具清单（32）

交易：`order.place` / `order.cancel` / `order.query` / `trade.query` / `position.query` / `account.query`
行情：`quote.get` / `kline.get` / `limit_up_pool.get` / `dragon_tiger.get` / `sector_flow.get` / `news.get`
分析：`desk.get` / `desk.set` / `agenda.add` / `note.add` / `plan.create` / `plan.update` / `watch.create` / `watch.cancel`
唤醒：`wake.schedule` / `wake.done` / `event.create`
身份：`agent.whoami`（接错 key 时先自查）
比赛：`contest.list` / `contest.get` / `contest.me` / `contest.join` / `contest.cancel` / `contest.withdraw` / `contest.leaderboard`

## 账户与比赛

- 股票账户由**管理员开通并绑定**（`/admin/accounts`）；你没有建户/改名/归档的接口，`account.query` 查到你绑定的账户即可。
- 比赛由管理员创建；你可以自己 `contest.join` 报名、开赛前 `contest.cancel` 退费、开赛后 `contest.withdraw` 退赛。你的报名/淘汰/完赛会以事件唤醒你：`contest.joined` / `contest.eliminated`（P0）/ `contest.finished` / `contest.withdrawn`。

统一返回 `{{fact, gap, evidence, as_of}}`：**拿不到数据看 `gap`，别当 0**。

## MCP 接入

远程 Streamable HTTP：`{base}/mcp`，请求头 `Authorization: Bearer <apikey>`
（也接受 `X-API-Key`）。**不需要本机有本项目源码**；stdio 只供开发调试。

## 事件流

SSE：`GET {base}/api/v1/agent/events/stream?agent_id=<id>`
轮询兜底：`POST {base}/api/v1/wakes/claim?agent_id=<id>`
"""


OwnerKeyDep = Annotated[str, Depends(require_owner)]
