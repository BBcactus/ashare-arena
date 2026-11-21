"""管理后台：用户账号管理（列表 / 代开 / 重置口令 / 启停用）。

用户侧不再有「忘记密码」自助入口，唯一出口是管理员在这里重置；
重置产生的临时口令**只在这一次响应里出现**，库里仍然只有哈希，落审计时也不记明文。

权限点 `identity:user:read` / `identity:user:write`（迁移 `20261125_userperm01` 下发给 operator）。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.identity.api.admin_deps import require_admin
from app.identity.application.admin_users import (
    CreateUser,
    ListUsers,
    ResetUserPassword,
    SetUserStatus,
    UpdateUserProfile,
    generate_temporary_password,
)
from app.identity.domain.admin import AdminPrincipal
from app.identity.domain.models import UserAccount
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument

# 管理端读模型在 api 组合层跨域取数（不反向依赖 trading 的用例）
from app.trading.infrastructure.models import CapitalAccount

router = APIRouter(prefix="/api/v1/admin", tags=["admin-user"])
_AdminReadDep = Annotated[AdminPrincipal, Depends(require_admin("identity:user:read"))]
_AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("identity:user:write"))]


class AdminCreateUserBody(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str | None = Field(None, max_length=128)
    display_name: str = Field("", max_length=32)


class AdminResetPasswordBody(BaseModel):
    password: str | None = Field(None, max_length=128)


class AdminUpdateUserBody(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=32)
    status: str | None = None


def _user_payload(
    user: UserAccount, *, agent_count: int = 0, account_count: int = 0
) -> dict[str, object]:
    payload = user.to_payload()
    payload["agent_count"] = agent_count
    payload["account_count"] = account_count
    return payload


@router.get("/users")
async def admin_users(
    admin: _AdminReadDep,
    q: str = Query("", max_length=64),
    status: str = Query("", max_length=16),
):
    """用户列表：agent / 账户数量一起给，省得管理员逐个人点进去数。"""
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
        account_counts = dict(
            (
                await session.execute(
                    select(CapitalAccount.principal_id, func.count())
                    .where(CapitalAccount.archived_at.is_(None))
                    .group_by(CapitalAccount.principal_id)
                )
            ).all()
        )

    keyword = q.strip().lower()
    wanted_status = status.strip().lower()
    items = []
    for user in users:
        if wanted_status and user.status != wanted_status:
            continue
        if keyword and keyword not in user.username.lower() and keyword not in user.display_name.lower():
            continue
        items.append(
            _user_payload(
                user,
                agent_count=int(agent_counts.get(user.id, 0)),
                account_count=int(account_counts.get(user.principal_id, 0)),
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
    user_id: int, body: AdminResetPasswordBody, admin: _AdminWriteDep
):
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        result = await ResetUserPassword(repo).execute(user_id, password=body.password)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.user.reset_password",
                subject_type="user",
                subject_id=str(user_id),
                result="success",
                detail={"username": result.user.username, "generated": result.generated},
            ),
        )
        await repo.commit()
    return api_ok(
        {
            "user": _user_payload(result.user),
            "password": result.password,
            "generated": result.generated,
        }
    )


@router.patch("/users/{user_id}")
async def admin_update_user(
    user_id: int, body: AdminUpdateUserBody, admin: _AdminWriteDep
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
            user = await SetUserStatus(repo).execute(user_id, status=body.status)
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
