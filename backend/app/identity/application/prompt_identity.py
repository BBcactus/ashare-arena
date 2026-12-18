from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.agent_gates import is_local_tools_allowed, is_web_allowed
from app.agent.domain.permission_mode import permission_mode_state
from app.agent.infrastructure.permission_mode import get_permission_mode
from app.core.auth_config import dev_anonymous_fallback_enabled
from app.core.config import settings
from app.identity.application.presence import presence_map
from app.identity.domain.models import AgentIdentity
from app.identity.infrastructure.account_rules import SqlAgentAccountRules
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.kernel.capabilities import effective_capabilities
from app.strategy.domain.role_profile import default_lite_profile, default_prompt_profile


async def prompt_identity(session: AsyncSession, identity: AgentIdentity) -> dict:
    agent = identity.agent
    viewer_user_id = identity.user_id or agent.owner_user_id
    ids = [agent.playbook_id] if agent.playbook_id is not None else []
    ids.extend(agent.additional_playbook_ids)
    catalog: dict[int, object] = {}
    # 角色闸门（item 111 / S2）：listener 拼 prompt、MCP 过滤 tools/list 都读这里。
    # 角色行不存在 → gate=None，按「交易角色、全量能力」返回，保持存量 agent 行为。
    role_catalog = SqlRoleCatalog(session)
    if ids:
        catalog = await role_catalog.visible_playbooks(ids, viewer_user_id=viewer_user_id)
    gate = await role_catalog.role_gate(agent.role)
    # 角色长文本描述（人设/买卖逻辑/风格/持有周期/打法约束）：listener 拼 prompt
    # 「你是谁」段用。角色行不存在 → None，与 role_kind 一样按「没有描述」返回空值。
    profile = await role_catalog.role_profile(agent.role)
    # 账户级规则（item 275-S4）：默认账户优先，无绑定返回 None 走三级兜底。
    account = await SqlAgentAccountRules(session).default_account_rules(agent.id)
    # 账户级主打法（D2）可能不在 agent 自己的可见打法集合里（owner 给该账户单独设的），
    # 单独按查看者可见性解析 key/name——不可见就留空，不编名字。
    if (
        account is not None
        and account.playbook_id is not None
        and account.playbook_id not in catalog
    ):
        catalog.update(
            await role_catalog.visible_playbooks(
                [account.playbook_id], viewer_user_id=viewer_user_id
            )
        )
    # 真实在线判据：`status` 是身份状态（启用/暂停/停用），不是「执行端活着」——
    # listener 进程死了 status 仍是 active。online 取 bridge_channel 心跳（TTL 90s，
    # 与 `/my/agents` 同一份 presence.py），前端据此显示在线/离线。
    presence = (await presence_map(SqlIdentityRepository(session), [agent.id]))[agent.id]
    # 本机本地工具总闸（item 242）：listener 用它决定 ACP 是否按 kind 拒绝、CLI 是否
    # 拼 `--disallowedTools`。配置中心一行（scope=global），缺行=放行。
    local_tools_allowed = await is_local_tools_allowed(session)
    # 出网开关（片 D）：每个 agent 自己的配置行（scope=agent id），缺行=开。listener
    # 每轮拉一次，owner 改完下一轮唤醒即生效；SSRF 目标级检查与出网审计不受它影响。
    allow_web = await is_web_allowed(session, agent.id)
    # 逐 agent ACP 权限档位：显式覆盖或默认 full（provider 原生 mode id）；
    # DSH 无 mode → 空值，不虚构。`source` 让 listener 区分默认可降级 vs 显式 fail-closed。
    configured_permission_mode = await get_permission_mode(session, agent.id)
    permission_mode = permission_mode_state(agent.engine, configured_permission_mode)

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
    allowed_boards_payload = list(account.allowed_boards) if account is not None else ["main"]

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

    # 账户级生效打法（D2）：账户设了用自己的，没设回退 agent 主打法。
    account_playbook_id = (
        account.playbook_id
        if account is not None and account.playbook_id is not None
        else agent.playbook_id
    )
    account_playbook_ref = _ref(account_playbook_id)

    return {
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
        # 账户级生效打法（D2）：账户设了用自己的，没设回退 agent 主打法。
        # 老 listener 不读这个键；prompt 的多账户段读 `/agent/environment.accounts`。
        "account_playbook": {
            "account_id": account.account_id if account is not None else None,
            "playbook_id": account_playbook_id,
            "key": account_playbook_ref.get("key") if account_playbook_ref else None,
            "name": account_playbook_ref.get("name") if account_playbook_ref else None,
            "source": (
                "account"
                if account is not None and account.playbook_id is not None
                else "agent_fallback"
            ),
        },
        "memory_namespace": agent.memory_namespace,
        "mandate": mandate_payload,
        # ---- 角色闸门（item 111 / S2，只加字段，不改老键语义）
        "role_kind": gate.kind if gate is not None else "trading",
        "trading_enabled": gate.trading_enabled if gate is not None else True,
        "capabilities": list(capabilities),
        # 覆盖来源：`agent` = 后台单独开通，`role` = 跟随角色。工具清单过滤读的都是
        # 上面的 `capabilities`，这两个键只给前端/排障看。
        "capabilities_source": ("agent" if agent.capabilities_override is not None else "role"),
        "capabilities_override": (
            list(agent.capabilities_override) if agent.capabilities_override is not None else None
        ),
        # item 242：本机本地工具（读写文件 / 执行命令 / 联网）的总闸。默认 true；
        # 管理员在配置中心把 agent.local_tools_allowed 关掉后，listener 下一轮即收紧。
        "local_tools_allowed": local_tools_allowed,
        # 片 D：这个 agent 的出网开关（WebSearch / WebFetch / codex web_search），
        # 缺配置行=开；关闭时本机读写/命令照常，只断出网。
        "allow_web": allow_web,
        "permission_mode": str(permission_mode["value"] or ""),
        "permission_mode_source": str(permission_mode["source"]),
        "budget": gate.budget if gate is not None else {},
        "run_profile": gate.run_profile if gate is not None else {},
        "output_contract": gate.output_contract if gate is not None else {},
        # ---- prompt 组装档位（item 267-S1）：可选段 / 半稳段上限 / 打法模板覆盖 /
        # lite 档。`role` 表还没有这一列，S1 只按 kind 下发代码里的默认值；listener
        # 不读也不影响（老 listener 只会少这两个键）。`lite_profile` 是
        # `prompt_profile.lite` 的平铺副本，给「只关心静默轮」的读方少剥一层。
        "prompt_profile": default_prompt_profile(gate.kind if gate is not None else "trading"),
        "lite_profile": default_lite_profile(gate.kind if gate is not None else "trading"),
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
        "dev_mode": dev_anonymous_fallback_enabled(settings),
    }
