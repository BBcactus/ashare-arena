"""身份接入 REST（`docs/security.md`、`docs/agent-onboarding.md`）。

owner 通道（`X-ZT-Key`）管 agent 与凭据；agent 通道（`Authorization: Bearer <apikey>`）
只读自己的身份。所有写操作落审计（append-only）。
"""
from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.agent.application.role_seed import RoleWorkspaceSeeder
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, OwnerDep, UserDep, require_owner
from app.identity.api.install_docs import (
    ENGINES,
    SLUG_TO_ENGINE,
    render_install_index_md,
    render_install_md,
)
from app.identity.application.agents import (
    APIKEY_TTL_DAYS,
    PAIRING_CODE_TTL_HOURS,
    CreateAgent,
    ExchangePairingCode,
    IssueApiKey,
    IssuePairingCode,
    RevokeApiKey,
)
from app.identity.application.auth_guard import rate_limited_error
from app.identity.application.bootstrap import build_bootstrap
from app.identity.application.config_requests import (
    CreateAgentConfigRequest,
    ListAgentConfigRequests,
)
from app.identity.application.prompt_identity import prompt_identity
from app.identity.application.skill_package import (
    build_skill_package,
    render_skill_body,
)
from app.identity.application.users import GetMyAgent, ListMyAgents
from app.identity.domain.throttle import (
    RateLimitPolicy,
    opaque_ip,
    pairing_exchange_ip_key,
)
from app.identity.infrastructure.agent_environment import (
    contest_rows,
    environment_snapshot,
    prompt_environment_signature,
)
from app.identity.infrastructure.config_request_repository import (
    SqlAgentConfigRequestRepository,
)
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.throttle import SqlAuthThrottle
from app.shared.audit.context import rate_limit_client_ip
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.infra.static_cache import StaticBuildCache
from app.shared.kernel.base_url import host_dependent_headers, public_base
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.prompt_key import competition_signature
from app.shared.kernel.proxy_trust import trusts_forwarded_headers
from app.shared.kernel.public_url import canonical_base_url
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn, now_utc, to_beijing_iso

router = APIRouter(
    prefix="/api/v1", tags=["identity"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

#: 技能包按对外 base_url 缓存：包内容静态，重启进程刷新。`build_skill_package` 一次产出
#: zip 与清单，`/skill.zip` 与 `/skill/manifest` 必须命中同一条目（字节与 `zip_sha256`
#: 同源）。键只含 `canonical_base_url` 归一后的 base，maxsize 兜住 Host 变体；
#: 首次构建在 worker 线程（见 `StaticBuildCache.get`），不阻塞事件循环。
skill_package_cache: StaticBuildCache[tuple[bytes, dict[str, Any]]] = StaticBuildCache(
    name="skill-package", maxsize=8, normalize=canonical_base_url
)


class CreateAgentBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, description="agent 名称，全局唯一")
    role: str = Field("稳健打板手", max_length=64, description="Role（打法定位）")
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
        agent = await CreateAgent(
            SqlIdentityRepository(session),
            SqlEventStore(session),
            SqlRoleCatalog(session),
            workspace_seed=RoleWorkspaceSeeder(SqlAgentRepository(session)),
        ).execute(
            name=body.name,
            role=body.role,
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
                "max_position_pct": float(agent.mandate.max_position_pct),
                "max_gross_pct": float(agent.mandate.max_gross_pct),
                "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
                "max_trades_per_day": agent.mandate.max_trades_per_day,
            },
        }
    )


