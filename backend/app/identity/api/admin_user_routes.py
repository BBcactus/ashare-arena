"""管理后台：用户账号管理（列表 / 代开 / 重置口令 / 启停用 / 删除）。

用户侧不再有「忘记密码」自助入口，唯一出口是管理员在这里重置；
重置产生的临时口令**只在这一次响应里出现**，库里仍然只有哈希，落审计时也不记明文。

删除是真删（连同 agent / 空账户 / 会话），但有成交/持仓/资金流水/比赛报名的用户
会被 `DeleteUser` 拦成 409 —— 那些人只能停用，否则排行与对账会缺人。

权限点 `identity:user:read` / `identity:user:write`（迁移 `20261125_userperm01` 下发给 operator）。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

# 管理端读模型在 api 组合层跨域取数（不反向依赖 trading 的用例）
from app.competition.infrastructure.models import ContestEntry
from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.application.admin_users import (
    CreateUser,
    DeleteUser,
    ListUsers,
    ResetUserPassword,
    SetUserStatus,
    UnlockUser,
    UpdateUserProfile,
    generate_temporary_password,
)
from app.identity.domain.admin import AdminPrincipal
from app.identity.domain.models import UserAccount
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.session_repository import SqlUserSession
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.throttle import SqlAuthThrottle
from app.identity.infrastructure.user_purge import SqlUserPurge
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import reject_unknown_query_params
from app.trading.infrastructure.models import (
    CapitalAccount,
    OmsLedger,
    OmsPosition,
    OmsTrade,
)

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin-user"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)
_AdminReadDep = Annotated[AdminPrincipal, Depends(require_admin("identity:user:read"))]
_AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("identity:user:write"))]


class AdminCreateUserBody(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str | None = Field(None, max_length=128)
    display_name: str = Field("", max_length=32)


class AdminResetPasswordBody(BaseModel):
    password: str | None = Field(None, max_length=128)
    #: 默认 true = 全量轮换：该用户名下所有 apikey 与未兑换配对码一并失效。
    #: false = 只让用户 JWT/SSE 失效，保留 agent 凭据（agent 继续可用）。
    revoke_agent_credentials: bool = True


class AdminUpdateUserBody(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=32)
    status: str | None = None


def _user_payload(
    user: UserAccount,
    *,
    agent_count: int = 0,
    account_count: int = 0,
    trades: int = 0,
    positions: int = 0,
    ledger: int = 0,
    entries: int = 0,
) -> dict[str, object]:
    payload = user.to_payload()
    payload["agent_count"] = agent_count
    payload["account_count"] = account_count
    # 前端据此决定「删除」能不能点，以及为什么不能点
    payload["trades"] = trades
    payload["positions"] = positions
    payload["ledger"] = ledger
    payload["entries"] = entries
    payload["deletable"] = not (trades or positions or ledger or entries)
    return payload


async def _account_counts(session, model) -> dict[UUID, int]:
    """按 principal 汇总某张账户子表的行数（一个 principal 可能有多个账户，求和）。"""
    return dict(
        (
            await session.execute(
                select(CapitalAccount.principal_id, func.count(model.id))
                .join(model, model.account_id == CapitalAccount.id)
                .group_by(CapitalAccount.principal_id)
            )
        ).all()
    )


def _sum_for_principals(counts: dict[UUID, int], principals: set[UUID]) -> int:
    """把按 principal 汇总的计数折算到「这个用户」：本人 + 名下每个 agent 的 principal。"""
    return sum(counts.get(pid, 0) for pid in principals)


@router.get("/users")
async def admin_users(
    admin: _AdminReadDep,
    q: str = Query("", max_length=64),
    status: str = Query("", max_length=16),
):
    """用户列表：agent / 账户数量与「能不能删」一起给，省得管理员逐个人点进去数。"""
    async with session_scope() as session:
        users = await ListUsers(SqlIdentityRepository(session)).execute()
        agent_counts = dict(
            (
                await session.execute(
                    select(AgentRow.owner_user_id, func.count())
                    .where(AgentRow.owner_user_id.is_not(None))
                    .group_by(AgentRow.owner_user_id)
                )
            ).all()
        )
        # 每个 agent 有自己的 principal，账户可能挂在那里（比赛账户就是）
        agent_principals: dict[UUID, set[UUID]] = {}
        for owner_id, principal_id in (
            await session.execute(
                select(AgentRow.owner_user_id, AgentRow.principal_id).where(
                    AgentRow.owner_user_id.is_not(None)
                )
            )
        ).all():
            agent_principals.setdefault(owner_id, set()).add(principal_id)
        account_counts = dict(
            (
                await session.execute(
                    select(CapitalAccount.principal_id, func.count())
                    .where(CapitalAccount.archived_at.is_(None))
                    .group_by(CapitalAccount.principal_id)
                )
            ).all()
        )
        trade_counts = await _account_counts(session, OmsTrade)
        position_counts = await _account_counts(session, OmsPosition)
        ledger_counts = await _account_counts(session, OmsLedger)
        entry_counts = dict(
            (
                await session.execute(
                    select(AgentRow.owner_user_id, func.count(ContestEntry.id))
                    .join(ContestEntry, ContestEntry.agent_id == AgentRow.id)
                    .group_by(AgentRow.owner_user_id)
                )
            ).all()
        )

    keyword = q.strip().lower()
    wanted_status = status.strip().lower()
    items = []
    for user in users:
        if wanted_status and user.status != wanted_status:
            continue
        if keyword and keyword != str(user.id) and keyword not in user.username.lower() and keyword not in user.display_name.lower():
            continue
        principals = {user.principal_id} | agent_principals.get(user.id, set())
        items.append(
            _user_payload(
                user,
                agent_count=int(agent_counts.get(user.id, 0)),
                account_count=_sum_for_principals(account_counts, principals),
                trades=_sum_for_principals(trade_counts, principals),
                positions=_sum_for_principals(position_counts, principals),
                ledger=_sum_for_principals(ledger_counts, principals),
                entries=int(entry_counts.get(user.id, 0)),
            )
        )
    return api_ok({"items": items, "count": len(items)})


@router.post("/users")
async def admin_create_user(body: AdminCreateUserBody, admin: _AdminWriteDep):
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        password = body.password
        generated = password is None or password == ""
        if generated:
            password = generate_temporary_password()
        user = await CreateUser(repo).execute(
            username=body.username, password=password or "", display_name=body.display_name
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.user.create",
                subject_type="user",
                subject_id=str(user.id),
                result="success",
                detail={"username": user.username},
            ),
        )
        await repo.commit()
    return api_ok(
        {
            "user": _user_payload(user),
            # 自动生成时才回明文；管理员自己填的口令他自己知道
            "temporary_password": password if generated else None,
        }
    )


@router.post("/users/{user_id}/password")
async def admin_reset_user_password(
    user_id: UUID, body: AdminResetPasswordBody, admin: _AdminWriteDep
):
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        result = await ResetUserPassword(
            repo, sessions=SqlUserSession(session)
        ).execute(
            user_id,
            password=body.password,
            revoke_agent_credentials=body.revoke_agent_credentials,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.user.reset_password",
                subject_type="user",
                subject_id=str(user_id),
                result="success",
                detail={
                    "username": result.user.username,
                    "generated": result.generated,
                    "revoke_agent_credentials": result.agent_credentials_revoked,
                },
            ),
        )
        await repo.commit()
    return api_ok(
        {
            "user": _user_payload(result.user),
            "password": result.password,
            "generated": result.generated,
            "agent_credentials_revoked": result.agent_credentials_revoked,
        }
    )


@router.patch("/users/{user_id}")
async def admin_update_user(
    user_id: UUID, body: AdminUpdateUserBody, admin: _AdminWriteDep
):
    """改显示名 / 启停用；两个字段都可以单独传。"""
    changed: dict[str, object] = {}
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user: UserAccount | None = None
        if body.display_name is not None:
            user = await UpdateUserProfile(repo).execute(
                user_id, display_name=body.display_name
            )
            changed["display_name"] = user.display_name
        if body.status is not None:
            user = await SetUserStatus(
                repo, sessions=SqlUserSession(session)
            ).execute(user_id, status=body.status)
            changed["status"] = user.status
        if user is None:
            raise InvalidArgument("没有要修改的字段", code="user.nothing_to_update")
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.user.update",
                subject_type="user",
                subject_id=str(user_id),
                result="success",
                detail=changed,
            ),
        )
        await repo.commit()
    return api_ok(_user_payload(user))


@router.post("/users/{user_id}/unlock")
async def admin_unlock_user(user_id: UUID, admin: _AdminWriteDep):
    """解除用户因连续登录失败触发的临时锁定（合法用户被恶意锁定的恢复路径）。"""
    async with session_scope() as session:
        user = await UnlockUser(
            SqlIdentityRepository(session),
            SqlAuthThrottle(
                session,
                retention_hours=settings.auth_throttle_retention_hours,
                cleanup_interval_seconds=(
                    settings.auth_throttle_cleanup_interval_seconds
                ),
                cleanup_batch_size=settings.auth_throttle_cleanup_batch_size,
                cleanup_max_batches=settings.auth_throttle_cleanup_max_batches,
            ),
        ).execute(user_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.user.unlock",
                subject_type="user",
                subject_id=str(user_id),
                result="success",
                detail={"username": user.username},
            ),
        )
        await session.commit()
    return api_ok(_user_payload(user))


@router.delete("/users/{user_id}")
async def admin_delete_user(
    user_id: UUID,
    admin: _AdminWriteDep,
    confirm: str = Query(..., min_length=1, max_length=32, description="回传该用户的用户名"),
):
    """真删用户及其名下 agent / 空账户 / 会话。

    有成交、持仓、资金流水或比赛报名时返回 409 `user.has_history` —— 这类账号
    只能停用，否则排行、对账、审计都会缺人。确认方式是把用户名原样回传。
    """
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user = await DeleteUser(repo, SqlUserPurge(session)).execute(
            user_id, confirm_username=confirm
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.user.delete",
                subject_type="user",
                subject_id=str(user_id),
                result="success",
                detail={"username": user.username},
            ),
        )
        await repo.commit()
    return api_ok({"id": user_id, "username": user.username, "deleted": True})
