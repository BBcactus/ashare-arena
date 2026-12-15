"""管理后台认证依赖（`docs/admin-console.md` §1.2 / §七）。

浏览器只带 httpOnly Cookie；写请求额外要 `X-Admin-Request: 1`（SameSite=Strict 之外的第二道 CSRF 闸）。
前端隐藏菜单不是安全边界，每个路由都要用 `require_admin("<permission>")` 强制校验。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request

from app.core.config import settings
from app.identity.application.admin_auth import AdminAuthPolicy, AuthenticateAdminSession
from app.identity.domain.admin import AdminPrincipal
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Forbidden, Unauthorized
from app.shared.security.auth_dependency import auth_dependency

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CSRF_HEADER = "x-admin-request"


def admin_auth_policy() -> AdminAuthPolicy:
    return AdminAuthPolicy(
        session_hours=settings.admin_session_hours,
        idle_minutes=settings.admin_idle_minutes,
        max_attempts=settings.admin_login_max_attempts,
        lock_minutes=settings.admin_login_lock_minutes,
        min_password_length=settings.admin_password_min_length,
        attempt_window_minutes=settings.admin_login_window_minutes,
        ip_max_attempts=settings.admin_login_ip_max_attempts,
        ip_hash_secret=settings.auth_throttle_ip_secret,
    )


@auth_dependency
def require_csrf(request: Request) -> None:
    """写请求必须带自定义头；登录/登出也走这里（Cookie 之外的第二道闸）。"""
    if request.method in UNSAFE_METHODS and request.headers.get(CSRF_HEADER) != "1":
        raise Forbidden("缺少 X-Admin-Request 头")


def require_admin(
    permission: str | None = None,
) -> Callable[..., Awaitable[AdminPrincipal]]:
    @auth_dependency
    async def dependency(request: Request) -> AdminPrincipal:
        require_csrf(request)
        token = request.cookies.get(settings.admin_cookie_name)
        if not token:
            raise Unauthorized("未登录管理后台")
        async with session_scope() as session:
            principal = await AuthenticateAdminSession(SqlAdminRepository(session)).execute(
                token, policy=admin_auth_policy()
            )
        if principal is None:
            raise Unauthorized("管理后台会话已过期，请重新登录")
        if permission is not None and not principal.can(permission):
            raise Forbidden(
                "无权限执行该操作",
                detail={"permission": permission, "role": principal.role.name},
            )
        return principal

    # 给测试与文档生成用：路由依赖上挂着的权限点（不参与运行时判定）
    dependency.permission = permission  # type: ignore[attr-defined]
    return dependency


AdminDep = Annotated[AdminPrincipal, Depends(require_admin())]
SuperAdminDep = Annotated[AdminPrincipal, Depends(require_admin("*"))]
