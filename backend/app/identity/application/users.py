"""用户侧身份：注册 / 登录 / JWT（与 agent 的 apikey 双路并行）。

分工：
- **用户**用账号密码换 JWT，访问前端与 `/api/v1/my/*`；
- **agent** 用 `sk-xxx` apikey，接 MCP；两条路互不替代，权限也不混用。

铁律延续：身份只来自绑定（token → principal），权限每次从库读（token 里不放权限）。
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NoReturn
from uuid import UUID, uuid4

from app.identity.application.agents import (
    SetAgentStatus,
    raise_agent_access_blocked,
)
from app.identity.application.auth_guard import rate_limited_error
from app.identity.application.user_sessions import IssuedSession, issue_session
from app.identity.domain.models import Agent, AgentStatus, PrincipalKind, UserAccount
from app.identity.domain.password import hash_password, verify_password_constant_work
from app.identity.domain.ports import IdentityRepositoryPort
from app.identity.domain.registration import (
    REGISTRATION_FAILED_CODE,
    REGISTRATION_FAILED_MESSAGE,
    DuplicateUserAccountError,
)
from app.identity.domain.session import UserSessionPort
from app.identity.domain.throttle import (
    AuthThrottlePort,
    LoginThrottlePolicy,
    opaque_ip,
    seconds_until,
    user_login_ip_key,
    user_login_username_key,
)
from app.shared.kernel.errors import (
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
)
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, attach_pagination, clamp
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_utc, to_beijing_iso

logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD_LEN = 8

LOGIN_RATE_LIMITED_MESSAGE = "登录尝试过于频繁，请稍后再试"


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


def token_version_matches(payload: dict[str, Any], user: UserAccount) -> bool:
    """JWT 的 `ver` 必须等于账号当前的 `token_version`（`docs/security.md` §一）。

    - 缺 `ver`（加列前签发的旧 token）按 0：账号没改过口令时继续有效；
    - 改口令 / 管理员重置把版本 +1 后，任何旧 token（含缺 `ver` 的）立即失效；
    - `ver` 不是整数按不匹配处理（不把畸形声明当 0）。
    """
    raw = payload.get("ver", 0)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return False
    return raw == user.token_version


@dataclass(slots=True)
class RegisterUser:
    repo: IdentityRepositoryPort
    #: 配置了邀请码时自助注册必须带匹配的 `invite_code`（空 = 不要求）。
    #: 管理端代开账号（`CreateUser`）不传邀请码，按管理员授权直接开户。
    required_invite_code: str = ""

    async def execute(
        self,
        *,
        username: str,
        password: str,
        display_name: str = "",
        invite_code: str | None = None,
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
        if not self._invite_ok(invite_code):
            raise Conflict(REGISTRATION_FAILED_MESSAGE, code=REGISTRATION_FAILED_CODE)
        if await self.repo.get_user_by_username(username) is not None:
            # 不写用户名、不说「已被占用」：与邀请码错同一响应，关闭用户名枚举（VULN-05）
            raise Conflict(REGISTRATION_FAILED_MESSAGE, code=REGISTRATION_FAILED_CODE)
        principal = await self.repo.create_principal(
            kind=PrincipalKind.USER.value, display_name=display_name or username
        )
        try:
            user = await self.repo.create_user_account(
                principal_id=principal.id,
                username=username,
                # 240k 轮 PBKDF2 是 CPU 密集操作：放到线程池，避免注册洪水卡住事件循环
                password_hash=await asyncio.to_thread(hash_password, password),
                display_name=display_name or username,
            )
        except DuplicateUserAccountError:
            # 检查存在性与插入之间有并发窗口；repository 已回滚（principal 不留孤儿），
            # 这里映射成与串行重名完全相同的 409。
            raise Conflict(
                REGISTRATION_FAILED_MESSAGE, code=REGISTRATION_FAILED_CODE
            ) from None
        await self.repo.commit()
        return user

    def _invite_ok(self, provided: str | None) -> bool:
        expected = self.required_invite_code.strip()
        if not expected:
            return True
        raw = (provided or "").strip()
        return hmac.compare_digest(raw.encode("utf-8"), expected.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class LoginOutcome:
    """一次成功登录的产物。

    `session` 为 None 仅出现在未接会话仓储的旧构造路径（单测 Fake）；
    生产路由必定传入 `sessions`，新签的都是带 `jti` 的短效 access + refresh。
    """

    token: str
    expires_at: datetime
    user: UserAccount
    session: IssuedSession | None = None


@dataclass(slots=True)
class LoginUser:
    """账号密码 → JWT。失败一律同一句话，不泄露「用户名是否存在」。

    会话撤销片（item 224）起，传了 `sessions` 就在**同一事务**里签发
    短效 access（`typ=access` + `jti`，`USER_ACCESS_TTL_MINUTES`）+ 一次性
    refresh（`USER_REFRESH_TTL_DAYS`，库里只存 HMAC），登录成功即一个刷新族；
    口令校验、节流与 `touch_user_login` 的顺序纪律不变，会话行与它们一起提交。

    已停用账号即使口令正确也返回与未知用户/错口令完全一致的 403
    `auth.bad_credentials`（评审 B 路线 BF2：停用原因只进服务端日志，
    不在登录响应里区分「账号存在且被停用」）；`load_user` 对已登录会话
    仍报 `auth.user_disabled`——那是持有效 JWT 的用户通道语义，不是枚举面。

    防爆破（VULN-05）：按用户名与来源 IP 两维记失败并临时锁定；锁定期内即便口令
    正确也拒绝（429 `auth.rate_limited` + `Retry-After`）；成功登录清零用户名计数。
    `throttle` 必须与 `repo` 共用同一事务 session——失败计数先 `commit()` 再抛错，
    否则外层 `session_scope` 回滚会把计数吞掉。

    IP 维度在跑恒成本口令校验**之前**先查锁：同一来源窗口内失败满额后，后续请求
    直接 429，不再消耗 PBKDF2/scrypt CPU；恒成本校验本身放线程池，不阻塞事件循环。
    """

    repo: IdentityRepositoryPort
    jwt_secret: str
    ttl_hours: int
    throttle: AuthThrottlePort
    policy: LoginThrottlePolicy
    #: IP key 的 HMAC 密钥（留空 = 不配密钥的纯 hash，仅测试/本地兜底）。
    #: 生产由 `AUTH_THROTTLE_IP_HASH_SECRET` 或 `USER_JWT_SECRET` 兜底，库里不落明文 IP。
    ip_hash_secret: str = ""
    #: 会话仓储（item 224）：给了就走「access+refresh」新形态；None 仅兼容单测 Fake。
    sessions: UserSessionPort | None = None
    access_ttl_minutes: float = 15.0
    refresh_ttl_days: float = 30.0
    #: 设备标记（登录路由从 `User-Agent` 截断填入）；仅展示/取证，不做判定。
    device_label: str = ""

    async def execute(
        self,
        *,
        username: str,
        password: str,
        ip: str | None = None,
        now: datetime | None = None,
    ) -> LoginOutcome:
        now = now or now_utc()
        normalized = username.strip().lower()
        account_key = user_login_username_key(normalized)
        ip_key = (
            user_login_ip_key(opaque_ip(ip, secret=self.ip_hash_secret))
            if ip
            else None
        )

        # IP 维度先于 hash：已锁定的来源不再消耗恒成本校验 CPU。
        await self._ensure_unlocked(account_key, now=now)
        if ip_key is not None:
            await self._ensure_unlocked(ip_key, now=now)

        user = await self.repo.get_user_by_username(normalized)
        stored = await self._hash_of(user) if user is not None else None
        # 不存在的用户也跑一次同成本 pbkdf2：防「存在账号慢 / 不存在快」的时序枚举。
        # 240k 轮是 CPU 密集操作，放线程池，避免随机用户名洪水串行卡住事件循环。
        password_ok = await asyncio.to_thread(
            verify_password_constant_work, password, stored
        )
        if user is None or not password_ok:
            await self._record_failure(account_key, ip_key, now=now)
        if not user.active:
            # 停用账号只有「掌握正确口令」才能走到这里（口令错误在上一行已经按
            # bad_credentials 抛出），但对外仍不区分：登录面统一 403
            # `auth.bad_credentials`，停用原因只进结构化日志——用户登录失败不写
            # audit_log（`docs/security.md`「审计范围取舍」：匿名可触发，防放大），
            # 不把 VULN-05 收敛掉的枚举通道重新打开。
            logger.warning(
                "login.refused reason=user_disabled uid=%s", user.id
            )
            raise Forbidden("用户名或口令不对", code="auth.bad_credentials")
        # 并发下本次校验期间可能被别的失败请求锁上：签发前再确认一次
        await self._ensure_unlocked(account_key, now=now)
        if ip_key is not None:
            await self._ensure_unlocked(ip_key, now=now)
        session: IssuedSession | None = None
        if self.sessions is None:
            token, expires_at = encode_token(
                subject=user.principal_id,
                # `ver` = 账号当前 token_version：改口令/重置会把它 +1，旧 token 随即失效。
                claims={"uid": str(user.id), "name": user.username, "ver": user.token_version},
                secret=self.jwt_secret,
                ttl_hours=self.ttl_hours,
            )
        else:
            session = await issue_session(
                self.sessions,
                jwt_secret=self.jwt_secret,
                access_ttl_minutes=self.access_ttl_minutes,
                refresh_ttl_days=self.refresh_ttl_days,
                user_id=user.id,
                principal_id=user.principal_id,
                username=user.username,
                token_version=user.token_version,
                family_id=uuid4(),
                device_label=self.device_label,
                ip_token=opaque_ip(ip, secret=self.ip_hash_secret) if ip else None,
                now=now,
            )
            token, expires_at = session.access_token, session.access_expires_at
        await self.repo.touch_user_login(user.id, at=now)
        await self.throttle.clear(account_key)
        await self.repo.commit()
        return LoginOutcome(token=token, expires_at=expires_at, user=user, session=session)

    async def _ensure_unlocked(self, key: str, *, now: datetime) -> None:
        locked_until = await self.throttle.locked_until(key, now=now)
        if locked_until is not None:
            raise rate_limited_error(
                LOGIN_RATE_LIMITED_MESSAGE, seconds_until(locked_until, now)
            )

    async def _record_failure(
        self, account_key: str, ip_key: str | None, *, now: datetime
    ) -> NoReturn:
        account_outcome = await self.throttle.record_failure(
            account_key, policy=self.policy.account, now=now
        )
        if not account_outcome.counted and account_outcome.locked_until is not None:
            await self.repo.commit()
            raise rate_limited_error(
                LOGIN_RATE_LIMITED_MESSAGE,
                seconds_until(account_outcome.locked_until, now),
            )
        ip_outcome = None
        if ip_key is not None:
            ip_outcome = await self.throttle.record_failure(
                ip_key, policy=self.policy.ip, now=now
            )
        # 失败计数必须落库：随后抛错会让调用方事务回滚
        await self.repo.commit()
        if (
            ip_outcome is not None
            and not ip_outcome.counted
            and ip_outcome.locked_until is not None
        ):
            raise rate_limited_error(
                LOGIN_RATE_LIMITED_MESSAGE,
                seconds_until(ip_outcome.locked_until, now),
            )
        raise Forbidden("用户名或口令不对", code="auth.bad_credentials")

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


def pick_owned_agent(
    agents: list[Agent],
    wanted: UUID | str | None,
    *,
    allow_blocked: bool = False,
) -> Agent:
    """在「我的 agent」里选一个：带了 id 就必须是自己的，没带就按 active > paused 取第一个。

    选不到一律 403/404，不泄露他人 agent 是否存在。默认身份**绝不**是 disabled/软删：
    只剩这两类时报明确的 403 `agent.disabled` / `agent.deleted`，而不是把不可用的
    agent 当成默认操作身份。

    **默认拒绝已停用/软删的 agent**（403 `agent.disabled` / `agent.deleted`，见
    `raise_agent_access_blocked`）：用户 JWT + `X-Arena-Agent` 是写路径的第二条身份
    通道，选完不做可用性检查的话，停用只挡住了 apikey，JWT 仍能读写与下单
    （PR #344 评审 F2）。`allow_blocked=True` 只给只读历史入口
    （`require_read_agent`，`include_deleted=True`）——看已删 agent 的聊天历史是
    产品口径，不能把它和「能不能操作」混成一个开关。
    """
    if not agents:
        raise NotFound("账号下还没有 agent，先建一个", code="agent.none")
    if wanted in (None, ""):
        # 默认身份只在「能工作」的 agent 里挑：active > paused。disabled / 软删绝不
        # 作为默认（`paused` 只停唤醒，凭据与工具仍可用；`disabled` 是终态）。
        selected = next(
            (a for a in agents if a.status is AgentStatus.ACTIVE), None
        ) or next((a for a in agents if a.status is AgentStatus.PAUSED), None)
        if selected is None:
            # 名下只剩 disabled / 软删：给出明确阻断码，不把 disabled 当默认身份。
            selected = agents[0]
            if not allow_blocked:
                raise_agent_access_blocked(selected)  # 必命中（没有 active/paused）
            return selected
    else:
        try:
            agent_id = UUID(str(wanted))
        except (TypeError, ValueError) as exc:
            raise InvalidArgument("agent_id 必须是 UUID", code="agent.bad_id") from exc
        found = next((a for a in agents if a.id == agent_id), None)
        if found is None:
            raise NotFound("agent 不存在", code="agent.not_owned")
        selected = found
    if not allow_blocked:
        raise_agent_access_blocked(selected)
    return selected


async def load_user(repo: IdentityRepositoryPort, principal_id: UUID) -> UserContext:
    user = await repo.get_user_by_principal(principal_id)
    if user is None:
        raise NotFound("用户不存在", code="user.not_found")
    if not user.active:
        raise Forbidden("账号已停用", code="auth.user_disabled")
    return UserContext(user=user, principal_id=user.principal_id)
