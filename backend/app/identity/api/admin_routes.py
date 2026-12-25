"""管理后台认证 REST（`docs/admin-console.md` §1 / §四「认证」）。

后台只走 REST，不调 MCP；登录/登出/改密/会话全部落 `audit_log(actor_type='admin')`。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from app.core.auth_config import admin_cookie_secure_effective
from app.core.config import settings
from app.identity.api.admin_deps import AdminDep, admin_auth_policy, require_csrf
from app.identity.application.admin_auth import (
    ChangeAdminPassword,
    ListAdminSessions,
    LoginAdmin,
    LoginResult,
    LogoutAdmin,
    RevokeAdminSession,
    hash_session_token,
)
from app.identity.domain.admin import AdminPrincipal, AdminSession, AdminUser
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.identity.infrastructure.throttle import SqlAuthThrottle
from app.shared.audit.context import (
    client_ip as audit_client_ip,
)
from app.shared.audit.context import (
    rate_limit_client_ip,
)
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DomainError
from app.shared.kernel.proxy_trust import trusts_forwarded_headers
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_utc, to_beijing_iso

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

#: 后台会话 Cookie 的 Path 必须同时覆盖 `/api/v1/admin/*` 与管理后台要调的策略接口
#: `/api/v1/strategy/*`（item 618：旧值 `/api/v1/admin` 导致浏览器不带 Cookie）。
#: 其他业务接口不使用 admin 会话；`/api/v1` 是所有后台需要携带 Cookie 的接口的最小公共前缀。
COOKIE_PATH = "/api/v1"
#: 旧版 Cookie 路径（item 618 之前签发）。过渡期登录/登出/改密顺手删掉，避免同名
#: Cookie 在两个 Path 下并存。
LEGACY_COOKIE_PATHS = ("/api/v1/admin",)


class LoginBody(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class ChangePasswordBody(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)


def _client_ip(request: Request) -> str | None:
    """审计/会话用客户端 IP：与 `shared.audit.context.client_ip` 同一口径。

    只在请求来自 `TRUSTED_PROXY_CIDRS` 内的代理时看 `X-Forwarded-For`，且从右往左
    跳过可信代理地址，取第一个非可信地址（不是最左，最左可被客户端自带伪造）。
    """
    return audit_client_ip(
        request, trust_proxy_headers=trusts_forwarded_headers(request)
    )


def _throttle_ip(request: Request) -> str | None:
    """认证限流用客户端 IP：与审计共用同一函数（右→左跳过可信代理）。

    与审计不再分「最左/最右」两套口径：最左可被客户端伪造，最右在前层代理追加时
    是所有用户共用的代理地址（限流桶塌缩）。
    """
    return rate_limit_client_ip(
        request, trust_proxy_headers=trusts_forwarded_headers(request)
    )


def _user_payload(user: AdminUser) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "status": user.status.value,
        "must_change_password": user.must_change_password,
        "last_login_at": to_beijing_iso(user.last_login_at) if user.last_login_at else None,
        "created_at": to_beijing_iso(user.created_at) if user.created_at else None,
    }


def _session_payload(session: AdminSession, *, current_id: str | None = None) -> dict:
    return {
        "id": session.id,
        "ip": session.ip,
        "user_agent": session.user_agent,
        "expires_at": to_beijing_iso(session.expires_at),
        "idle_expires_at": to_beijing_iso(session.idle_expires_at),
        "revoked_at": to_beijing_iso(session.revoked_at) if session.revoked_at else None,
        "created_at": to_beijing_iso(session.created_at) if session.created_at else None,
        "current": session.id == current_id,
    }


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=settings.admin_cookie_name,
        value=token,
        max_age=int(settings.admin_session_hours * 3600),
        httponly=True,
        # 非 dev 留空时由 PUBLIC_BASE_URL=https:// 推导；显式 false 非 dev 启动期已拒绝
        secure=admin_cookie_secure_effective(settings),
        samesite="strict",
        path=COOKIE_PATH,
    )
    for legacy_path in LEGACY_COOKIE_PATHS:
        response.delete_cookie(key=settings.admin_cookie_name, path=legacy_path)


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=settings.admin_cookie_name, path=COOKIE_PATH)
    for legacy_path in LEGACY_COOKIE_PATHS:
        response.delete_cookie(key=settings.admin_cookie_name, path=legacy_path)


def _principal_payload(principal: AdminPrincipal) -> dict:
    return {
        "admin": _user_payload(principal.user),
        "role": {
            "name": principal.role.name,
            "description": principal.role.description,
        },
        "permissions": list(principal.permissions),
        "session_id": principal.session_id,
    }


@router.post("/auth/login", dependencies=[Depends(require_csrf)])
async def login(body: LoginBody, request: Request, response: Response):
    """账号密码登录：签发 httpOnly Cookie，明文 token 只在响应头里出现。"""
    policy = admin_auth_policy()
    result: LoginResult
    async with session_scope() as session:
        repo = SqlAdminRepository(session)
        try:
            result = await LoginAdmin(
                repo,
                SqlAuthThrottle(
                    session,
                    retention_hours=settings.auth_throttle_retention_hours,
                    cleanup_interval_seconds=(
                        settings.auth_throttle_cleanup_interval_seconds
                    ),
                    cleanup_batch_size=settings.auth_throttle_cleanup_batch_size,
                    cleanup_max_batches=settings.auth_throttle_cleanup_max_batches,
                ),
            ).execute(
                username=body.username,
                password=body.password,
                ip=_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                policy=policy,
                throttle_ip=_throttle_ip(request),
            )
        except DomainError as exc:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="admin",
                    actor_id=str(
                        getattr(exc, "audit_actor_id", None)
                        or body.username.strip().lower()
                    ),
                    action="admin.login.failed",
                    result="rejected",
                    detail={
                        "username": body.username,
                        # `audit_reason` 是用例内部属性（如停用账号的 "disabled"），
                        # 只进审计；HTTP 响应用户看不到（对外统一 401 文案，BF2）。
                        "reason": getattr(exc, "audit_reason", None) or exc.code,
                        **exc.detail,
                    },
                ),
            )
            await session.commit()
            raise

        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=result.user.id,
                action="admin.login.success",
                subject_type="admin_session",
                subject_id=result.session.id,
                result="success",
                detail={"username": result.user.username, "ip": _client_ip(request)},
            ),
        )
        await session.commit()

    _set_session_cookie(response, result.token)
    return api_ok(
        {
            **_principal_payload(
                AdminPrincipal(
                    user=result.user,
                    role=result.role,
                    session_id=result.session.id,
                    permissions=result.role.permissions,
                )
            ),
            "expires_at": to_beijing_iso(result.session.expires_at),
        }
    )


@router.post("/auth/logout", dependencies=[Depends(require_csrf)])
async def logout(request: Request, response: Response):
    """登出：撤销当前会话并清 Cookie；会话已失效也返回成功（幂等）。"""
    token = request.cookies.get(settings.admin_cookie_name)
    if token:
        async with session_scope() as session:
            repo = SqlAdminRepository(session)
            current = await repo.get_session_by_token_hash(hash_session_token(token))
            if current is not None and current.revoked_at is None:
                await LogoutAdmin(repo).execute(session_id=current.id)
                await audit_record(
                    session,
                    AuditRecord(
                        actor_type="admin",
                        actor_id=current.admin_user_id,
                        action="admin.logout",
                        subject_type="admin_session",
                        subject_id=current.id,
                        result="success",
                    ),
                )
                await session.commit()
    _clear_session_cookie(response)
    return api_ok({"logged_out": True})


@router.get("/me")
async def me(principal: AdminDep):
    """当前管理员 + 权限点。前端路由守卫每次挂载都会拉一次。"""
    return api_ok(_principal_payload(principal))


@router.get("/health")
async def admin_health(principal: AdminDep):
    """后台自己的健康检查：走 `/api/v1` 前缀，部署时不必额外放行 `/health`。"""
    return api_ok(
        {
            "ok": True,
            "app": settings.app_name,
            "env": settings.app_env,
            "time": to_beijing_iso(now_utc()),
        }
    )


@router.post("/auth/password")
async def change_password(
    body: ChangePasswordBody, principal: AdminDep, response: Response
):
    """改密：成功后撤销该管理员全部会话（含当前），前端跳回登录页。"""
    async with session_scope() as session:
        await ChangeAdminPassword(SqlAdminRepository(session)).execute(
            user_id=principal.user.id,
            old_password=body.old_password,
            new_password=body.new_password,
            policy=admin_auth_policy(),
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=principal.user.id,
                action="admin.password.change",
                subject_type="admin_user",
                subject_id=principal.user.id,
                result="success",
            ),
        )
        await session.commit()
    _clear_session_cookie(response)
    return api_ok({"relogin_required": True})


@router.get("/auth/sessions")
async def list_sessions(principal: AdminDep):
    async with session_scope() as session:
        sessions = await ListAdminSessions(SqlAdminRepository(session)).execute(
            principal.user.id
        )
    return api_ok(
        {
            "sessions": [
                _session_payload(item, current_id=principal.session_id) for item in sessions
            ]
        }
    )


@router.delete("/auth/sessions/{session_id}")
async def revoke_session(session_id: str, principal: AdminDep):
    async with session_scope() as session:
        await RevokeAdminSession(SqlAdminRepository(session)).execute(
            user_id=principal.user.id, session_id=session_id
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=principal.user.id,
                action="admin.session.revoke",
                subject_type="admin_session",
                subject_id=session_id,
                result="success",
            ),
        )
        await session.commit()
    return api_ok({"session_id": session_id, "revoked": True})
