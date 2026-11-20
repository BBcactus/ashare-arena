"""管理后台账号模型（identity 领域扩展，见 `docs/admin-console.md` §1 / §5）。

管理员不是 agent：它没有 mandate、不能下单，只通过浏览器 Cookie 会话操作后台。
角色是权限点集合，权限点命名 `<domain>:<resource>:<action>`；默认拒绝。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

ADMIN_ACTOR_TYPE = "admin"
SUPER_ADMIN_ROLE = "super_admin"


class AdminStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class AdminRole:
    name: str
    description: str | None
    permissions: tuple[str, ...]

    def allows(self, permission: str) -> bool:
        return has_permission(self.permissions, permission)


@dataclass(frozen=True, slots=True)
class AdminUser:
    id: str
    username: str
    display_name: str | None
    role: str
    status: AdminStatus
    failed_attempts: int
    locked_until: datetime | None
    must_change_password: bool
    last_login_at: datetime | None
    password_hash: str = ""  # 只在认证/改密用例内使用，API 响应必须剔除
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.status == AdminStatus.ACTIVE


@dataclass(frozen=True, slots=True)
class AdminSession:
    id: str
    admin_user_id: str
    ip: str | None
    user_agent: str | None
    expires_at: datetime
    idle_expires_at: datetime
    revoked_at: datetime | None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AdminPrincipal:
    """一次后台请求的认证结果：人 + 角色 + 会话 + 展开后的权限点。"""

    user: AdminUser
    role: AdminRole
    session_id: str
    permissions: tuple[str, ...]

    def can(self, permission: str) -> bool:
        return has_permission(self.permissions, permission)


def has_permission(granted: tuple[str, ...] | list[str], needed: str) -> bool:
    """权限匹配：`*` 全权、`*:read` 这种段级通配、精确匹配。"""
    if not needed:
        return True
    for permission in granted:
        if permission == "*" or permission == needed:
            return True
        if permission.endswith(":*") and needed.startswith(permission[:-1]):
            return True
    return False


__all__ = [
    "ADMIN_ACTOR_TYPE",
    "SUPER_ADMIN_ROLE",
    "AdminPrincipal",
    "AdminRole",
    "AdminSession",
    "AdminStatus",
    "AdminUser",
    "has_permission",
]
