"""管理后台的用户管理用例（`docs/admin-console.md` §3 用户侧账号）。

与 `users.py` 的分工：那边是用户自己注册/登录，这边是管理员代管
（列表、创建、重置口令、启停用）。判断标准只有一条：
**管理员能看到口令的唯一时刻是重置的那一次响应**，之后库里只有哈希。

停用（`status=disabled`）是软删：登录、已登录请求、agent 唤醒都会被拒，
但历史、账户、比赛报名都保留。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.identity.application.users import MIN_PASSWORD_LEN, RegisterUser
from app.identity.domain.models import UserAccount
from app.identity.domain.password import hash_password
from app.identity.domain.ports import IdentityRepositoryPort
from app.identity.domain.session import SessionRevokeReason, UserSessionPort
from app.identity.domain.throttle import AuthThrottlePort, user_login_username_key
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc

USER_STATUSES = ("active", "disabled")

# 去掉容易看错的 0/o/1/l/i，临时口令是要人手动抄的
_TEMP_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_TEMP_LENGTH = 12


def generate_temporary_password(length: int = _TEMP_LENGTH) -> str:
    return "".join(secrets.choice(_TEMP_ALPHABET) for _ in range(length))


@dataclass(frozen=True, slots=True)
class PasswordReset:
    user: UserAccount
    password: str
    generated: bool
    agent_credentials_revoked: bool = True


@dataclass(slots=True)
class ListUsers:
    repo: IdentityRepositoryPort

    async def execute(self) -> list[UserAccount]:
        return await self.repo.list_user_accounts()


@dataclass(slots=True)
class CreateUser:
    """管理员代开账号：校验规则与用户自助注册完全一致，不另立一套。"""

    repo: IdentityRepositoryPort

    async def execute(
        self, *, username: str, password: str, display_name: str = ""
    ) -> UserAccount:
        return await RegisterUser(self.repo).execute(
            username=username, password=password, display_name=display_name
        )


@dataclass(slots=True)
class ResetUserPassword:
    repo: IdentityRepositoryPort
    #: 会话撤销表（item 224）：给了就在**同一事务**里把该用户全部 `user_session`
    #: 行置终态（`password_reset`），与 `token_version` 自增一起提交——两道机制
    #: 对「改口令踢会话」的行为必须一致，不允许出现「水位推了、撤销表还是活的」。
    #: 不传（单测 Fake）时仅靠水位，行为同改前。
    sessions: UserSessionPort | None = None

    async def execute(
        self,
        user_id: UUID,
        *,
        password: str | None = None,
        revoke_agent_credentials: bool = True,
    ) -> PasswordReset:
        user = await self.repo.get_user_by_id(user_id)
        if user is None:
            raise NotFound("用户不存在", code="user.not_found")
        generated = password is None or password == ""
        plain = generate_temporary_password() if generated else password
        assert plain is not None
        if len(plain) < MIN_PASSWORD_LEN:
            raise InvalidArgument(
                f"口令至少 {MIN_PASSWORD_LEN} 位", code="user.weak_password"
            )
        await self.repo.update_user_password(user.id, password_hash=hash_password(plain))
        # 改口令总是踢掉用户会话：token_version +1（与密码更新同一事务），旧 JWT / SSE 立即失效。
        await self.repo.bump_user_token_version(user.id)
        if self.sessions is not None:
            await self.sessions.revoke_all_for_user(
                user.id, reason=SessionRevokeReason.PASSWORD_RESET, now=now_utc()
            )
        if revoke_agent_credentials:
            # 默认全量轮换：该用户名下所有 apikey 与未兑换配对码一并失效。
            # 显式保留时只动 token_version，agent 凭据继续可用。
            await self.repo.bump_user_credential_version(user.id)
        # 不在这里 commit：提交点归调用方（路由），它要先写 `admin.user.reset_password`
        # 审计再一起提交。用例内部提交过 = 撤销与审计落在两个事务，审计写失败时口令已改、
        # 会话已撤而账上没有记录，正是 `docs/security.md` §一那句承诺要排除的形态。
        return PasswordReset(
            user=user,
            password=plain,
            generated=generated,
            agent_credentials_revoked=revoke_agent_credentials,
        )


@dataclass(slots=True)
class SetUserStatus:
    repo: IdentityRepositoryPort
    #: 同 `ResetUserPassword.sessions`：停用（`disabled`）时在**同一事务**撤销该用户
    #: 全部会话行（`admin_disabled`）。启用不会复活已撤销的会话——重新登录即可。
    sessions: UserSessionPort | None = None

    async def execute(self, user_id: UUID, *, status: str) -> UserAccount:
        status = status.strip().lower()
        if status not in USER_STATUSES:
            raise InvalidArgument(
                f"状态只能是 {'/'.join(USER_STATUSES)}", code="user.bad_status"
            )
        user = await self.repo.update_user_status(user_id, status=status)
        if user is None:
            raise NotFound("用户不存在", code="user.not_found")
        if status == "disabled" and self.sessions is not None:
            await self.sessions.revoke_all_for_user(
                user.id, reason=SessionRevokeReason.ADMIN_DISABLED, now=now_utc()
            )
        # 提交点同 `ResetUserPassword`：归调用方，与 `admin.user.update` 审计同一个事务。
        return user


@dataclass(slots=True)
class UnlockUser:
    """管理员解除用户登录锁定（评审 P2-5：账号维度锁定的 DoS 恢复路径）。

    只清 `user-login:username:<name>`；来源 IP 维度的锁属于攻击者 IP，随窗口
    自然到期（合法用户自己的 IP 通常没有失败记录）。写 `admin.user.unlock` 审计。
    """

    repo: IdentityRepositoryPort
    throttle: AuthThrottlePort

    async def execute(self, user_id: UUID) -> UserAccount:
        user = await self.repo.get_user_by_id(user_id)
        if user is None:
            raise NotFound("用户不存在", code="user.not_found")
        await self.throttle.clear(user_login_username_key(user.username))
        await self.repo.commit()
        return user


@dataclass(slots=True)
class UpdateUserProfile:
    repo: IdentityRepositoryPort

    async def execute(self, user_id: UUID, *, display_name: str) -> UserAccount:
        name = display_name.strip()
        if not name:
            raise InvalidArgument("显示名不能为空", code="user.bad_display_name")
        if len(name) > 32:
            raise InvalidArgument("显示名最长 32 字", code="user.bad_display_name")
        user = await self.repo.update_user_display_name(user_id, display_name=name)
        if user is None:
            raise NotFound("用户不存在", code="user.not_found")
        await self.repo.commit()
        return user


@dataclass(frozen=True, slots=True)
class UserFootprint:
    """删号前必须看清的账：有成交 / 持仓 / 资金流水 / 比赛报名的用户不许真删。

    `oms_roll` 不算：它只是 T+1 结算的幂等标记，不是资金记录，跟着账户一起删。
    """

    agents: int = 0
    accounts: int = 0
    orders: int = 0
    trades: int = 0
    positions: int = 0
    ledger: int = 0
    entries: int = 0

    @property
    def deletable(self) -> bool:
        return (
            self.trades == 0
            and self.positions == 0
            and self.ledger == 0
            and self.entries == 0
        )

    def blockers(self) -> list[str]:
        reasons = []
        if self.trades:
            reasons.append(f"{self.trades} 笔成交")
        if self.positions:
            reasons.append(f"{self.positions} 个持仓")
        if self.ledger:
            reasons.append(f"{self.ledger} 条资金流水")
        if self.entries:
            reasons.append(f"{self.entries} 条比赛报名")
        return reasons


class UserPurgePort(Protocol):
    """跨域清库：identity 不反向依赖 agent / trading，由基础设施侧实现。"""

    async def footprint(self, user_id: UUID, principal_id: UUID) -> UserFootprint: ...

    async def purge(self, user_id: UUID, principal_id: UUID) -> None: ...


@dataclass(slots=True)
class DeleteUser:
    """真删一个用户及其名下 agent / 账户 / 会话。

    有账务或比赛记录就拒绝（`Conflict`）——那些用户只能停用，否则排行、对账、
    审计都对不上。确认方式：调用方必须把用户名原样回传，防止手滑点错行。
    """

    repo: IdentityRepositoryPort
    purge: UserPurgePort

    async def execute(self, user_id: UUID, *, confirm_username: str) -> UserAccount:
        user = await self.repo.get_user_by_id(user_id)
        if user is None:
            raise NotFound("用户不存在", code="user.not_found")
        if confirm_username.strip() != user.username:
            raise InvalidArgument(
                "确认用户名不匹配", code="user.confirm_mismatch", detail={"username": user.username}
            )
        footprint = await self.purge.footprint(user.id, user.principal_id)
        if not footprint.deletable:
            raise Conflict(
                "该用户有账务或比赛记录，只能停用",
                code="user.has_history",
                detail={
                    "blockers": footprint.blockers(),
                    "trades": footprint.trades,
                    "positions": footprint.positions,
                    "ledger": footprint.ledger,
                    "entries": footprint.entries,
                },
            )
        await self.purge.purge(user.id, user.principal_id)
        await self.repo.commit()
        return user


__all__ = [
    "USER_STATUSES",
    "CreateUser",
    "DeleteUser",
    "ListUsers",
    "PasswordReset",
    "ResetUserPassword",
    "SetUserStatus",
    "UnlockUser",
    "UpdateUserProfile",
    "UserFootprint",
    "UserPurgePort",
    "generate_temporary_password",
]