@router.get("/agents")
async def list_agents(user: UserDep):
    """调用者名下的 agent 列表（用户通道）。

    归属过滤在 SQL（`list_agents_by_owner`）：匿名 401，别人的 agent 不会出现在
    任何一页；软删 agent 默认不列（与 `/my/agents` 同口径）。
    平台级全量列表走管理端 `/admin/agents`，用户端富字段走 `/my/agents`。
    """
    async with session_scope() as session:
        agents = await ListMyAgents(SqlIdentityRepository(session)).execute(
            user.user.id, include_deleted=False
        )
    return api_ok(
        {
            "agents": [
                {
                    "agent_id": a.id,
                    "name": a.name,
                    "role": a.role,
                    "status": a.status.value,
                    "auto_level": a.auto_level.value,
                }
                for a in agents
            ],
            "count": len(agents),
        }
    )


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: UUID, user: UserDep):
    """调用者名下某个 agent 的详情。别人的 id 与软删 agent 一律 404（不泄露存在性）。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agent = await GetMyAgent(repo).execute(
            user.user.id, agent_id, include_deleted=False
        )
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
            "additional_playbook_ids": list(agent.additional_playbook_ids),
            "memory_namespace": agent.memory_namespace,
            "mandate": {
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
                    "expires_at": to_beijing_iso(k.expires_at) if k.expires_at else None,
                    "last_used_at": to_beijing_iso(k.last_used_at) if k.last_used_at else None,
                }
                for k in keys
            ],
        }
    )


@router.post("/agents/{agent_id}/pairing-code")
async def issue_pairing_code(
    agent_id: UUID,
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
            "expires_at": to_beijing_iso(code.expires_at),
            "exchange_url": "/api/v1/pairing/exchange",
        }
    )


@router.post("/pairing/exchange")
async def exchange_pairing_code(request: Request, body: ExchangeBody):
    """配对码换 apikey（agent 侧首次接入用，无需登录）。

    按来源 IP 做基本限流（VULN-05）：防高速猜码/刷接口；超限 429 `auth.rate_limited`
    + `Retry-After`。
    """
    ip = rate_limit_client_ip(
        request, trust_proxy_headers=trusts_forwarded_headers(request)
    ) or "unknown"
    ip_token = opaque_ip(ip, secret=settings.auth_throttle_ip_secret)
    async with session_scope() as session:
        outcome = await SqlAuthThrottle(
            session,
            retention_hours=settings.auth_throttle_retention_hours,
            cleanup_interval_seconds=settings.auth_throttle_cleanup_interval_seconds,
            cleanup_batch_size=settings.auth_throttle_cleanup_batch_size,
            cleanup_max_batches=settings.auth_throttle_cleanup_max_batches,
        ).consume(
            pairing_exchange_ip_key(ip_token),
            policy=RateLimitPolicy(
                limit=settings.pairing_exchange_ip_max_requests,
                window_minutes=settings.pairing_exchange_window_minutes,
            ),
            now=now_utc(),
        )
    if not outcome.allowed:
        raise rate_limited_error("配对码兑换过于频繁，请稍后再试", outcome.retry_after_seconds)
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
            "expires_at": to_beijing_iso(key.expires_at) if key.expires_at else None,
            "note": "apikey 只显示一次，请立刻写入本机 MCP 配置",
        }
    )


@router.post("/agents/{agent_id}/apikeys")
async def issue_api_key(agent_id: UUID, body: IssueKeyBody, actor: OwnerDep):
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
            "expires_at": to_beijing_iso(key.expires_at) if key.expires_at else None,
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
    """agent 自述：身份 + mandate + 可写性 + 打法（agent 无权改）。

    打法给两份：`playbook_id` / `additional_playbook_ids`（老键，只有 id）与
    `playbook` / `additional_playbooks`（item 132：带 key 与名字）。**只返回当前查看者
    可见的打法**（同一套 `is_visible_to_user`），看不到的不出现——agent 照 id 编不出
    名字，也拿不到别人的私有打法。

    **mandate / 板块 / 打法 / 禁买读默认账户的规则**（item 275-S4，设计 §7.1）：
    账户规则 > `agent.mandate` > `settings` 默认。没有账户绑定时 mandate 回退
    `agent.mandate`；账户没配打法/禁买（空）再回退 role profile（item 261 的数据
    来源只当兜底）。板块不回退「全放开」：账户未配时给 `["main"]`（fail-closed）。
    """
    async with session_scope() as session:
        return api_ok(await prompt_identity(session, identity))


class ConfigRequestBody(BaseModel):
    """agent 提交配置变更申请（D4）。本期只支持换角色。"""

    kind: str = Field(default="role", max_length=20, description="本期只接受 role")
    target: str = Field(min_length=1, max_length=64, description="要换成的角色名")
    reason: str = Field(min_length=1, max_length=500, description="为什么需要换")


@router.post("/agent/config-requests")
async def create_config_request(body: ConfigRequestBody, identity: AgentIdentityDep):
    """agent 申请更换配置（本期只支持角色）：落待批记录 + 发 `agent.config_requested`。

    **不直接改 `agent.role`**——角色是 owner 的授权边界，改动只能由 owner 批准。
    重复申请同一个目标返回原单（`created=false`），换一个目标 409 让先等 owner 处理。
    """
    async with session_scope() as session:
        request, created = await CreateAgentConfigRequest(
            SqlIdentityRepository(session),
            SqlAgentConfigRequestRepository(session),
            SqlRoleCatalog(session),
        ).execute(
            agent_id=identity.agent.id,
            kind=body.kind,
            target=body.target,
            reason=body.reason,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="agent.config.request",
                subject_type="agent_config_request",
                subject_id=str(request.id),
                result="success",
                detail={
                    "agent_id": str(identity.agent.id),
                    "kind": request.kind,
                    "current": request.current,
                    "requested": request.requested,
                    "reason": request.reason,
                    "created": created,
                },
            ),
        )
        await session.commit()
    return api_ok({**request.to_payload(), "created": created})


@router.get("/agent/config-requests")
async def list_own_config_requests(identity: AgentIdentityDep, limit: int = Query(20, ge=1, le=100)):
    """agent 看自己提过的申请与审批结果（列表来自 `agent_config_request`）。"""
    async with session_scope() as session:
        result = await ListAgentConfigRequests(
            SqlAgentConfigRequestRepository(session)
        ).for_agent(identity.agent.id, limit=limit)
    return api_ok(result.to_dict())


@router.get("/agent/environment")
async def agent_environment(identity: AgentIdentityDep):
    """system prompt 的环境快照（listener 组装 system 段时调，item 273 S1）。

    四块事实各归各域：owner / 账户 / 本金池（identity + trading）、比赛（competition）、
    订阅（events）。这里只读、逐块降级：缺的块给空值 + `gaps` 里一句人话，
    listener 据此少渲染一段，但不许把「拿不到」写成「没有」。
    """
    async with session_scope() as session:
        snapshot = await environment_snapshot(
            session,
            agent_id=identity.agent.id,
            owner_user_id=identity.agent.owner_user_id,
        )
    return api_ok(snapshot)


@router.get("/agent/environment/rebuild-key")
async def agent_environment_rebuild_key(identity: AgentIdentityDep):
    """会话重建键里「只有服务端知道」的那半：比赛签名（每轮调，轻查询）。

    listener 把它连同 `/agent/me` 交给 `rebuild_fingerprint()`；签名不变就续用上一轮
    会话（system 段逐字节不变，前缀缓存命中）。**不读规则全文**——那是
    `/agent/environment` 的事，只在真渲染 system 段时才值得拉。
    """
    async with session_scope() as session:
        rows = await contest_rows(session, agent_id=identity.agent.id)
        prompt_signature = await prompt_environment_signature(
            session,
            agent_id=identity.agent.id,
            owner_user_id=identity.agent.owner_user_id,
        )
    return api_ok(
        {
            "competition_signature": competition_signature(rows),
            "prompt_environment_signature": prompt_signature,
            "contest_count": len(rows),
            "as_of": to_beijing_iso(now_cn()),
        }
    )


@router.get("/agent/bootstrap")
async def agent_bootstrap(request: Request, identity: AgentIdentityDep):
    """agent 启动自检包：该跑哪一版 listener / 技能包、MCP 挂哪、文档在哪。

    **只说事实、不发凭据**：`mcp_servers` 里的 header 是占位说明，真 key 由 listener
    从本机凭据读（`docs/security.md`）。agent key 鉴权只为「查自己的 agent」，不传 id。
    返回体保持加字段兼容：旧 listener 不认这个接口时 404，按「服务端太老」静默跳过。
    """
    payload = build_bootstrap(_base_url(request), agent_id=identity.agent.id)
    payload["agent_id"] = identity.agent.id
    payload["agent_name"] = identity.agent.name
    return api_ok(payload)


# ---------------------------------------------------------------- 接入文档


def _base_url(request: Request) -> str:
    """对外可达的 base（`PUBLIC_BASE_URL` / 代理头 / 请求），见 shared/kernel/base_url.py。"""
    return public_base(request)


@router.get("/install.md", response_class=PlainTextResponse, include_in_schema=False)
async def install_doc(
    request: Request,
    response: Response,
    cli: Annotated[
        str | None, Query(description="claude/codex/qwen/dsh/opencode；给了就直接给该引擎版本")
    ] = None,
):
    """接入总入口（`agent-bridge.md` §2）：agent 自己读、自己装。

    默认返回总入口（你是谁 + 客户端表 + 各客户端专属文档地址）；带 `?cli=` 时直接给
    该引擎的完整版本，兼容老链接。
    """
    response.headers.update(host_dependent_headers())
    base = _base_url(request)
    if cli is not None and cli in ENGINES:
        return render_install_md(base, cli)  # type: ignore[arg-type]
    return render_install_index_md(base)


@router.get("/install/{engine_slug}.md", response_class=PlainTextResponse, include_in_schema=False)
async def install_doc_for_engine(request: Request, response: Response, engine_slug: str):
    """按客户端拆的接入文档：只保留该客户端的 MCP 写法，listener 的 `--cli` 钉死。"""
    from app.shared.kernel.errors import NotFound

    response.headers.update(host_dependent_headers())
    engine = SLUG_TO_ENGINE.get(engine_slug)
    if engine is None:
        raise NotFound("未知客户端", detail={"engine_slug": engine_slug})
    return render_install_md(_base_url(request), engine)  # type: ignore[arg-type]


@router.get("/skill.md", response_class=PlainTextResponse, include_in_schema=False)
async def skill_doc():
    """退回路径：不支持 Agent Skills 的客户端把这段正文读进上下文。

    完整技能包（frontmatter + references + 安装脚本）走 `/api/v1/skill.zip`。
    """
    return render_skill_body()


@router.get("/skill.zip", include_in_schema=False)
async def skill_zip(request: Request) -> Response:
    """Agent Skill 包：解压到 `~/.claude/skills/` 即被客户端当成技能加载。"""
    blob, _manifest = await skill_package_cache.get(_base_url(request), build_skill_package)
    return Response(
        content=blob,
        media_type="application/zip",
        headers={
            "content-disposition": 'attachment; filename="ashare-arena-skill.zip"',
            **host_dependent_headers(),
        },
    )


@router.get("/skill/manifest", include_in_schema=False)
async def skill_manifest(request: Request, response: Response) -> dict:
    """技能包清单：`{version, built_at, files:{路径:sha256}, zip_sha256, size}`。

    **无鉴权**：包本身（`/skill.zip`）就是公开安装物，清单里只有哈希与版本，没有任何
    凭据；给它加 key 反而挡住「还没配对就想先看看版本」的场景。listener 下载 zip 后拿
    `zip_sha256` 校验字节、拿 `files` 逐文件校验解压结果。
    """
    response.headers.update(host_dependent_headers())
    _blob, manifest = await skill_package_cache.get(_base_url(request), build_skill_package)
    return manifest


OwnerKeyDep = Annotated[str, Depends(require_owner)]
