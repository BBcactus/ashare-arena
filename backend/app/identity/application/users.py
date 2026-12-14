"""用户侧身份：注册 / 登录 / JWT（与 agent 的 apikey 双路并行）。

分工：
- **用户**用账号密码换 JWT，访问前端与 `/api/v1/my/*`；
- **agent** 用 `sk-xxx` apikey，接 MCP；两条路互不替代，权限也不混用。

铁律延续：身份只来自绑定（token → principal），权限每次从库读（token 里不放权限）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.identity.application.agents import SetAgentStatus
from app.identity.domain.models import Agent, AgentStatus, PrincipalKind, UserAccount
from app.identity.domain.password import hash_password, verify_password
from app.identity.domain.ports import IdentityRepositoryPort
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, attach_pagination, clamp
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_utc, to_beijing_iso

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD_LEN = 8


@dataclass(frozen=True, slots=True)
class UserContext:
    """当前登录用户（从 JWT 解出后再回库确认一遍状态）。"""

    user: UserAccount
    principal_id: UUID

    @property
    def username(self) -> str:
        return self.user.username

    def to_payload(self) -> dict[str, object]:
        return self.user.to_payload()


@dataclass(slots=True)
class RegisterUser:
    repo: IdentityRepositoryPort

    async def execute(
        self, *, username: str, password: str, display_name: str = ""
    ) -> UserAccount:
        username = username.strip().lower()
        if not USERNAME_RE.match(username):
            raise InvalidArgument(
                "用户名只能是 3-32 位字母、数字、下划线、点或短横线", code="user.bad_username"
            )
        if len(password) < MIN_PASSWORD_LEN:
            raise InvalidArgument(
                f"口令至少 {MIN_PASSWORD_LEN} 位", code="user.weak_password"
            )
        if await self.repo.get_user_by_username(username) is not None:
            raise Conflict(f"用户名 {username} 已被占用", code="user.username_taken")
        principal = await self.repo.create_principal(
            kind=PrincipalKind.USER.value, display_name=display_name or username
        )
        user = await self.repo.create_user_account(
            principal_id=principal.id,
            username=username,
            password_hash=hash_password(password),
            display_name=display_name or username,
        )
        await self.repo.commit()
        return user


@dataclass(slots=True)
class LoginUser:
    """账号密码 → JWT。失败一律同一句话，不泄露「用户名是否存在」。"""

    repo: IdentityRepositoryPort
    jwt_secret: str
    ttl_hours: int

    async def execute(self, *, username: str, password: str) -> tuple[str, datetime, UserAccount]:
        user = await self.repo.get_user_by_username(username.strip().lower())
        if user is None or not verify_password(password, await self._hash_of(user)):
            raise Forbidden("用户名或口令不对", code="auth.bad_credentials")
        if not user.active:
            raise Forbidden("账号已停用", code="auth.user_disabled")
        token, expires_at = encode_token(
            subject=user.principal_id,
            claims={"uid": str(user.id), "name": user.username},
            secret=self.jwt_secret,
            ttl_hours=self.ttl_hours,
        )
        await self.repo.touch_user_login(user.id, at=now_utc())
        await self.repo.commit()
        return token, expires_at, user

    async def _hash_of(self, user: UserAccount) -> str:
        # 仓储只把哈希留在库里，不回表到值对象（避免口令哈希到处流传）
        stored = await self.repo.get_password_hash(user.id)
        return stored or ""


@dataclass(slots=True)
class ListMyAgents:
    repo: IdentityRepositoryPort

    async def execute(
        self, owner_user_id: UUID, *, include_deleted: bool = False
    ) -> list[Agent]:
        """默认排除软删；读历史等只读聚合显式传 `include_deleted=True`。"""
        return await self.repo.list_agents_by_owner(
            owner_user_id, include_deleted=include_deleted
        )


@dataclass(slots=True)
class ListMyAgentsPage:
    """「我的 agent」列表：归属过滤下推到 SQL，分页走全局内核（`fact.pagination`）。

    与 `ListMyAgents` 的区别只在这里——需要翻页 / 要总量时用它，别再在 Python 里切。
    """

    repo: IdentityRepositoryPort

    async def execute(
        self,
        owner_user_id: UUID,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        include_deleted: bool = False,
        status: str | None = None,
    ) -> ToolResult:
        safe_page, safe_size = clamp(page, page_size)
        agents, total = await self.repo.list_agents_by_owner_page(
            owner_user_id,
            offset=(safe_page - 1) * safe_size,
            limit=safe_size,
            include_deleted=include_deleted,
            status=status or None,
        )
        fact = attach_pagination(
            {"items": [agent_payload(agent) for agent in agents], "count": total},
            key="items",
            page=safe_page,
            page_size=safe_size,
            total=total,
        )
        return ok(fact, evidence="identity.agent (owner_user_id 过滤)", as_of=now_utc())


@dataclass(slots=True)
class GetMyAgent:
    """取「我的」某个 agent；不是自己的 id 一律 404（不泄露存在性）。"""

    repo: IdentityRepositoryPort

    async def execute(
        self, owner_user_id: UUID, agent_id: UUID, *, include_deleted: bool = False
    ) -> Agent:
        agent = await self.repo.get_agent_by_owner(
            owner_user_id, agent_id, include_deleted=include_deleted
        )
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_owned")
        return agent


@dataclass(slots=True)
class SetMyAgentStatus:
    """暂停 / 恢复唤醒：先把归属钉死（别人的 agent 一律 404），再交给状态用例。

    归属校验和写操作放进同一个用例，是因为「路由里先查归属、再按 id 写」这种拆两步的写法
    很容易被后来者改成只查不校验；这里没有能绕过 owner 的入口。
    """

    repo: IdentityRepositoryPort

    async def execute(
        self, owner_user_id: UUID, agent_id: UUID, status: AgentStatus | str
    ) -> Agent:
        agent = await self.repo.get_agent_by_owner(owner_user_id, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_owned")
        return await SetAgentStatus(self.repo).execute(
            agent_id=agent.id, status=status
        )


def agent_payload(agent: Agent) -> dict[str, object]:
    """「我的 agent」读接口的统一序列化（列表 / 详情共用，字段只此一份）。"""
    return {
        "agent_id": agent.id,
        "principal_id": agent.principal_id,
        "name": agent.name,
        "role": agent.role,
        "playbook_id": agent.playbook_id,
        # 附加打法（item 122）：只有主参与 prompt / 风控；老客户端可忽略这个键。
        "additional_playbook_ids": list(agent.additional_playbook_ids),
        "status": agent.status.value,
        "auto_level": agent.auto_level.value,
        "autoexec_enabled": agent.autoexec_enabled,
        "engine": agent.engine.value if agent.engine is not None else None,
        "engine_bound_at": (
            to_beijing_iso(agent.engine_bound_at)
        ),
        "owner_user_id": agent.owner_user_id,
        "created_at": to_beijing_iso(agent.created_at),
        "deleted_at": to_beijing_iso(agent.deleted_at),
        "mandate": {
            "max_position_pct": float(agent.mandate.max_position_pct),
            "max_gross_pct": float(agent.mandate.max_gross_pct),
            "max_daily_loss_pct": float(agent.mandate.max_daily_loss_pct),
            "max_trades_per_day": agent.mandate.max_trades_per_day,
        },
    }


def pick_owned_agent(agents: list[Agent], wanted: UUID | str | None) -> Agent:
    """在「我的 agent」里选一个：带了 id 就必须是自己的，没带就按 active 优先取第一个。

    选不到一律 403/404，不泄露他人 agent 是否存在。
    """
    if not agents:
        raise NotFound("账号下还没有 agent，先建一个", code="agent.none")
    if wanted in (None, ""):
        active = [a for a in agents if a.tradable]
        return (active or agents)[0]
    try:
        agent_id = UUID(str(wanted))
    except (TypeError, ValueError) as exc:
        raise InvalidArgument("agent_id 必须是 UUID", code="agent.bad_id") from exc
    for agent in agents:
        if agent.id == agent_id:
            return agent
    raise NotFound("agent 不存在", code="agent.not_owned")


async def load_user(repo: IdentityRepositoryPort, principal_id: UUID) -> UserContext:
    user = await repo.get_user_by_principal(principal_id)
    if user is None:
        raise NotFound("用户不存在", code="user.not_found")
    if not user.active:
        raise Forbidden("账号已停用", code="auth.user_disabled")
    return UserContext(user=user, principal_id=user.principal_id)
