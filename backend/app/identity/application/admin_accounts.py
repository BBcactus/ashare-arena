"""管理后台的「管理员账号」用例（`docs/admin-console.md` §3.9，仅 super_admin）。

与 `admin_users.py`（平台用户）区分：这里管的是能登录 `/admin` 的人。
两条硬约束写在这里而不是路由里，因为 CLI / 未来其它入口也必须受同一套规则约束：

1. 不能删除自己（把自己删了没人能确认操作是谁做的，也容易误锁）；
2. 不能删除 / 降级 / 禁用最后一个启用中的 super_admin（否则后台再也进不去）。

重置密码不接收外部口令：一律生成一次性临时密码，并强制下次登录改密 + 踢掉旧会话；
明文只随本次响应返回，库里仍然只有 scrypt 哈希。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from app.identity.application.admin_auth import AdminAuthPolicy, hash_password
from app.identity.application.admin_users import generate_temporary_password
from app.identity.domain.admin import (
    SUPER_ADMIN_ROLE,
    AdminRole,
    AdminStatus,
    AdminUser,
)
from app.identity.domain.admin_ports import AdminRepositoryPort
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc

MAX_DISPLAY_NAME = 64


@dataclass(frozen=True, slots=True)
class AdminPasswordReset:
    user: AdminUser
    password: str


def _guard_last_super_admin(target: AdminUser, *, active_super_admins: int) -> None:
    """目标若是「最后一个启用中的超管」，删除 / 降级 / 禁用一律拒绝。"""
    if target.role != SUPER_ADMIN_ROLE or not target.active:
        return
    if active_super_admins > 1:
        return
    raise Conflict(
        "不能删除、降级或禁用最后一个启用中的超级管理员",
        code="admin.last_super_admin",
        detail={"admin_user_id": target.id, "username": target.username},
    )


@dataclass(slots=True)
class ListAdmins:
    repo: AdminRepositoryPort

    async def execute(self) -> list[AdminUser]:
        users = await self.repo.list_users()
        # 列表用例的出口不带口令哈希：即便上层忘了剔除，也不会在序列化边界漏出去
        return [replace(user, password_hash="") for user in users]


@dataclass(slots=True)
class ListAdminRoles:
    repo: AdminRepositoryPort

    async def execute(self) -> list[AdminRole]:
        return await self.repo.list_roles()


@dataclass(slots=True)
class UpdateAdmin:
    repo: AdminRepositoryPort

    async def execute(
        self,
        *,
        actor_id: str,
        user_id: str,
        display_name: str | None = None,
        role: str | None = None,
        status: str | None = None,
    ) -> AdminUser:
        if display_name is None and role is None and status is None:
            raise InvalidArgument("没有要修改的字段", code="admin.nothing_to_update")

        target = await self.repo.get_user(user_id)
        if target is None:
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})

        normalized_status: str | None = None
        if status is not None:
            normalized_status = status.strip().lower()
            if normalized_status not in {AdminStatus.ACTIVE.value, AdminStatus.DISABLED.value}:
                raise InvalidArgument(
                    "管理员状态只能是 active 或 disabled",
                    code="admin.invalid_status",
                    detail={"status": status},
                )

        normalized_role: str | None = None
        if role is not None:
            normalized_role = role.strip()
            if not normalized_role:
                raise InvalidArgument("管理员角色不能为空", code="admin.invalid_role")
            if normalized_role != target.role and await self.repo.get_role(normalized_role) is None:
                raise InvalidArgument(
                    "管理员角色不存在",
                    code="admin.unknown_role",
                    detail={"role": normalized_role},
                )

        normalized_display_name: str | None = None
        if display_name is not None:
            normalized_display_name = display_name.strip()
            if not normalized_display_name:
                raise InvalidArgument("显示名不能为空", code="admin.invalid_display_name")
            if len(normalized_display_name) > MAX_DISPLAY_NAME:
                raise InvalidArgument(
                    f"显示名最长 {MAX_DISPLAY_NAME} 位", code="admin.invalid_display_name"
                )

        removes_super_admin = target.role == SUPER_ADMIN_ROLE and (
            (normalized_role is not None and normalized_role != SUPER_ADMIN_ROLE)
            or normalized_status == AdminStatus.DISABLED.value
        )
        if removes_super_admin:
            _guard_last_super_admin(
                target,
                active_super_admins=await self.repo.count_active_super_admins(),
            )

        updated = await self.repo.update_user(
            target.id,
            display_name=normalized_display_name,
            role=normalized_role,
            status=normalized_status,
        )
        if updated is None:
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})
        await self.repo.commit()
        return updated


@dataclass(slots=True)
class DeleteAdmin:
    repo: AdminRepositoryPort

    async def execute(self, *, actor_id: str, user_id: str) -> AdminUser:
        target = await self.repo.get_user(user_id)
        if target is None:
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})
        if target.id == actor_id:
            raise Conflict("不能删除自己", code="admin.cannot_delete_self")
        _guard_last_super_admin(
            target,
            active_super_admins=await self.repo.count_active_super_admins(),
        )
        if not await self.repo.delete_user(target.id):
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})
        await self.repo.commit()
        return target


@dataclass(slots=True)
class ResetAdminPassword:
    repo: AdminRepositoryPort

    async def execute(
        self,
        *,
        user_id: str,
        policy: AdminAuthPolicy,
        now: datetime | None = None,
    ) -> AdminPasswordReset:
        target = await self.repo.get_user(user_id)
        if target is None:
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})

        password = generate_temporary_password(
            max(12, policy.min_password_length)
        )
        await self.repo.update_password(
            target.id,
            password_hash=hash_password(password),
            must_change_password=True,
        )
        # 旧会话可能属于拿到旧口令的人，重置即失效
        await self.repo.revoke_user_sessions(target.id, now or now_utc())
        await self.repo.commit()
        return AdminPasswordReset(user=target, password=password)


@dataclass(slots=True)
class ForceLogoutAdmin:
    repo: AdminRepositoryPort

    async def execute(self, *, user_id: str, now: datetime | None = None) -> int:
        target = await self.repo.get_user(user_id)
        if target is None:
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})
        revoked = await self.repo.revoke_user_sessions(target.id, now or now_utc())
        await self.repo.commit()
        return revoked


__all__ = [
    "AdminPasswordReset",
    "DeleteAdmin",
    "ForceLogoutAdmin",
    "ListAdminRoles",
    "ListAdmins",
    "ResetAdminPassword",
    "UpdateAdmin",
]
