"""身份接入用例：建 agent / 发配对码 / 换 apikey / 认证（`docs/security.md`、`docs/agent-bridge.md` §2）。

三条铁律落在这里：
1. **身份只来自绑定**：认证只认 apikey hash，绝不看请求体里的 `agent_id`；
2. **明文只出现一次**：apikey / 配对码只在签发响应里返回，库里只有 sha256；
3. **agent 改不了自己的授权**：mandate / auto_level 只能由 owner 通道写，这里不提供 agent 侧入口。
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.core.config import settings
from app.identity.domain.agent_name import DuplicateAgentNameError, agent_name_taken
from app.identity.domain.models import (
    AccessLevel,
    Agent,
    AgentIdentity,
    AgentStatus,
    ApiKey,
    ApiKeyStatus,
    AutoLevel,
    Mandate,
    PairingCode,
    PrincipalKind,
)
from app.identity.domain.ports import (
    AgentAccountRulesPort,
    IdentityRepositoryPort,
    RoleCatalogPort,
    WorkspaceSeedPort,
)
from app.shared.agent_purge.domain import AgentPurgePort

# 默认订阅放在 `shared/events/domain`（`shared/events` 判定「是否默认订阅」时要用，
# 不能反向依赖 identity）；这里 re-export 保持调用方 import 路径不变（item 286-S2）。
from app.shared.events.domain.config_diff import config_changed_event
from app.shared.events.domain.defaults import DEFAULT_SUBSCRIPTIONS
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import (
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
    Unauthorized,
)
from app.shared.kernel.time import now_utc

# 默认订阅的定义已移到 `app.shared.events.domain.defaults`（re-export 见上方 import）。

# 注意力预算（`agent-cycle-and-arena.md` §5）
# token 上限按「一次唤醒跑一个长会话」的实测量级给：复盘/调研/挖掘这类活一天
# 百万起步，80 万会在下午就把 agent 掐成只读。上限是护栏不是配额，正常 agent
# 远用不到 1 亿；真正需要控成本时按 agent 单独调低。
DEFAULT_BUDGET: dict = {
    "max_wakes_per_day": 100,
    "max_tokens_per_day": 100_000_000,
    "coalesce_ms": 0,
    "quiet_hours": [23, 8],
}

PAIRING_CODE_TTL_HOURS = 24
APIKEY_TTL_DAYS = 365


def _actor_origin(agent: Agent) -> str:
    """owner 操作的 `agent.*` 事件用哪个 `origin`。

    **不能写 `agent:{id}`**：那是「agent 自己的副作用」，`matching.is_reflow` 会把它当成
    回灌、60 秒内不给同一个 agent 派唤醒——owner 点「恢复」就永远叫不醒它（item 288 片2
    把启停/解绑/删除的投递从 `append` 改成 `emit` 之后才暴露出来：改之前它们根本不派发，
    所以这个 origin 写错也没人发现）。同一件事在 `agent.config_changed` 上已经踩过一次，
    口径与那里一致：`user:{owner}`，没有归属人时退回 `owner`。
    """
    if agent.owner_user_id is None:
        return "owner"
    return f"user:{agent.owner_user_id}"


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


#: agent apikey 的固定前缀。签发与「凭证类型判定」（`require_user` 区分 apikey/JWT）共用，
#: 别在两处各写一个字面量——改前缀时只改这里。
APIKEY_PREFIX = "zt_"


def agent_access_block_reason(agent: Agent) -> str | None:
    """apikey 通道的身份闸：返回阻止该 agent 使用凭据的错误码，可用时返回 None。

    `disabled` 是管理员停用/删除的终态（`docs/my-agent.md` §7）：既有 key 不批量吊销，
    但认证层一律拒绝。软删（`deleted_at` 非空）走更具体的 `agent.deleted`。
    **`paused` 不在这里**：暂停只停唤醒，凭据与工具调用照旧。

    判定顺序固定 **deleted 优先**：软删会把 `status` 一并落成 `disabled`，两个条件
    同时命中时错误码必须稳定为 `agent.deleted`（终态更具体），先判 `deleted_at`
    保证这一点。
    """
    if agent.deleted_at is not None:
        return "agent.deleted"
    if agent.status == AgentStatus.DISABLED:
        return "agent.disabled"
    return None


def raise_agent_access_blocked(agent: Agent) -> None:
    """用户 JWT / agent 作用域路径的阻断：命中停用/软删抛 403（不是 401）。

    为什么是 403：前端 `frontend/src/lib/api.ts` 对 401 清登录态（`readEnvelope`），
    把「agent 被停用」报成 401 会把用户踢回登录页——凭据本身没坏，坏的是所选
    agent 的可用性。401 只留给凭据无效（apikey 失效、JWT 过期/吊销）。
    apikey 认证入口仍走 401（`Authenticate`），那是凭证通道自己的语义。
    """
    reason = agent_access_block_reason(agent)
    if reason == "agent.deleted":
        raise Forbidden("agent 已删除，不能执行该操作", code=reason)
    if reason == "agent.disabled":
        raise Forbidden("agent 已停用，不能执行该操作", code=reason)


def _ensure_agent_can_issue_credential(agent: Agent, *, what: str = "apikey") -> None:
    """签发凭据（apikey / 配对码）前的同一道闸。

    停用拒签 409 `agent.disabled`；软删按 item 141 口径 404 `agent.not_owned`。
    两个签发入口不共用它会分叉成「apikey 拒、配对码还能发」——配对码换出的正是
    apikey，等于绕开 apikey 的闸。
    """
    reason = agent_access_block_reason(agent)
    if reason == "agent.deleted":
        raise NotFound("agent 不存在", code="agent.not_owned")
    if reason == "agent.disabled":
        raise Conflict(f"agent 已停用，不能签发{what}", code="agent.disabled")


def new_secret(prefix: str = "") -> str:
    return f"{prefix}{secrets.token_urlsafe(32)}"


@dataclass(slots=True)
class CreateAgent:
    """建一个 agent：principal(agent) + agent + 默认 wake_policy（一个事务）。

    角色 / 打法目录走 `RoleCatalogPort` 只读：**先校验、后建 principal**——建 principal
    是写操作，角色名写错时不该留下半条记录。
    """

    repo: IdentityRepositoryPort
    events: EventStorePort
    catalog: RoleCatalogPort
    # 可选：角色 seed_files 的一次性工作区播种（见 `app.agent.application.role_seed`）。
    # 不传则保持旧行为（只建 agent、不写快照）；测试里的假仓储/catalog 可以省略。
    workspace_seed: WorkspaceSeedPort | None = None

    async def execute(
        self,
        *,
        name: str,
        role: str,
        playbook_id: int | None = None,
        max_position_pct: float | None = None,
        max_gross_pct: float | None = None,
        max_daily_loss_pct: float | None = None,
        max_trades_per_day: int | None = None,
        auto_level: str = AutoLevel.L2.value,
        memory_namespace: str | None = None,
        owner_user_id: UUID | None = None,
    ) -> Agent:
        if not name.strip():
            raise InvalidArgument("agent name 必填")
        mandate_template = await self.catalog.role_mandate(role)
        if mandate_template is None:
            raise Conflict(
                f"角色 {role} 不存在",
                code="agent.role_not_found",
                detail={"role": role},
            )
        if playbook_id is not None and not await self.catalog.playbook_exists(playbook_id):
            raise Conflict(
                f"打法 {playbook_id} 不存在",
                code="agent.playbook_not_found",
                detail={"playbook_id": playbook_id},
            )
        # 重名预检：名字在**活着的 agent**之间全库唯一（`uq_agent_name_active`），
        # 不限 owner。软删让出名字，同名可以重建（索引只约束 `deleted_at IS NULL`）。
        # 预检与 INSERT 之间仍有并发窗口，唯一索引是最后一道闸（见 create_agent 的兜底）。
        if await self.repo.is_agent_name_taken(name):
            raise agent_name_taken(name)
        # 显式值 > 角色 mandate > settings 兜底。角色 mandate 里写 0 等于没写
        # （风控不接受 0 上限），所以用 `or` 而不是 `is not None`。
        max_position_pct = (
            max_position_pct
            if max_position_pct is not None
            else mandate_template.get("max_position_pct") or settings.default_max_position_pct
        )
        max_gross_pct = (
            max_gross_pct
            if max_gross_pct is not None
            else mandate_template.get("max_gross_pct") or settings.default_max_gross_pct
        )
        max_daily_loss_pct = (
            max_daily_loss_pct
            if max_daily_loss_pct is not None
            else mandate_template.get("max_daily_loss_pct") or settings.default_max_daily_loss_pct
        )
        max_trades_per_day = (
            max_trades_per_day
            if max_trades_per_day is not None
            else mandate_template.get("max_trades_per_day") or settings.default_max_trades_per_day
        )
        mandate = Mandate(
            max_position_pct=_to_decimal(max_position_pct),
            max_gross_pct=_to_decimal(max_gross_pct),
            max_daily_loss_pct=_to_decimal(max_daily_loss_pct),
            max_trades_per_day=int(max_trades_per_day),
        )
        principal = await self.repo.create_principal(
            kind=PrincipalKind.AGENT.value, display_name=name
        )
        try:
            agent = await self.repo.create_agent(
                principal_id=principal.id,
                name=name,
                role=role,
                max_position_pct=float(mandate.max_position_pct),
                max_gross_pct=float(mandate.max_gross_pct),
                max_daily_loss_pct=float(mandate.max_daily_loss_pct),
                max_trades_per_day=mandate.max_trades_per_day,
                auto_level=auto_level,
                memory_namespace=memory_namespace or f"agent.{name}",
                playbook_id=playbook_id,
                owner_user_id=owner_user_id,
            )
        except DuplicateAgentNameError:
            # 并发同名：预检时还没有，INSERT 撞了唯一索引。对外与串行重名同一个 409；
            # repository 已回滚（同事务的 principal 不留孤儿）。
            raise agent_name_taken(name) from None
        if self.workspace_seed is not None:
            # 只在创建/首次绑定角色时播种；角色后续更新与模板升级不回灌、不覆盖。
            role_seed = getattr(self.catalog, "role_seed", None)
            seed_files = await role_seed(role) if callable(role_seed) else None
            if seed_files:
                await self.workspace_seed.seed_workspace(
                    agent_id=agent.id, seed_files=dict(seed_files)
                )
        await self.events.upsert_policy(
            WakePolicyRecord(
                agent_id=agent.id,
                # 去重：默认订阅里 P0 全订与显式项可能重叠，写库前再兜一次，避免
                # 管理端表格出现两行同 pattern（item 286-S2）。
                subscribe_on=list(dict.fromkeys(DEFAULT_SUBSCRIPTIONS)),
                subscribe_where={},
                priority=2,
                budget=dict(DEFAULT_BUDGET),
            )
        )
        await self.repo.commit()
        return agent


async def _owner_credential_version(
    repo: IdentityRepositoryPort, owner_user_id: UUID | None
) -> int | None:
    """agent 归属用户当前的 `credential_version`（agent 凭据水位）。

    平台 agent（`owner_user_id IS NULL`，owner 通道签发的公共 agent）没有用户水位，
    固定按 0；归属用户已被删除时返回 None，由调用方按「凭据已失效」处理。
    """
    if owner_user_id is None:
        return 0
    owner = await repo.get_user_by_id(owner_user_id)
    return None if owner is None else owner.credential_version


async def apikey_identity_block(
    repo: IdentityRepositoryPort,
    key: ApiKey | None,
    agent: Agent | None,
    *,
    now: datetime,
) -> str | None:
    """apikey 当前能否继续代表 agent：可用返回 None，否则返回错误码。

    `Authenticate`（换身份）与 SSE 长连接复查共用这一处，key 有效性、agent 终态与
    owner 水位规则都只写一份，避免两套实现以后分叉：

    - key 不存在 / 非 active / 已过期 → `auth.apikey_invalid` / `auth.apikey_expired`
      （认证方按「凭证坏了」处理，SSE 复查按收流处理）；
    - agent 终态（#343：deleted 优先 → disabled，`paused` 不拦）；
    - owner 的 `credential_version` 与签发时不一致 → `auth.apikey_stale`；平台 agent
      （`owner_user_id IS NULL`）没有用户水位，按 0 比对。
    """
    if key is None or key.status != ApiKeyStatus.ACTIVE:
        return "auth.apikey_invalid"
    if key.expires_at is not None and key.expires_at <= now:
        return "auth.apikey_expired"
    if agent is None:
        return "agent.deleted"
    block = agent_access_block_reason(agent)
    if block is not None:
        return block
    owner_version = await _owner_credential_version(repo, agent.owner_user_id)
    if owner_version is None or key.user_credential_version != owner_version:
        return "auth.apikey_stale"
    return None


@dataclass(slots=True)
class IssuePairingCode:
    """签发一次性配对码（24h 有效，明文只返回这一次）。"""

    repo: IdentityRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        ttl_hours: int = PAIRING_CODE_TTL_HOURS,
        engine: str | None = None,
        now: datetime | None = None,
    ) -> tuple[str, PairingCode]:
        now = now or now_utc()
        # 与删除同一把 agent 行锁：删除进行中时不插新码，否则删除作废旧码之后还可能
        # 多出一条「未兑换」的死码（虽然它已换不回凭据，但会让库里状态自相矛盾）。
        agent = await self.repo.get_agent_for_update(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        # 与 `IssueApiKey` 同一道闸：配对码换出的就是 apikey，停用 agent 两边都要拒
        # （deleted → 404 `agent.not_owned`、disabled → 409 `agent.disabled`），
        # 否则「停用即全停」只挡住直发、挡不住绕过。
        _ensure_agent_can_issue_credential(agent, what="配对码")
        plain = new_secret("pair_")
        owner_version = await _owner_credential_version(self.repo, agent.owner_user_id)
        code = await self.repo.create_pairing_code(
            principal_id=agent.principal_id,
            agent_id=agent.id,
            code_hash=hash_secret(plain),
            expires_at=now + timedelta(hours=ttl_hours),
            engine=engine,
            user_credential_version=owner_version or 0,
        )
        await self.repo.commit()
        return plain, code


@dataclass(slots=True)
class ExchangePairingCode:
    """用配对码换 apikey（一条配对码只能换一次）。"""

    repo: IdentityRepositoryPort

    async def execute(
        self,
        *,
        code: str,
        name: str = "default",
        ttl_days: int = APIKEY_TTL_DAYS,
        now: datetime | None = None,
    ) -> tuple[str, ApiKey, Agent]:
        now = now or now_utc()
        pairing = await self.repo.get_pairing_by_hash(hash_secret(code))
        if pairing is None:
            raise NotFound("配对码无效")
        if pairing.used_at is not None:
            raise Forbidden("配对码已使用")
        if pairing.expires_at <= now:
            raise Forbidden("配对码已过期")
        if pairing.agent_id is None:
            raise Forbidden("配对码未绑定 agent")
        # 先锁 agent 行、再占码：与 DeleteAgent 取锁顺序一致（agent 行 → pairing_code
        # 行），避免兑换与删除互相等锁成死锁。锁住后读到的 `deleted_at` 是删除方
        # **已提交**的终态，交错时兑换要么排在删除之前做完（随后被删除吊销），要么
        # 排在删除之后直接 404——不会在吊销之后又新建一把可用 key。
        agent = await self.repo.get_agent_for_update(pairing.agent_id)
        if agent is None:
            # 硬删后行已不在；软删/停用由 `_ensure_agent_can_issue_credential` 统一判。
            raise NotFound("agent 不存在", code="agent.not_owned")
        _ensure_agent_can_issue_credential(agent)
        # 口令重置（默认轮换 agent 凭据）会把 owner 的 `credential_version` +1：
        # 重置前签发、尚未兑换的码一并失效。版本比对放在原子占码之前，失败不烧码。
        owner_version = await _owner_credential_version(self.repo, agent.owner_user_id)
        if owner_version is None or pairing.user_credential_version != owner_version:
            raise Forbidden(
                "配对码已失效（口令已重置），请重新签发",
                code="auth.pairing_code_stale",
            )
        # 原子闸：先查后写在并发下会 TOCTOU（6 路同时兑换全部成功）。
        # `claim_pairing_code` 是 `UPDATE ... WHERE used_at IS NULL RETURNING`，
        # 只有第一个请求能拿到；其余一律按「已使用」拒绝。
        if not await self.repo.claim_pairing_code(pairing.id, now):
            raise Forbidden("配对码已使用")
        # 换引擎：配对码指定了新引擎时，先吊销旧引擎的凭据再发新 key，
        # 保证同一 agent 同时只有一个执行端在线（记忆/笔记不动）。
        engine = pairing.engine
        if engine is not None and agent.engine is not None and engine != agent.engine:
            for key in await self.repo.list_api_keys(agent.principal_id):
                if key.status == ApiKeyStatus.ACTIVE:
                    await self.repo.revoke_api_key(key.id, now)
        plain = new_secret(APIKEY_PREFIX)
        api_key = await self.repo.create_api_key(
            principal_id=pairing.principal_id,
            key_hash=hash_secret(plain),
            name=name,
            expires_at=now + timedelta(days=ttl_days),
            user_credential_version=owner_version,
        )
        if engine is not None:
            updated = await self.repo.set_agent_engine(agent.id, engine, now)
            agent = updated or agent
        await self.repo.commit()
        return plain, api_key, agent


@dataclass(slots=True)
class IssueApiKey:
    """owner 通道直接签发 apikey（用于 CI / 重装）。"""

    repo: IdentityRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        name: str = "default",
        ttl_days: int = APIKEY_TTL_DAYS,
        now: datetime | None = None,
    ) -> tuple[str, ApiKey]:
        now = now or now_utc()
        # 与删除同一把行锁：删除吊销之后（同一事务内）不能再补一把 key，否则删除
        # 提交后软删 agent 名下会留一把可用的凭据。
        agent = await self.repo.get_agent_for_update(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        _ensure_agent_can_issue_credential(agent)
        plain = new_secret(APIKEY_PREFIX)
        owner_version = await _owner_credential_version(self.repo, agent.owner_user_id)
        api_key = await self.repo.create_api_key(
            principal_id=agent.principal_id,
            key_hash=hash_secret(plain),
            name=name,
            expires_at=now + timedelta(days=ttl_days),
            user_credential_version=owner_version or 0,
        )
        await self.repo.commit()
        return plain, api_key


@dataclass(slots=True)
class RevokeApiKey:
    repo: IdentityRepositoryPort

    async def execute(self, *, key_id: int, now: datetime | None = None) -> ApiKey:
        now = now or now_utc()
        key = await self.repo.get_api_key_by_id(key_id)
        if key is None:
            raise NotFound("apikey 不存在", detail={"key_id": key_id})
        await self.repo.revoke_api_key(key_id, now)
        await self.repo.commit()
        return ApiKey(
            id=key.id,
            principal_id=key.principal_id,
            name=key.name,
            status=ApiKeyStatus.REVOKED,
            expires_at=key.expires_at,
            last_used_at=key.last_used_at,
            created_at=key.created_at,
            revoked_at=now,
            user_credential_version=key.user_credential_version,
        )


@dataclass(slots=True)
class Authenticate:
    """apikey → 身份。key 本身无效/过期返回 None；agent 停用/删除抛 401 带明确错误码。"""

    repo: IdentityRepositoryPort
    touch: bool = True

    async def execute(self, plain_key: str, *, now: datetime | None = None) -> AgentIdentity | None:
        if not plain_key:
            return None
        now = now or now_utc()
        key = await self.repo.get_api_key_by_hash(hash_secret(plain_key))
        if key is None:
            return None
        principal = await self.repo.get_principal(key.principal_id)
        agent = await self.repo.get_agent_by_principal(key.principal_id)
        if principal is None or agent is None:
            return None
        # 停用/软删是终态：key 本身还有效也要拒绝，错误码带明确原因（删除优先）。
        # 这里**不再返回 None**——「key 坏了」与「agent 被停了」对调用方是两种
        # 完全不同的处置（前者换 key，后者重新接入），统一走这一个闸。
        # 判据与 SSE 复查共用 `apikey_identity_block`，两处不会各自漂移。
        problem = await apikey_identity_block(self.repo, key, agent, now=now)
        if problem in ("auth.apikey_invalid", "auth.apikey_expired"):
            return None
        if problem == "agent.deleted":
            raise Unauthorized("agent 已删除，apikey 不可用", code=problem)
        if problem == "agent.disabled":
            raise Unauthorized("agent 已停用，apikey 不可用", code=problem)
        if problem is not None:
            raise Unauthorized(
                "口令已重置，该 apikey 已失效，请重新签发", code=problem
            )
        if self.touch:
            await self.repo.touch_api_key(key.id, now)
            await self.repo.commit()
        return AgentIdentity(
            principal=principal,
            agent=agent,
            api_key_id=key.id,
            auth_user_id=agent.owner_user_id,
            auth_version=(
                key.user_credential_version if agent.owner_user_id is not None else None
            ),
        )


#: update 的「没传这个字段」哨兵：与显式传 None（清空 playbook 绑定）区分开。
_UNSET: object = object()


@dataclass(frozen=True, slots=True)
class AgentProfileUpdate:
    """改档结果：新的 agent + 非致命的归一提示（主/附加冲突、越界参考等）。

    提示不写进 `Agent`：聚合根只表达「现在是什么」，`warnings` 是这次请求的副作用，
    塞进实体会让别的读路径也带上一条只对写方有意义的文案。
    """

    agent: Agent
    warnings: tuple[str, ...] = ()


@dataclass(slots=True)
class UpdateAgentProfile:
    """改 agent 的展示信息 / mandate / 打法绑定（不用重建 agent，记忆与历史全保留）。

    打法分两层（item 122）：**主打法** `playbook_id` 只有一个，prompt 拼装 / 预设订阅 /
    风控继续读它；**附加打法** `additional_playbook_ids` 是整组替换的参考清单。归一规则：

    - 主打法不能同时出现在附加里：自动从附加剔除，并回一条 warning（不静默改语义）；
    - 附加必须对当前查看者可见（自己的 / 他人 public / 预设），否则 403
      `strategy.playbook_not_visible`；
    - 附加越出角色 `allowed_playbooks` 只 warning 不拦——`allowed_playbooks` 在角色侧
      本来就是软校验（`strategy.domain.models.check_allowed_playbooks`），硬拦会把
      已有 agent 卡死，也与「真正越权在交易风控做」的口径一致。
    - **账户级打法白名单（item 275-S4）是硬拦**：改主打法 / 附加打法时 key 必须在
      每一个**跟随 agent 主打法**的绑定账户（`playbook_id is None`）的
      `allowed_playbooks` 里（空数组 = 不限），否则 403 `risk.mandate.playbook`。
      只校验默认户会在多户下误放/误拒（D3）；账户自设了主打法的按账户打法走、
      不受 agent 主打法影响，故不拿它的白名单拒。没有账户绑定 / 没注入账户端口时
      跳过，保持老数据可改。
    """

    repo: IdentityRepositoryPort
    catalog: RoleCatalogPort | None = None
    account_rules: AgentAccountRulesPort | None = None

    async def execute(
        self,
        *,
        agent_id: UUID,
        name: str | None = None,
        role: str | None = None,
        playbook_id: int | None | object = _UNSET,
        additional_playbook_ids: list[int] | None | object = _UNSET,
        viewer_user_id: UUID | None = None,
        viewer_is_admin: bool = False,
        max_position_pct: float | None = None,
        max_gross_pct: float | None = None,
        max_daily_loss_pct: float | None = None,
        max_trades_per_day: int | None = None,
        autoexec_enabled: bool | None = None,
        commit: bool = True,
    ) -> AgentProfileUpdate:
        agent = await self.repo.get_agent(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        if name is not None and not name.strip():
            raise InvalidArgument("agent name 必填")
        if playbook_id is not _UNSET and playbook_id is not None:
            exists = self.catalog is not None and await self.catalog.playbook_exists(
                int(playbook_id)  # type: ignore[arg-type]
            )
            if not exists:
                raise Conflict(
                    f"打法 {playbook_id} 不存在",
                    code="agent.playbook_not_found",
                    detail={"playbook_id": playbook_id},
                )
        if role is not None and role != agent.role:
            # 换角色前校验角色存在（D4）：`agent.role` 没有 FK，写进一个不存在的名字
            # 会让下单闸门 fail-closed 把 agent 锁死；这里与 CreateAgent 同口径拒。
            exists = self.catalog is not None and await self.catalog.role_mandate(role) is not None
            if not exists:
                raise Conflict(
                    f"角色 {role} 不存在",
                    code="agent.role_not_found",
                    detail={"role": role},
                )
        warnings: list[str] = []
        effective_main = (
            agent.playbook_id if playbook_id is _UNSET else playbook_id  # type: ignore[assignment]
        )
        additional: list[int] | None = None
        if additional_playbook_ids is not _UNSET:
            additional = await self._normalize_additional(
                agent,
                requested=additional_playbook_ids or [],
                main=effective_main,
                viewer_user_id=viewer_user_id,
                viewer_is_admin=viewer_is_admin,
                warnings=warnings,
            )
        await self._check_account_playbooks(
            agent_id,
            main=(
                int(playbook_id)  # type: ignore[arg-type]
                if playbook_id is not _UNSET and playbook_id is not None
                else None
            ),
            additional=additional,
        )
        mandate_fields = {
            "max_position_pct": max_position_pct,
            "max_gross_pct": max_gross_pct,
            "max_daily_loss_pct": max_daily_loss_pct,
            "max_trades_per_day": max_trades_per_day,
        }
        mandate: Mandate | None = None
        if any(value is not None for value in mandate_fields.values()):
            # 局部改：没传的字段沿用原值，避免「只想改日亏损上限，结果仓位被打回默认」
            merged = {k: getattr(agent.mandate, k) for k in mandate_fields}
            merged.update({k: v for k, v in mandate_fields.items() if v is not None})
            mandate = Mandate(
                max_position_pct=_to_decimal(merged["max_position_pct"]),
                max_gross_pct=_to_decimal(merged["max_gross_pct"]),
                max_daily_loss_pct=_to_decimal(merged["max_daily_loss_pct"]),
                max_trades_per_day=int(merged["max_trades_per_day"]),
            )
            # 单票上限不能大于总仓上限（item 132）：与管理员改 mandate 的口径一致
            # （`admin_agent_ops.UpdateAgentMandate` 同一个码），否则「总仓 30%、单票 50%」
            # 这种自相矛盾的组合会被原样写进风控。
            if mandate.max_position_pct > mandate.max_gross_pct:
                raise InvalidArgument(
                    "max_position_pct 不能大于 max_gross_pct（单票上限超过总仓上限没有意义）",
                    code="agent.mandate_inconsistent",
                    detail={
                        "max_position_pct": str(mandate.max_position_pct),
                        "max_gross_pct": str(mandate.max_gross_pct),
                    },
                )
        if (
            name is None
            and role is None
            and mandate is None
            and autoexec_enabled is None
            and playbook_id is _UNSET
            and additional is None
        ):
            return AgentProfileUpdate(agent=agent, warnings=tuple(warnings))
        updated = None
        try:
            updated = await self.repo.update_agent_profile(
                agent_id,
                name=name.strip() if name is not None else None,
                role=role,
                mandate=mandate,
                autoexec_enabled=autoexec_enabled,
                **(
                    {
                        "playbook_id": playbook_id,
                        "clear_playbook": playbook_id is None,
                    }
                    if playbook_id is not _UNSET
                    else {}
                ),
            )
        except DuplicateAgentNameError:
            # 改成别人活着的名字：与创建重名同一个 409，不是 500。
            raise agent_name_taken(name.strip() if name is not None else "") from None
        if additional is not None:
            await self.repo.replace_additional_playbooks(agent_id, additional)
        after_agent = (
            await self.repo.get_agent(agent_id) if additional is not None else None
        ) or updated or agent
        before = await self._profile_snapshot(agent)
        after = await self._profile_snapshot(after_agent)
        event = config_changed_event(
            agent_id=agent_id,
            before=before,
            after=after,
            by=f"user:{viewer_user_id}" if viewer_user_id is not None else "owner",
            at=now_utc(),
            # 不能写 `agent:{id}`：那是「agent 自己的副作用」，matching.is_reflow 会当成
            # 回灌、60 秒内不给同一个 agent 派唤醒——owner 改配置就永远叫不醒它。
            origin=f"user:{viewer_user_id}" if viewer_user_id is not None else "owner",
        )
        if event is not None:
            # 走 `repo.emit`（派发）而不是 `EventStorePort.append`（只落库）：
            # 改了配置却不叫醒 agent，它下一轮 prompt 里还是旧快照（item 288 片2）。
            # 与写库同一个事务：`emit` 用仓储自己的 session，`commit` 在本方法末尾。
            await self.repo.emit(event)
        if commit:
            # `commit=False` 给「一次请求多步改多张表」的调用方（D4 审批：改角色 +
            # 改申请状态 + 审计必须同一个事务），由调用方统一提交。
            await self.repo.commit()
        return AgentProfileUpdate(agent=after_agent, warnings=tuple(warnings))

    async def _profile_snapshot(self, agent: Agent) -> dict[str, object]:
        """把 agent 的配置面拍平成 `config_diff.CONFIG_FIELDS` 认的键（`agent.config_changed`）。

        打法用**目录 key**而不是 `#id`：agent 在 prompt 里看到的是名字，`playbook 34 → 37`
        对它没有意义。目录端口没注入 / 查不到时退回 id，至少还能看出「变了」。
        """
        ids = {
            playbook_id
            for playbook_id in (
                agent.playbook_id,
                *agent.additional_playbook_ids,
            )
            if playbook_id is not None
        }
        keys: dict[int, str] = {}
        if ids and self.catalog is not None:
            keys = await self.catalog.playbook_keys(sorted(ids))

        def _name(playbook_id: int | None) -> str:
            if playbook_id is None:
                return ""
            return keys.get(playbook_id) or f"#{playbook_id}"

        mandate = agent.mandate
        return {
            "role": agent.role,
            "playbook": _name(agent.playbook_id),
            "additional_playbooks": [_name(pid) for pid in agent.additional_playbook_ids],
            "mandate.max_position_pct": mandate.max_position_pct,
            "mandate.max_gross_pct": mandate.max_gross_pct,
            "mandate.max_daily_loss_pct": mandate.max_daily_loss_pct,
            "mandate.max_trades_per_day": mandate.max_trades_per_day,
            "autoexec_enabled": agent.autoexec_enabled,
            "auto_level": str(agent.auto_level),
            "owner_user_id": agent.owner_user_id,
            "capabilities": agent.capabilities_override,
        }

    async def _check_account_playbooks(
        self,
        agent_id: UUID,
        *,
        main: int | None,
        additional: list[int] | None,
    ) -> None:
        """逐户校验本次写入的打法落在**目标账户**的白名单内（item 275-S4 / D3）。

        只校验**这次请求实际写入**的 id：没改主打法时不去复核存量主打法，免得账户
        白名单一收紧就把「只想加一条附加」的旧 agent 全部卡死。

        「目标账户」= 该 agent 全部活跃绑定里**跟随 agent 主打法**的那些
        （`playbook_id is None`）：账户自己设了主打法的，账户打法优先（D2），
        agent 主打法对它不生效，不该拿它的白名单去拒。只取默认户会在多户下
        误放/误拒——这正是 D3 修的洞。一条活跃绑定都没有 / 没注入账户端口 → 跳过
        （老数据与旧调用口径不变）。
        """
        if self.account_rules is None or self.catalog is None:
            return
        requested: list[int] = []
        if main is not None:
            requested.append(main)
        if additional:
            requested.extend(int(pid) for pid in additional)
        requested = list(dict.fromkeys(requested))
        if not requested:
            return
        targets = [
            snapshot
            for snapshot in await self.account_rules.bound_account_rules(agent_id)
            if snapshot.playbook_id is None
        ]
        if not targets:
            return
        keys = await self.catalog.playbook_keys(requested)
        for snapshot in targets:
            allowed = list(snapshot.allowed_playbooks)
            if not allowed:
                continue  # 空数组 = 不限
            for playbook_id in requested:
                key = keys.get(playbook_id)
                if key is None:
                    continue
                if key not in allowed:
                    raise Forbidden(
                        f"打法 {key} 不在账户 {snapshot.account_id} 的白名单内"
                        f"（允许：{'、'.join(allowed)}）；该账户跟随 agent 主打法，"
                        f"请把 {key} 加入该账户白名单，或给该账户单独设一个白名单内的打法",
                        code="risk.mandate.playbook",
                        detail={
                            "account_id": str(snapshot.account_id),
                            "playbook": key,
                            "playbook_id": playbook_id,
                            "allowed_playbooks": allowed,
                        },
                    )

    async def _normalize_additional(
        self,
        agent: Agent,
        *,
        requested: list[int],
        main: int | None,
        viewer_user_id: UUID | None,
        viewer_is_admin: bool,
        warnings: list[str],
    ) -> list[int]:
        """去重 → 剔除主 → 可见性 403 → 角色越界 warning。顺序固定，报错信息可预期。"""
        seen: set[int] = set()
        cleaned: list[int] = []
        for raw in requested:
            try:
                playbook_id = int(raw)
            except (TypeError, ValueError) as exc:
                raise InvalidArgument(
                    "additional_playbook_ids 必须是打法 id 数组",
                    code="agent.playbook_invalid",
                ) from exc
            if playbook_id <= 0:
                raise InvalidArgument(
                    "additional_playbook_ids 必须是正整数",
                    code="agent.playbook_invalid",
                )
            if playbook_id in seen:
                continue
            seen.add(playbook_id)
            cleaned.append(playbook_id)
        if main is not None and main in cleaned:
            cleaned.remove(main)
            warnings.append(f"主打法 {main} 不能同时作为附加打法，已从附加列表移除")
        if not cleaned or self.catalog is None:
            return cleaned
        visible = await self.catalog.visible_playbooks(
            cleaned,
            viewer_user_id=viewer_user_id,
            viewer_is_admin=viewer_is_admin,
        )
        hidden = [playbook_id for playbook_id in cleaned if playbook_id not in visible]
        if hidden:
            raise Forbidden(
                "附加打法不存在或对你不可见",
                code="strategy.playbook_not_visible",
                detail={"playbook_ids": hidden},
            )
        allowed = await self.catalog.allowed_playbooks(agent.role)
        if allowed:
            for playbook_id in cleaned:
                key = visible[playbook_id].key
                if key not in allowed:
                    warnings.append(
                        f"打法 {key} 不在角色「{agent.role}」的 allowed_playbooks 里，仅作参考绑定"
                    )
        if main is None:
            warnings.append("没有指定主打法：附加打法不参与 prompt 拼装与风控")
        return cleaned


@dataclass(slots=True)
class SetAgentStatus:
    """owner 启停用：只允许 `active ↔ paused`（`docs/my-agent.md` §7）。

    - `disabled` 是删除（`DELETE /my/agents/{id}`）的终态，用户端不能经这里进入：
      进入 disabled 会吊销凭据、清 engine，那是不可逆的「删」，不是「停」。
      **已经是 disabled 的 agent 也不能经这里离开终态**（与管理员通道
      `agent/application/admin_agent_ops.py::UpdateAgentStatus` 同一个错误码
      `agent.status_terminal`）——否则停用只挡到 owner 想起来点「恢复」为止，
      同一把旧 key 立刻复活，与 `docs/my-agent.md` §7「停用不可逆」矛盾。
    - `paused` 的语义是**不再被唤醒**：认领/推送两侧按 `agent.status` 过滤
      （`shared/events/api/routes.py`），已进队列的事件不丢，恢复后照常补送。
    - 账号、记忆、笔记、计划、历史、比赛报名都不动——暂停的是「醒来的权利」。
    """

    repo: IdentityRepositoryPort

    async def execute(
        self, *, agent_id: UUID, status: AgentStatus | str, now: datetime | None = None
    ) -> Agent:
        target = status if isinstance(status, AgentStatus) else AgentStatus(str(status))
        if target == AgentStatus.DISABLED:
            raise InvalidArgument(
                "停用不是删除：要彻底停用请走删除接口，这里只能暂停/恢复唤醒",
                detail={"status": target.value},
            )
        now = now or now_utc()
        # 锁行后再判现状：并发下「管理员停用」与「owner 恢复」不能各自基于旧快照
        # 改写对方的结果（PR #344 复评 P3）。锁在 commit 时释放。
        agent = await self.repo.get_agent_for_update(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        if agent.status == AgentStatus.DISABLED:
            raise Conflict(
                "agent 已停用（终态），不能改回任何状态；要恢复请重新接入",
                code="agent.status_terminal",
                detail={"status": agent.status.value},
            )
        if agent.status == target:
            return agent  # 幂等：重复点「暂停」不重复记账
        previous = agent.status
        updated = await self.repo.set_agent_status(agent_id, target.value)
        # 派发（不是 append）：恢复唤醒的那一次必须真的叫醒它，否则 agent 不知道自己
        # 已经被恢复；暂停时事件同样入队，`/wakes/claim` 按 status 扣着，恢复后补送。
        await self.repo.emit(
            NewEvent(
                type="agent.status_changed",
                subject_type="agent",
                subject_id=str(agent_id),
                payload={
                    "agent_id": agent_id,
                    "from": previous.value,
                    "to": target.value,
                    "target_agent_id": agent_id,
                },
                dedupe_key=f"agent.status_changed:{agent_id}:{now.isoformat()}",
                origin=_actor_origin(agent),
                as_of=now,
            )
        )
        await self.repo.commit()
        return updated or agent


@dataclass(slots=True)
class UnbindEngine:
    """解绑执行端：吊销全部凭据 + 清 engine，记忆/笔记/计划全保留。"""

    repo: IdentityRepositoryPort

    async def execute(
        self, *, agent_id: UUID, reason: str = "owner_unbind", now: datetime | None = None
    ) -> tuple[Agent, int]:
        now = now or now_utc()
        # 锁序约定：先 agent 行、再 apikey 行（与 DeleteAgent / IssueApiKey 一致）。
        # 反序（先 get_agent + revoke、再 set_agent_engine 去锁 agent）会与 DeleteAgent
        # 形成 ABBA：解绑持有 apikey 行等 agent，删除持有 agent 行等 apikey →
        # PostgreSQL `deadlock detected`，被中止的是删除侧的 revoke。
        agent = await self.repo.get_agent_for_update(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        revoked = 0
        for key in await self.repo.list_api_keys(agent.principal_id):
            if key.status == ApiKeyStatus.ACTIVE:
                await self.repo.revoke_api_key(key.id, now)
                revoked += 1
        previous_engine = agent.engine.value if agent.engine is not None else None
        updated = await self.repo.set_agent_engine(agent_id, None, None)
        await self.repo.emit(
            NewEvent(
                type="agent.unbound",
                subject_type="agent",
                subject_id=str(agent_id),
                payload={
                    "agent_id": agent_id,
                    "engine": previous_engine,
                    "reason": reason,
                    "target_agent_id": agent_id,
                },
                dedupe_key=f"agent.unbound:{agent_id}:{now.isoformat()}",
                origin=_actor_origin(agent),
                as_of=now,
            )
        )
        await self.repo.commit()
        return updated or agent, revoked


@dataclass(frozen=True, slots=True)
class DeleteAgentResult:
    """删除结果：`mode` 告诉调用方走的是硬删还是软删，`purged` 记清掉多少行。"""

    agent: Agent
    mode: str  # "hard" | "soft"
    purged: dict[str, int]


@dataclass(slots=True)
class DeleteAgent:
    """删除 agent，按「有没有历史」分两条路。

    - **无历史**（`AgentPurgePort.inspect` 全零）→ **硬删**：清私有 role/playbook、
      清运行时行、物理删 `agent` 行，名字立刻可再用；
    - **有历史** → **软删**：`deleted_at` 置位、`status=disabled`，行为记录原样保留，
      名字由部分唯一索引 `uq_agent_name_active` 放出来，也能重建同名 agent。

    两条路都：吊销 apikey、解绑引擎、清运行时行（凭据/绑定/唤醒队列/会话）、
    派发 `agent.deleted`（事件流留痕 + 旁路钩子；listener 真正的下线信号是它下一次
    轮询拿到的 401，见 `agent/listener/daemon.py` `_drain`）。

    **在途资产拒绝删除**（item 151）：单独一个 agent 只要在它名下的账户上还有非零持仓
    或未完成委托，就直接 409 `agent.delete_blocked`，什么都不写。理由与券商销户一致——
    删掉绑定行之后账户失去操作者，持仓没人平、冻结资金没人解，事后只能靠人肉修库。

    顺序：先查在途（只读）→ 再吊销与解绑（写操作）→ inspect（此时不会新增历史行）
    → **先发 `agent.deleted`** → 按分流删除 → 清运行时行。分流的判定必须在**写之前**：
    inspect 之后如果先改 `status`，旧实现会把「有没有历史」和「是不是删过」混在一个
    字段里，分不清。

    **为什么事件要先发后清**（item 288 片2）：`PublishEvent` 靠 `wake_policy` 匹配订阅，
    而 `purge_runtime` 正是删 `wake_policy` / `wake_queue` 的那一步——放在清之后派发，
    订阅已经没了，事件只会落库、匹配不到任何人；放在硬删（`purge_owned` /
    `hard_delete`）之后，旁路钩子拿到的是「agent 行已经不在了」（站内信按
    `agent_contact(agent_id)` 取 owner），只能跳过。所以顺序是先派发、再删。

    但这**只**保证「派发那一刻订阅还在」：同一事务里 `purge_runtime` 随后就会把刚进
    `wake_queue` 的行删掉，所以 `agent.deleted` 不会成为 listener 的唤醒项。listener 真正
    的下线信号是下一次轮询 `/wakes/*` 的 401（`app/agent/listener/daemon.py` 的
    `_retire`），`agent.deleted` 是事件流里的留痕与旁路钩子的输入，不是投递通道。

    `audit_log` / `event` 一律不动——删除之后仍要能追溯谁在什么时候做了什么。

    幂等靠 `deleted_at`：已经软删的再删直接返回，不再吊销/发事件/清行。
    管理员手动停用（`status=disabled` 但 `deleted_at IS NULL`）不算删过，仍可删除。
    """

    repo: IdentityRepositoryPort
    purge: AgentPurgePort

    async def execute(self, *, agent_id: UUID, now: datetime | None = None) -> DeleteAgentResult:
        now = now or now_utc()
        # 从第一句就读锁：删除、兑换、owner 发 key 三条路径都先锁 agent 行，保证
        # 「删除吊销凭据」与本事务内的后续写入之间没有并发兑换插进来。
        agent = await self.repo.get_agent_for_update(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", detail={"agent_id": agent_id})
        if agent.deleted_at is not None:
            # 幂等：软删过就不再动任何东西（历史行也得原样留着）
            return DeleteAgentResult(agent=agent, mode="soft", purged={})
        exposure = await self.purge.open_exposure(agent_id, agent.principal_id)
        if exposure.blocked:
            raise Conflict(
                "该 agent 还有持仓或在途委托，先平仓撤单再删除",
                code="agent.delete_blocked",
                detail={"agent_id": agent_id, **exposure.to_payload()},
            )
        for key in await self.repo.list_api_keys(agent.principal_id):
            if key.status == ApiKeyStatus.ACTIVE:
                await self.repo.revoke_api_key(key.id, now)
        # 软删是终态：未兑换的配对码一并作废，否则旧码能把删掉的 agent 换回可用 apikey。
        await self.repo.invalidate_pairing_codes(agent_id, now)
        await self.repo.set_agent_engine(agent_id, None, None)

        report = await self.purge.inspect(agent_id)
        mode = "soft" if report.has_history else "hard"
        # 先发后清：`purge_runtime` 会删 `wake_policy`（订阅）与 `wake_queue`，硬删还会
        # 删掉 agent 行；放在它们之后派发就匹配不到订阅、旁路钩子也查不到 agent 行。
        await self.repo.emit(
            NewEvent(
                type="agent.deleted",
                subject_type="agent",
                subject_id=str(agent_id),
                payload={
                    "agent_id": agent_id,
                    "name": agent.name,
                    "engine": agent.engine.value if agent.engine is not None else None,
                    "target_agent_id": agent_id,
                    "mode": mode,
                },
                dedupe_key=f"agent.deleted:{agent_id}",
                origin=_actor_origin(agent),
                as_of=now,
            )
        )
        if mode == "soft":
            updated = await self.repo.mark_agent_deleted(agent_id, now)
        else:
            await self.purge.purge_owned(agent_id)
            await self.purge.hard_delete(agent_id)
            # agent 行已物理删除，返回的内存对象要反映终态（响应里不显示「活跃」）
            updated = replace(agent, status=AgentStatus.DISABLED, deleted_at=now)

        # `apikey` 没有 agent_id（挂在 principal 上），principal_id 必须在硬删之前取好
        purged = {"runtime": await self.purge.purge_runtime(agent_id, agent.principal_id)}
        # 与删除同一个事务：失败一起回滚，不留「agent 已删但订阅还在」的中间态
        await self.repo.commit()
        return DeleteAgentResult(agent=updated or agent, mode=mode, purged=purged)


@dataclass(slots=True)
class SessionAccess:
    """唤醒来源 → 权限（owner 指令 full，平台事件 held）。"""

    @staticmethod
    def for_origin(origin: str) -> AccessLevel:
        return AccessLevel.FULL if origin == "owner" else AccessLevel.HELD


def _to_decimal(value: float | str) -> Decimal:
    return Decimal(str(value))


__all__ = [
    "APIKEY_PREFIX",
    "AgentProfileUpdate",
    "Authenticate",
    "CreateAgent",
    "DeleteAgent",
    "DeleteAgentResult",
    "ExchangePairingCode",
    "IssueApiKey",
    "IssuePairingCode",
    "RevokeApiKey",
    "SessionAccess",
    "UnbindEngine",
    "UpdateAgentProfile",
    "hash_secret",
    "new_secret",
]
