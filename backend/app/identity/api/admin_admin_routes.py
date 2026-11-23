"""管理后台：管理员账号管理（`docs/admin-console.md` §3.9，仅 super_admin）。

六个端点：列表 / 新建 / 编辑 / 删除 / 重置密码 / 强制登出。
全部走 `SuperAdminDep`（= `require_admin("*")`）——§四规划的 `admin:user:*` 权限点并不存在，
由 `super_admin` 的 `*` 通配覆盖，本片不新增权限点。

约束失败（删自己 / 动最后一个超管）也落 `result="rejected"` 审计：拒绝本身是要被追责的动作。
`password_hash` 永远不进 payload；新建自动生成与重置产生的一次性明文只出现在那一次响应里。
"""
from __future__ import annotations

from collections.abc import Sequence

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import SuperAdminDep, admin_auth_policy
from app.identity.application.admin_accounts import (
    DeleteAdmin,
    ForceLogoutAdmin,
    ListAdminRoles,
    ListAdmins,
    ResetAdminPassword,
    UpdateAdmin,
)
from app.identity.application.admin_auth import CreateAdmin
from app.identity.application.admin_users import generate_temporary_password
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminUser
from app.identity.domain.permissions import permission_label
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DomainError
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_beijing_iso

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin-admin"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

SUBJECT_TYPE = "admin_user"


class AdminCreateBody(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str | None = Field(None, max_length=256, description="留空则自动生成一次性口令")
    display_name: str = Field("", max_length=64)
    role: str = Field(..., min_length=1, max_length=64)


class AdminUpdateBody(BaseModel):
    display_name: str | None = Field(None, max_length=64)
    role: str | None = Field(None, max_length=64)
    status: str | None = Field(None, max_length=16)


def admin_payload(user: AdminUser, roles: dict[str, AdminRole]) -> dict[str, object]:
    """管理员 DTO：role 描述与权限点从角色表取，敏感字段（password_hash）绝不出现。"""
    role = roles.get(user.role)
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "role_description": role.description if role is not None else None,
        "role_permissions": list(role.permissions) if role is not None else [],
        "role_permission_labels": _permission_labels(
            role.permissions if role is not None else []
        ),
        "status": user.status.value,
        "must_change_password": user.must_change_password,
        "locked_until": to_beijing_iso(user.locked_until) if user.locked_until else None,
        "last_login_at": to_beijing_iso(user.last_login_at) if user.last_login_at else None,
        "created_at": to_beijing_iso(user.created_at) if user.created_at else None,
        "updated_at": to_beijing_iso(user.updated_at) if user.updated_at else None,
    }


def _permission_labels(permissions: Sequence[str]) -> dict[str, str]:
    """权限码 -> 中文名；前端渲染角色权限时中文名在上，原始码以小字保留。"""
    return {code: permission_label(code) for code in permissions}


def _role_payload(role: AdminRole) -> dict[str, object]:
    return {
        "name": role.name,
        "description": role.description,
        "permissions": list(role.permissions),
        "permission_labels": _permission_labels(role.permissions),
    }


async def _audit_failure(
    session: AsyncSession,
    admin: AdminPrincipal,
    *,
    action: str,
    subject_id: str,
    error: DomainError,
    detail: dict[str, object] | None = None,
) -> None:
    """约束拒绝也要留痕：先回滚用例里可能的半截写入，再单独提交这条审计。"""
    await session.rollback()
    payload: dict[str, object] = {"error": error.code, "message": error.message}
    if detail:
        payload.update(detail)
    await audit_record(
        session,
        AuditRecord(
            actor_type="admin",
            actor_id=admin.user.id,
            action=action,
            subject_type=SUBJECT_TYPE,
            subject_id=subject_id,
            result="rejected",
            detail=payload,
        ),
    )
    await session.commit()


@router.get("/admins")
async def admin_admins(admin: SuperAdminDep):
    """管理员列表 + 角色清单（角色清单给前端下拉用，省一次请求）。"""
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        users = await ListAdmins(repo).execute()
        roles = await ListAdminRoles(repo).execute()
    role_map = {role.name: role for role in roles}
    return api_ok(
        {
            "items": [admin_payload(user, role_map) for user in users],
            "count": len(users),
            "roles": [_role_payload(role) for role in roles],
        }
    )


