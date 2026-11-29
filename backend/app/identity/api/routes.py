"""身份接入 REST（`docs/security.md`、`docs/agent-onboarding.md`）。

owner 通道（`X-ZT-Key`）管 agent 与凭据；agent 通道（`Authorization: Bearer <apikey>`）
只读自己的身份。所有写操作落审计（append-only）。
"""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.agent.infrastructure.local_tools import is_local_tools_allowed
from app.agent.infrastructure.web_gate import is_web_allowed
from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, OwnerDep, require_owner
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
from app.identity.application.bootstrap import build_bootstrap
from app.identity.application.presence import presence_map
from app.identity.application.skill_package import (
    build_skill_manifest,
    build_skill_zip,
    render_skill_body,
)
from app.identity.infrastructure.account_rules import SqlAgentAccountRules
from app.identity.infrastructure.agent_environment import (
    contest_rows,
    environment_snapshot,
    prompt_environment_signature,
)
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.base_url import public_base
from app.shared.kernel.capabilities import effective_capabilities
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.prompt_key import competition_signature
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn, to_beijing_iso
from app.strategy.domain.role_profile import (
    default_lite_profile,
    default_prompt_profile,
)

router = APIRouter(
    prefix="/api/v1", tags=["identity"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


class CreateAgentBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, description="agent 名称，全局唯一")
    role: str = Field("稳健打板手", max_length=64, description="Role（打法定位）")
    max_position_pct: float | None = Field(None, gt=0, le=1)
    max_gross_pct: float | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: float | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0)
    max_held_orders_per_day: int | None = Field(
        None, ge=0, description="平台唤醒（held）会话每日自主下单上限，0 = 不许自主下单"
    )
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
            max_held_orders_per_day=(
                body.max_held_orders_per_day
                if body.max_held_orders_per_day is not None
                else settings.default_max_held_orders_per_day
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
            "max_held_orders_per_day": agent.max_held_orders_per_day,
            "mandate": {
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
                }
                for a in agents
            ],
            "count": len(agents),
        }
    )


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: UUID):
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
            "additional_playbook_ids": list(agent.additional_playbook_ids),
            "memory_namespace": agent.memory_namespace,
            "max_held_orders_per_day": agent.max_held_orders_per_day,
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
    agent = identity.agent
    viewer_user_id = identity.user_id or agent.owner_user_id
    ids = [agent.playbook_id] if agent.playbook_id is not None else []
    ids.extend(agent.additional_playbook_ids)
    catalog: dict[int, object] = {}
    # 角色闸门（item 111 / S2）：listener 拼 prompt、MCP 过滤 tools/list 都读这里。
    # 角色行不存在 → gate=None，按「交易角色、全量能力」返回，保持存量 agent 行为。
    async with session_scope() as session:
        role_catalog = SqlRoleCatalog(session)
        if ids:
            catalog = await role_catalog.visible_playbooks(
                ids, viewer_user_id=viewer_user_id
            )
        gate = await role_catalog.role_gate(agent.role)
        # 角色长文本描述（人设/买卖逻辑/风格/持有周期/打法约束）：listener 拼 prompt
        # 「你是谁」段用。角色行不存在 → None，与 role_kind 一样按「没有描述」返回空值。
        profile = await role_catalog.role_profile(agent.role)
        # 账户级规则（item 275-S4）：默认账户优先，无绑定返回 None 走三级兜底。
        account = await SqlAgentAccountRules(session).default_account_rules(agent.id)
        # 真实在线判据：`status` 是身份状态（启用/暂停/停用），不是「执行端活着」——
        # listener 进程死了 status 仍是 active。online 取 bridge_channel 心跳（TTL 90s，
        # 与 `/my/agents` 同一份 presence.py），前端据此显示在线/离线。
        presence = (await presence_map(SqlIdentityRepository(session), [agent.id]))[agent.id]
        # 本机本地工具总闸（item 242）：listener 用它决定 ACP 是否按 kind 拒绝、CLI 是否
        # 拼 `--disallowedTools`。配置中心一行（scope=global），缺行=放行。
        local_tools_allowed = await is_local_tools_allowed(session)
        # 出网总闸（S3）：与本地工具闸正交，缺行=关闭。listener 每轮拉一次，改配置
        # 下一轮唤醒即生效。
        allow_web = await is_web_allowed(session)

    # 取值优先级：账户规则 > agent.mandate > settings 默认；打法/禁买账户空时回退 role。
    if account is not None:
        mandate_payload = dict(account.mandate)
    else:
        mandate_payload = {
            "max_position_pct": float(agent.mandate.max_position_pct),
            "max_gross_pct": float(agent.mandate.max_gross_pct),
            "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
            "max_trades_per_day": agent.mandate.max_trades_per_day,
        }
    allowed_playbooks_payload = (
        list(account.allowed_playbooks)
        if account is not None and account.allowed_playbooks
        else (profile or {}).get("allowed_playbooks") or []
    )
    forbidden_payload = (
        list(account.forbidden)
        if account is not None and account.forbidden
        else (profile or {}).get("forbidden") or []
    )
    allowed_boards_payload = (
        list(account.allowed_boards) if account is not None else ["main"]
    )

    # 角色能力 + agent 级覆盖（item 274 片5）：覆盖非 NULL 时整份替换角色能力，
    # 让后台能只给一个 agent 开通 strategy.config，不影响同角色的其他 agent。
    role_capabilities = gate.capabilities if gate is not None else ("*",)
    capabilities = effective_capabilities(role_capabilities, agent.capabilities_override)

    def _ref(playbook_id: int | None) -> dict[str, object] | None:
        if playbook_id is None:
            return None
        ref = catalog.get(playbook_id)
        if ref is None:  # 不存在 / 不可见：id 照给，名字留空，不编
            return {"id": playbook_id, "key": None, "name": None}
        return {"id": ref.playbook_id, "key": ref.key, "name": ref.name}

    return api_ok(
        {
            "agent_id": agent.id,
            "principal_id": identity.principal.id,
            # owner 的用户 id（`user_account.id`，不是 principal id）；平台公共 agent 为 None。
            # item 273 S1：listener 的 rebuild_key 哈希它——换绑 owner 必须重建会话（权限边界变了）。
            "owner_user_id": agent.owner_user_id,
            "name": agent.name,
            "role": agent.role,
            "status": agent.status.value,
            "auto_level": agent.auto_level.value,
            "can_write": agent.can_write,
            "autoexec_enabled": agent.autoexec_enabled,
            # 主打法 + 附加打法（item 122）：主只有一个，附加是参考清单。
            # 老版本 agent 读不到这两个键也不影响（没用它们做权限判定）。
            "playbook_id": agent.playbook_id,
            "additional_playbook_ids": list(agent.additional_playbook_ids),
            # item 132：id 之外还带 key 与名字，agent 不用再调 playbook_list 反查。
            "playbook": _ref(agent.playbook_id),
            "additional_playbooks": [
                ref for ref in (_ref(i) for i in agent.additional_playbook_ids) if ref
            ],
            "memory_namespace": agent.memory_namespace,
            "max_held_orders_per_day": agent.max_held_orders_per_day,
            "mandate": mandate_payload,
            # ---- 角色闸门（item 111 / S2，只加字段，不改老键语义）
            "role_kind": gate.kind if gate is not None else "trading",
            "trading_enabled": gate.trading_enabled if gate is not None else True,
            "capabilities": list(capabilities),
            # 覆盖来源：`agent` = 后台单独开通，`role` = 跟随角色。工具清单过滤读的都是
            # 上面的 `capabilities`，这两个键只给前端/排障看。
            "capabilities_source": (
                "agent" if agent.capabilities_override is not None else "role"
            ),
            "capabilities_override": (
                list(agent.capabilities_override)
                if agent.capabilities_override is not None
                else None
            ),
            # item 242：本机本地工具（读写文件 / 执行命令 / 联网）的总闸。默认 true；
            # 管理员在配置中心把 agent.local_tools_allowed 关掉后，listener 下一轮即收紧。
            "local_tools_allowed": local_tools_allowed,
            # S3：agent 出网（WebSearch / WebFetch / codex web_search）总闸。默认 false；
            # 关闭时本机读写/命令照常，只断出网。
            "allow_web": allow_web,
            "budget": gate.budget if gate is not None else {},
            "run_profile": gate.run_profile if gate is not None else {},
            "output_contract": gate.output_contract if gate is not None else {},
            # ---- prompt 组装档位（item 267-S1）：可选段 / 半稳段上限 / 打法模板覆盖 /
            # lite 档。`role` 表还没有这一列，S1 只按 kind 下发代码里的默认值；listener
            # 不读也不影响（老 listener 只会少这两个键）。`lite_profile` 是
            # `prompt_profile.lite` 的平铺副本，给「只关心静默轮」的读方少剥一层。
            "prompt_profile": default_prompt_profile(
                gate.kind if gate is not None else "trading"
            ),
            "lite_profile": default_lite_profile(
                gate.kind if gate is not None else "trading"
            ),
            # ---- 角色描述（软指导身份，只加字段，不参与权限判定）。
            # 老 listener 不读这些键，不影响；老服务端不回时 listener 侧按空处理。
            "brief": (profile or {}).get("brief") or {},
            "style": (profile or {}).get("style") or "",
            "horizon": (profile or {}).get("horizon") or "",
            "forbidden": forbidden_payload,
            "allowed_playbooks": allowed_playbooks_payload,
            # 默认账户允许买入的板块（Board 枚举值）：listener 渲染「允许板块」行。
            # 账户未配 / 老服务端 → `["main"]`，与账户规则 fail-closed 缺省一致。
            "allowed_boards": allowed_boards_payload,
            # ---- 执行端在线状态（与 `/my/agents` 同口径：bridge_channel 心跳，TTL 90s）
            "online": bool(presence["online"]),
            "last_seen_at": presence["last_seen_at"],
            # ---- 本机技能包（item 199）：listener 心跳自报，服务端比对后给小字提示用
            "skill_version": presence["skill_version"],
            "skill_outdated": bool(presence["skill_outdated"]),
            "latest_skill_version": presence["latest_skill_version"],
            "dev_mode": not settings.api_auth_required,
        }
    )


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
            session, agent_id=identity.agent.id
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
    cli: Annotated[
        str | None, Query(description="claude/codex/qwen/dsh/opencode；给了就直接给该引擎版本")
    ] = None,
):
    """接入总入口（`agent-bridge.md` §2）：agent 自己读、自己装。

    默认返回总入口（你是谁 + 客户端表 + 各客户端专属文档地址）；带 `?cli=` 时直接给
    该引擎的完整版本，兼容老链接。
    """
    base = _base_url(request)
    if cli is not None and cli in ENGINES:
        return render_install_md(base, cli)  # type: ignore[arg-type]
    return render_install_index_md(base)


@router.get("/install/{engine_slug}.md", response_class=PlainTextResponse, include_in_schema=False)
async def install_doc_for_engine(request: Request, engine_slug: str):
    """按客户端拆的接入文档：只保留该客户端的 MCP 写法，listener 的 `--cli` 钉死。"""
    from app.shared.kernel.errors import NotFound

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
    return Response(
        content=build_skill_zip(_base_url(request)),
        media_type="application/zip",
        headers={
            "content-disposition": 'attachment; filename="ashare-arena-skill.zip"',
        },
    )


@router.get("/skill/manifest", include_in_schema=False)
async def skill_manifest(request: Request) -> dict:
    """技能包清单：`{version, built_at, files:{路径:sha256}, zip_sha256, size}`。

    **无鉴权**：包本身（`/skill.zip`）就是公开安装物，清单里只有哈希与版本，没有任何
    凭据；给它加 key 反而挡住「还没配对就想先看看版本」的场景。listener 下载 zip 后拿
    `zip_sha256` 校验字节、拿 `files` 逐文件校验解压结果。
    """
    return build_skill_manifest(_base_url(request))


OwnerKeyDep = Annotated[str, Depends(require_owner)]