@router.post("/admins")
async def admin_create_admin(body: AdminCreateBody, admin: SuperAdminDep):
    """新建管理员；不填密码时自动生成临时口令，明文只在本响应出现一次。"""
    generated = not body.password
    password = body.password or generate_temporary_password()
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        try:
            user = await CreateAdmin(repo).execute(
                username=body.username,
                password=password,
                role=body.role,
                display_name=body.display_name,
                must_change_password=True,
                policy=admin_auth_policy(),
            )
        except DomainError as error:
            await _audit_failure(
                session,
                admin,
                action="admin.admin.create",
                subject_id=body.username,
                error=error,
                detail={"username": body.username, "role": body.role},
            )
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.admin.create",
                subject_type=SUBJECT_TYPE,
                subject_id=user.id,
                result="success",
                detail={"username": user.username, "role": user.role},
            ),
        )
        await repo.commit()
        roles = {role.name: role for role in await ListAdminRoles(repo).execute()}
    return api_ok(
        {
            "admin": admin_payload(user, roles),
            "temporary_password": password if generated else None,
        }
    )


@router.put("/admins/{admin_id}")
async def admin_update_admin(admin_id: str, body: AdminUpdateBody, admin: SuperAdminDep):
    """改显示名 / 角色 / 启停用；三条约束都在 `UpdateAdmin` 用例内判定。"""
    changed = {
        key: value
        for key, value in (
            ("display_name", body.display_name),
            ("role", body.role),
            ("status", body.status),
        )
        if value is not None
    }
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        try:
            user = await UpdateAdmin(repo).execute(
                actor_id=admin.user.id,
                user_id=admin_id,
                display_name=body.display_name,
                role=body.role,
                status=body.status,
            )
        except DomainError as error:
            await _audit_failure(
                session,
                admin,
                action="admin.admin.update",
                subject_id=admin_id,
                error=error,
                detail=changed,
            )
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.admin.update",
                subject_type=SUBJECT_TYPE,
                subject_id=user.id,
                result="success",
                detail={
                    "username": user.username,
                    "role": user.role,
                    "status": user.status.value,
                    "changed": sorted(changed),
                },
            ),
        )
        await repo.commit()
        roles = {role.name: role for role in await ListAdminRoles(repo).execute()}
    return api_ok(admin_payload(user, roles))


@router.delete("/admins/{admin_id}")
async def admin_delete_admin(admin_id: str, admin: SuperAdminDep):
    """删除管理员（不能删自己、不能删最后一个启用中的超管）。"""
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        try:
            user = await DeleteAdmin(repo).execute(actor_id=admin.user.id, user_id=admin_id)
        except DomainError as error:
            await _audit_failure(
                session,
                admin,
                action="admin.admin.delete",
                subject_id=admin_id,
                error=error,
            )
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.admin.delete",
                subject_type=SUBJECT_TYPE,
                subject_id=user.id,
                result="success",
                detail={"username": user.username, "role": user.role},
            ),
        )
        await repo.commit()
    return api_ok({"id": user.id, "username": user.username, "deleted": True})


@router.post("/admins/{admin_id}/password")
async def admin_reset_admin_password(admin_id: str, admin: SuperAdminDep):
    """重置成一次性临时口令：强制改密 + 踢掉旧会话，明文只在本响应出现一次。"""
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        try:
            result = await ResetAdminPassword(repo).execute(
                user_id=admin_id, policy=admin_auth_policy()
            )
        except DomainError as error:
            await _audit_failure(
                session,
                admin,
                action="admin.admin.password.reset",
                subject_id=admin_id,
                error=error,
            )
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.admin.password.reset",
                subject_type=SUBJECT_TYPE,
                subject_id=result.user.id,
                result="success",
                detail={"username": result.user.username},
            ),
        )
        await repo.commit()
        roles = {role.name: role for role in await ListAdminRoles(repo).execute()}
    return api_ok(
        {
            "admin": admin_payload(result.user, roles),
            "temporary_password": result.password,
        }
    )


@router.post("/admins/{admin_id}/logout")
async def admin_force_logout_admin(admin_id: str, admin: SuperAdminDep):
    """强制登出：撤销该管理员全部未撤销会话（立即生效，下次请求 401）。"""
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        try:
            revoked = await ForceLogoutAdmin(repo).execute(user_id=admin_id)
        except DomainError as error:
            await _audit_failure(
                session,
                admin,
                action="admin.admin.sessions.revoke",
                subject_id=admin_id,
                error=error,
            )
            raise
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.admin.sessions.revoke",
                subject_type=SUBJECT_TYPE,
                subject_id=admin_id,
                result="success",
                detail={"revoked_sessions": revoked},
            ),
        )
        await repo.commit()
    return api_ok({"id": admin_id, "revoked_sessions": revoked})
