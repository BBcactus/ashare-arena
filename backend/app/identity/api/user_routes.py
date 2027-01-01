"""用户通道 REST：注册 / 登录 / 我的 agent。

双路身份：**用户**账号密码换 JWT 走这里，**agent** 用 `sk-xxx` apikey 走 `/agent/*`。
一条铁律：用户只能看到 / 创建**属于自己的** agent（1:n，严格隔离）。
"""

from __future__ import annotations

import contextlib
import math
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.activity import ListMyActivity
from app.agent.application.conversation_search import SearchConversations
from app.agent.application.disciplines import (
    CreateDiscipline,
    ListDisciplines,
    RecordDisciplineFeedback,
    UpdateDiscipline,
    diagnose_disciplines,
)
from app.agent.application.feed import (
    GetAgentMemory,
    ListAgentActions,
    ListAgentEvents,
    ListAgentNotes,
)
from app.agent.application.history import GetAgentHistorySummary, ListAgentHistory
from app.agent.application.memory_files import ListMemoryFiles, ReadMemoryFile
from app.agent.application.memory_graph import GetMemoryGraph
from app.agent.application.role_seed import RoleWorkspaceSeeder
from app.agent.application.session_digest import ListSessionDigests, ReadSessionDigest
from app.agent.application.workspace import (
    AddOwnerAgenda,
    CloseAgenda,
    DeleteOwnerAgenda,
    WriteNote,
)
from app.agent.domain.discipline import SCENE_SCREEN
from app.agent.domain.models import AgendaStatus
from app.agent.domain.permission_mode import permission_mode_state, validate_permission_mode
from app.agent.domain.tool_capabilities import tool_item
from app.agent.infrastructure.feed_repository import (
    SqlAgentActionRepository,
    SqlAgentEventRepository,
)
from app.agent.infrastructure.history_repository import SqlAgentHistoryRepository
from app.agent.infrastructure.permission_mode import (
    get_permission_mode,
    set_permission_mode,
)
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.agent.infrastructure.web_gate import is_web_allowed, set_web_allowed
from app.analysis.api.screen_deps import screen_query_for_request
from app.analysis.infrastructure.limit_up_history_repository import SqlLimitUpHistoryMarket
from app.competition.application.agent_exit import ReleaseContestAccountsOnAgentExit
from app.competition.infrastructure.adapters import TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.auth_config import user_refresh_cookie_secure_effective
from app.core.config import settings
from app.identity.api.deps import (
    AgentIdentityDep,
    UserDep,
    extract_key,
    owner_key_matches,
    require_owner_when_registration_closed,
    user_from_token,
)
from app.identity.application.agents import (
    APIKEY_TTL_DAYS,
    DEFAULT_BUDGET,
    PAIRING_CODE_TTL_HOURS,
    CreateAgent,
    DeleteAgent,
    IssueApiKey,
    IssuePairingCode,
    RevokeApiKey,
    UnbindEngine,
    UpdateAgentProfile,
)
from app.identity.application.auth_guard import rate_limited_error
from app.identity.application.capability_upgrade import (
    ListCapabilityUpgrades,
    RecordCapabilityUpgrades,
)
from app.identity.application.clients import client_mcp_config, client_meta
from app.identity.application.config_requests import (
    ApproveAgentConfigRequest,
    ListAgentConfigRequests,
    RejectAgentConfigRequest,
)
from app.identity.application.onboarding import (
    EXCHANGE_PATH,
    connect_info,
    onboarding_prompt,
)
from app.identity.application.presence import (
    heartbeat,
    local_state_summary,
    presence_map,
)
from app.identity.application.preset_subscriptions import ApplyRolePresetSubscriptions
from app.identity.application.user_sessions import (
    REFRESH_FAILED_MESSAGE,
    LogoutUserSession,
    RefreshReuseDetected,
    RefreshUserSession,
)
from app.identity.application.users import (
    GetMyAgent,
    ListMyAgents,
    ListMyAgentsPage,
    LoginUser,
    RegisterUser,
    SetMyAgentStatus,
    agent_payload,
)
from app.identity.domain.models import Agent, AgentEngine
from app.identity.domain.throttle import (
    AttemptPolicy,
    LoginThrottlePolicy,
    RateLimitPolicy,
    opaque_ip,
    register_ip_key,
    seconds_until,
    user_refresh_ip_key,
)
from app.identity.infrastructure.account_rules import SqlAgentAccountRules
from app.identity.infrastructure.capability_upgrade_repository import (
    SqlCapabilityUpgradeRepository,
)
from app.identity.infrastructure.config_request_repository import (
    SqlAgentConfigRequestRepository,
)
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.session_repository import SqlUserSession
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.throttle import SqlAuthThrottle
from app.shared.agent_purge.sql_store import SqlAgentPurge
from app.shared.audit.context import rate_limit_client_ip
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import list_audit
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.heartbeat import SqlRunHeartbeat
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.agent_naming import mcp_server_name
from app.shared.kernel.base_url import public_base
from app.shared.kernel.capabilities import (
    effective_capabilities,
)
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import (
    InvalidArgument,
    NotFound,
    RateLimited,
    Unauthorized,
)
from app.shared.kernel.jwt import TokenError, decode_token
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.shared.kernel.proxy_trust import trusts_forwarded_headers
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn, now_utc, to_beijing_iso
from app.trading.application import rules as rules_uc
from app.trading.application.preparation import (
    run_screen_preparation_checks,
    scene_audit_detail,
)
from app.trading.infrastructure.sql_repository import trading_repo_scope

router = APIRouter(
    prefix="/api/v1", tags=["auth"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


class RegisterBody(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field("", max_length=64)
    #: 可选邀请码（配置了 USER_REGISTRATION_INVITE_CODE 时必填）；额外字段（is_admin/
    #: role 等）由 pydantic 默认忽略，不接受任何权限类写入（扫描报告 P-D）。
    invite_code: str | None = Field(None, max_length=128)


def _auth_throttle(
    session: AsyncSession, *, defer_cleanup: bool = False
) -> SqlAuthThrottle:
    return SqlAuthThrottle(
        session,
        retention_hours=settings.auth_throttle_retention_hours,
        cleanup_interval_seconds=settings.auth_throttle_cleanup_interval_seconds,
        cleanup_batch_size=settings.auth_throttle_cleanup_batch_size,
        cleanup_max_batches=settings.auth_throttle_cleanup_max_batches,
        defer_cleanup=defer_cleanup,
    )


def _user_login_policy() -> LoginThrottlePolicy:
    return LoginThrottlePolicy(
        account=AttemptPolicy(
            max_attempts=settings.user_login_max_attempts,
            window_minutes=settings.user_login_window_minutes,
            lock_minutes=settings.user_login_lock_minutes,
        ),
        ip=AttemptPolicy(
            max_attempts=settings.user_login_ip_max_attempts,
            window_minutes=settings.user_login_window_minutes,
            lock_minutes=settings.user_login_lock_minutes,
        ),
    )


def _user_refresh_policy() -> AttemptPolicy:
    """刷新失败的锁定预算：独立配置项（`USER_REFRESH_IP_*`），不再蹭登录的单 IP 数值。

    计数 key 用 `user-refresh:ip:*` 独立命名空间，刷失败不会锁掉登录、登录失败也不会
    把刷新一起锁掉（反之亦然，见 `domain/throttle.user_refresh_ip_key`）。默认值与登录
    相同（20 次 / 15 分钟窗口 / 锁 15 分钟），但运维可单独收紧刷新而不动登录。
    同出口 IP（NAT / CGNAT）共享这份计数；锁定期内**有效票照常轮换**——429 预检排在
    票据判定之后，只拦无效 / 重放尝试（`docs/security.md` §一）。
    """
    return AttemptPolicy(
        max_attempts=settings.user_refresh_ip_max_attempts,
        window_minutes=settings.user_refresh_ip_window_minutes,
        lock_minutes=settings.user_refresh_ip_lock_minutes,
    )


class LoginBody(BaseModel):
    username: str = Field(..., min_length=1, max_length=32)
    password: str = Field(..., min_length=1, max_length=128)


class LogoutBody(BaseModel):
    """登出范围：默认只撤当前会话（当前刷新族）；`all=true` 撤该用户全部会话。"""

    model_config = ConfigDict(extra="forbid")

    all: StrictBool = False


#: 用户 refresh Cookie（item 224）：HttpOnly + `Path=/api/v1/auth`，
#: 只随登录/刷新/登出三个端点上行，普通 API 请求带不到它（泄面收窄）。
REFRESH_COOKIE_NAME = "arena_refresh"
REFRESH_COOKIE_PATH = "/api/v1/auth"


def _refresh_cookie_kwargs() -> dict:
    """refresh Cookie 属性统一在这里定：轮换与登录共用，避免两处漂移。"""
    return {
        "key": REFRESH_COOKIE_NAME,
        "max_age": int(settings.user_refresh_ttl_days * 86400),
        "httponly": True,
        "secure": user_refresh_cookie_secure_effective(settings),
        "samesite": "lax",
        "path": REFRESH_COOKIE_PATH,
    }


def _refresh_clear_cookie_kwargs() -> dict:
    """清除该 Cookie 时必须带的属性：与签发时同名、同 `Path`、同 `Secure`/`HttpOnly`。

    浏览器按「名字 + Domain + Path」匹配要删的那条，`Secure` 不匹配时安全上下文里的
    删除可能被丢弃；所以这里镜像签发口径，而不是写一条更弱的清除头。
    """
    issued = _refresh_cookie_kwargs()
    return {
        "key": issued["key"],
        "path": issued["path"],
        "httponly": issued["httponly"],
        "secure": issued["secure"],
        "samesite": issued["samesite"],
    }


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(**_refresh_clear_cookie_kwargs())


def _refresh_clear_cookie_header() -> str:
    """要挂到错误响应上的那条 `Set-Cookie` 原文。

    交给 Starlette 自己拼，而不是手写字符串：属性一旦在 `_refresh_cookie_kwargs()`
    改了，清除头跟着变，不会留下「签发带 Secure、清除不带」这类漂移。
    """
    probe = Response()
    _clear_refresh_cookie(probe)
    return probe.headers["set-cookie"]


class RefreshRejected(TokenError):
    """`/auth/refresh` 被拒（401）：除标准错误外壳，还必须清掉浏览器里那张废票。

    为什么不沿用 `response.delete_cookie()` 再 `raise`：路径操作里注入的 `Response`
    头只在**正常返回**时被 FastAPI 合并进最终响应；一旦抛异常，响应由
    `main.py:domain_error_handler` 重新构造，注入对象上的 Cookie 头整个丢掉。于是
    失败响应留着旧 Cookie，客户端下一轮又重放同一张废票——这正是重用检测误报的放大器
    （见 `docs/security.md` §一）。改成「响应头由错误自己带」，与 `RateLimited` 带
    `Retry-After` 是同一先例。
    """

    def response_headers(self) -> dict[str, str]:
        return {"Set-Cookie": _refresh_clear_cookie_header()}


class RefreshRateLimited(RateLimited):
    """`/auth/refresh` 锁定期内被节流（429）：除 `Retry-After` 外同样清掉浏览器里那张 refresh Cookie。

    此前两个锁定分支直接回 `rate_limited_error(...)` 的裸 `RateLimited`，而它的
    `response_headers()` 只有 `Retry-After`——「每个失败响应都清 Cookie」在 429 分支
    漏了：旧票留在浏览器里，锁定期过后又被自动重放，继续喂重用检测的误报放大器。
    子类只加清除头，不改 429 状态码、`auth.rate_limited` 错误码与 `Retry-After`，
    前端契约不动（`auth.rate_limited` 不在 `SESSION_INVALID_CODES`，429 不触发登出跳转）。
    """

    def response_headers(self) -> dict[str, str]:
        headers = super().response_headers()
        headers["Set-Cookie"] = _refresh_clear_cookie_header()
        return headers


def refresh_rate_limited_error(message: str, retry_after_seconds: int) -> RefreshRateLimited:
    """与 `auth_guard.rate_limited_error` 同字段（code/detail/retry_after），只换返回类型。

    不复用那个工厂再「给 RateLimited 挂头」：那会把 refresh 专属的 Cookie 口径
    泄进共享内核的错误类，其它 429（注册 / MCP 配对）没有这张 Cookie，头就成了空头承诺。
    """
    seconds = max(1, int(retry_after_seconds))
    return RefreshRateLimited(
        message,
        code="auth.rate_limited",
        detail={"retry_after_seconds": seconds},
        retry_after=seconds,
    )


class MyAgentBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    role: str = Field(..., min_length=1, max_length=64)
    playbook_id: int | None = None
    max_position_pct: float | None = Field(None, gt=0, le=1)
    max_gross_pct: float | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: float | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0)


@router.post(
    "/auth/register",
    dependencies=[Depends(require_owner_when_registration_closed)],
)
async def register(request: Request, body: RegisterBody):
    """自助注册；closed 模式的 owner 鉴权由路由依赖声明到 OpenAPI。

    `require_owner_when_registration_closed` 在 `USER_REGISTRATION_OPEN=false` 时
    先要求合法 `X-ZT-Key`；handler 里再用 `owner_key_matches` 判断运营开户通道
    （closed 模式必然匹配，open 模式带有效 owner key 也匹配），该通道不消耗匿名
    注册 IP 配额；匿名自助注册仍受限。
    """
    owner_channel = owner_key_matches(request)
    if not owner_channel:
        ip = (
            rate_limit_client_ip(request, trust_proxy_headers=trusts_forwarded_headers(request))
            or "unknown"
        )
        ip_token = opaque_ip(ip, secret=settings.auth_throttle_ip_secret)
        async with session_scope() as session:
            outcome = await _auth_throttle(session).consume(
                register_ip_key(ip_token),
                policy=RateLimitPolicy(
                    limit=settings.user_register_ip_max_requests,
                    window_minutes=settings.user_register_window_minutes,
                ),
                now=now_utc(),
            )
        if not outcome.allowed:
            raise rate_limited_error(
                "注册过于频繁，请稍后再试", outcome.retry_after_seconds
            )
    async with session_scope() as session:
        user = await RegisterUser(
            SqlIdentityRepository(session),
            required_invite_code=settings.user_registration_invite_code,
        ).execute(
            username=body.username,
            password=body.password,
            display_name=body.display_name,
            invite_code=body.invite_code,
        )
    return api_ok(user.to_payload())


@router.post("/auth/login")
async def login(request: Request, response: Response, body: LoginBody):
    """账号密码 → 短效 access（响应体）+ refresh（HttpOnly Cookie，item 224）。

    新登录同时登记一个刷新族（`user_session` 行）：access 默认 15 分钟
    （`USER_ACCESS_TTL_MINUTES`），refresh 默认 30 天（`USER_REFRESH_TTL_DAYS`）。
    升级前签发的无 `jti` 旧 token 不受影响（兼容窗口见 `docs/security.md` §一）。
    """
    ip = rate_limit_client_ip(
        request, trust_proxy_headers=trusts_forwarded_headers(request)
    )
    async with session_scope() as session:
        outcome = await LoginUser(
            SqlIdentityRepository(session),
            jwt_secret=settings.user_jwt_secret,
            ttl_hours=settings.user_jwt_ttl_hours,
            throttle=_auth_throttle(session),
            policy=_user_login_policy(),
            ip_hash_secret=settings.auth_throttle_ip_secret,
            sessions=SqlUserSession(session),
            access_ttl_minutes=settings.user_access_ttl_minutes,
            refresh_ttl_days=settings.user_refresh_ttl_days,
            device_label=(request.headers.get("user-agent") or "")[:200],
        ).execute(username=body.username, password=body.password, ip=ip)
        session_outcome = outcome.session
    if session_outcome is None:
        # 装配错误（本路由必定传入会话仓储），不是客户端能修的凭证问题：
        # 不用 `assert`——`python -O` 会把它剥掉，接着在下一行变成
        # `AttributeError: 'NoneType'` 的无上下文 500；显式抛错留得住原因。
        raise RuntimeError("登录未返回会话行：本路由必须传入 sessions 仓储")
    response.set_cookie(
        value=session_outcome.refresh_token, **_refresh_cookie_kwargs()
    )
    return api_ok(
        {
            "access_token": outcome.token,
            "token_type": "Bearer",
            "expires_at": to_beijing_iso(outcome.expires_at),
            "user": outcome.user.to_payload(),
        }
    )


@router.post("/auth/refresh")
async def refresh(request: Request, response: Response):
    """refresh 轮换（同族继承）；已换发票被再次出示 → 整族撤销 + 审计（盗用信号）。

    五条口径写在一起，改一条要一起看：

    - **审计与撤销同一事务**：`RefreshReuseDetected` 抛出时撤销已 flush 未提交，这里补
      审计（和失败计数）后随本事务一起 commit；审计写失败则撤销一起回滚——宁可没撤成，
      不能撤了没账。
    - **只有 `rotated` 再出示算盗用**（分流在 `user_sessions._is_rotated_reuse`）：登出 /
      退出所有设备 / 改口令 / 停用之后的旧票只是凭证过期，回普通 401，不写疑似盗用审计。
      族已被撤干净后的重复重放同样回普通 401——但「撤干净」由 `_revoke_family_confirmed`
      的确认轮判定（`revoke_family` 单次撤到 0 行且新快照下族内确无活链），一次盗用只告警
      一次，按条数起阈值的告警才不被重复项污染；若确认轮发现并发插入的活后代，则视为首次
      重用、补撤并告警（评审 P1）。
    - **每个失败响应都清 Cookie**：靠 `RefreshRejected` / `RefreshRateLimited` 的
      `response_headers()` 带上清除头。在 `raise` 路径上，注入的 `response` 对象不会进
      最终响应（FastAPI 只在正常返回时合并它的头），所以必须挂在异常上，否则废票留在
      浏览器里被反复重放。
    - **失败按来源 IP 节流**：`auth_throttle` 独立预算（`_user_refresh_policy()`，
      `USER_REFRESH_IP_*`），超限回 429 + `Retry-After`（`RefreshRateLimited` 同样带清除头）。
      预检排在**票据判定之后**：锁定只拦无效 / 重放尝试，同出口 IP（NAT / CGNAT）上别人
      乱试不会让持有效票的用户静默续期失败（那会让前端把所有人踢回登录页）。没带 Cookie
      的空手请求不计数。重用分支的撤销与审计不管是否锁定都照常落库——锁定期内 attacker
      的族照撤。
    - **计数用 `defer_cleanup=True`**：走到 `record_failure` 时本 session 已有业务写入
      （撤销 / 审计），此时触发节流清扫会把半截事务 `commit()` 掉；清扫让给 login /
      register 那些「进路由尚无业务写入」的调用点（见 `SqlAuthThrottle`）。
    """
    plain = request.cookies.get(REFRESH_COOKIE_NAME, "").strip()
    if not plain:
        raise RefreshRejected(REFRESH_FAILED_MESSAGE)
    ip = (
        rate_limit_client_ip(
            request, trust_proxy_headers=trusts_forwarded_headers(request)
        )
        or "unknown"
    )
    ip_token = opaque_ip(ip, secret=settings.auth_throttle_ip_secret)
    throttle_key = user_refresh_ip_key(ip_token)
    now = now_utc()
    rejected: Exception | None = None
    cause: BaseException | None = None
    async with session_scope() as session:
        throttle = _auth_throttle(session, defer_cleanup=True)
        uc = RefreshUserSession(
            SqlUserSession(session),
            SqlIdentityRepository(session),
            jwt_secret=settings.user_jwt_secret,
            access_ttl_minutes=settings.user_access_ttl_minutes,
            refresh_ttl_days=settings.user_refresh_ttl_days,
        )
        try:
            issued = await uc.execute(refresh_token=plain)
        except RefreshReuseDetected as ev:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(ev.user_id),
                    action="auth.session.reuse_detected",
                    subject_type="user_session",
                    subject_id=str(ev.family_id),
                    result="rejected",
                    detail={
                        "family_id": str(ev.family_id),
                        "revoked_rows": ev.revoked_rows,
                        "live_rows": ev.live_rows,
                        "ip_token": ip_token,
                    },
                ),
            )
            locked = await throttle.locked_until(throttle_key, now=now)
            if locked is not None:
                rejected, cause = refresh_rate_limited_error(
                    "刷新过于频繁，请稍后再试", seconds_until(locked, now)
                ), ev
            else:
                await throttle.record_failure(
                    throttle_key, policy=_user_refresh_policy(), now=now
                )
                rejected, cause = RefreshRejected(REFRESH_FAILED_MESSAGE), ev
        except TokenError as exc:
            locked = await throttle.locked_until(throttle_key, now=now)
            if locked is not None:
                rejected, cause = refresh_rate_limited_error(
                    "刷新过于频繁，请稍后再试", seconds_until(locked, now)
                ), exc
            else:
                await throttle.record_failure(
                    throttle_key, policy=_user_refresh_policy(), now=now
                )
                rejected, cause = RefreshRejected(exc.message, detail=exc.detail), exc
    # 故意不在成功时 `clear(throttle_key)`：登录会清（成功证明这是本人），刷新不清——
    # 浏览器每 15 分钟自动刷一次，若刷成功就清零，同一 IP 上的攻击计数几乎永远攒不到
    # 上限，节流形同虚设。窗口自然过期即可（`auth_throttle_retention_hours` 负责清扫）。
    # 让 `session_scope()` 正常退出提交「撤销 + 审计 + 计数」，再抛错：在 `with` 里抛会
    # 回滚整个事务，重用检测的撤销与审计就一起丢了（正是上面那条承诺要防的）。
    if rejected is not None:
        raise rejected from cause
    response.set_cookie(value=issued.refresh_token, **_refresh_cookie_kwargs())
    return api_ok(
        {
            "access_token": issued.access_token,
            "token_type": "Bearer",
            "expires_at": to_beijing_iso(issued.access_expires_at),
        }
    )


def _session_id_of(payload: dict) -> UUID | None:
    """access JWT 的 `jti` → 会话行 id；口径与 `deps._ensure_access_session_live` 一致。

    非法 `jti` 必须转成 `TokenError`（`Unauthorized` 子类）而不是让 `UUID()` 的
    `ValueError` 往上冒：调用处的 `try` 只捕 `Unauthorized`，ValueError 会让登出变成
    500，而这里的正确行为是「access 不可用 → 幂等退到 refresh Cookie 支路」。
    不依赖 `user_from_token` 先把这一行拦下来——那条闸的顺序不属于本函数的契约。
    """
    raw = payload.get("jti")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return UUID(raw)
    except ValueError as exc:
        raise TokenError("登录已失效，请重新登录") from exc


@router.post("/auth/logout")
async def logout(request: Request, response: Response, body: LogoutBody | None = None):
    """登出：撤销当前刷新族（`all=true` 撤销该用户全部会话），并清 Cookie。

    两条凭证支路，判据都复用既有闸：

    - 带有效 access JWT：`user_from_token` 全量校验后撤其 `jti` 所在族；
    - JWT 已过期/已撤销（幂等重登出、或「登出前 access 恰好过期」）：退到
      refresh Cookie 支路——Cookie 本身就是族属证明，出示已撤销的票同样幂等成功。

    两条支路都没有 → 401（没有任何可撤的对象，也不接受匿名清场）。
    审计与撤销同一事务；原因只进审计 detail，不进日志明文。
    """
    all_sessions = bool(body.all) if body is not None else False
    plain = request.cookies.get(REFRESH_COOKIE_NAME, "").strip()
    token = extract_key(request)
    user_id: UUID | None = None
    session_id: UUID | None = None
    if token and token.count(".") == 2:
        try:
            user_ctx = await user_from_token(token)
            payload = decode_token(token, secret=settings.user_jwt_secret)
            user_id = user_ctx.user.id
            session_id = _session_id_of(payload)
        except Unauthorized:
            # access 已失效不是错误：继续试 Cookie 支路（登出要能幂等完成）。
            user_id = session_id = None
    channel = "access_token"
    async with session_scope() as session:
        uc = LogoutUserSession(SqlUserSession(session))
        if user_id is None and plain:
            issued_user = await uc.execute_from_cookie(
                refresh_plain=plain, all_sessions=all_sessions,
                jwt_secret=settings.user_jwt_secret,
            )
            if issued_user is None:
                raise TokenError("缺少有效登录凭证或刷新凭证", code="auth.missing_token")
            reason, rows, user_id = issued_user
            channel = "refresh_cookie"
        else:
            if user_id is None:
                raise TokenError("缺少有效登录凭证", code="auth.missing_token")
            reason, rows = await uc.execute(
                user_id=user_id, session_id=session_id, all_sessions=all_sessions
            )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user_id),
                action="auth.session.logout",
                subject_type="user_session",
                subject_id=str(session_id or user_id),
                result="success",
                detail={
                    "channel": channel,
                    "reason": reason,
                    "all_sessions": all_sessions,
                    "revoked_rows": rows,
                },
            ),
        )
        await session.commit()
    _clear_refresh_cookie(response)
    return api_ok({"revoked": rows})


@router.get("/auth/me")
async def me(user: UserDep):
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agents = await ListMyAgents(repo).execute(user.user.id)
    return api_ok({**user.to_payload(), "agent_count": len(agents)})


@router.post("/agent/heartbeat")
async def agent_heartbeat(request: Request, identity: AgentIdentityDep) -> dict:
    """listener 心跳（30s 一次）：落 bridge_channel.last_seen_at + 自报在跑的 run。

    body 可选（老版 listener 只发 endpoint），读不出来就当没带。
    `active_runs` 是本机正在跑的 `run_record.id` 列表：平台据此给这些 run 打
    `last_heartbeat_at`，reaper 用「心跳是否过期」判活（`docs/agent-bridge.md` §5）。
    `run_tokens` 是 `{run_id: 本轮累计 token}`（item 111 / S3）：落 `token_live`，
    让一轮跑 20 分钟的研究在收尾前也能看到进度；老 listener 不带它，行为不变。
    """
    body: dict = {}
    with contextlib.suppress(Exception):
        parsed = await request.json()
        body = parsed if isinstance(parsed, dict) else {}
    caps = body.get("capabilities")
    run_ids = _run_ids(body.get("active_runs"))
    tokens = _run_tokens(body.get("run_tokens"), run_ids)
    refresh_ack_at = _refresh_ack_of(body.get("model_catalog_refresh_ack_at"))
    now = now_utc()
    # 心跳与 run 存活写入必须同一事务：拆开会有一半成功一半失败的窗口。
    async with session_scope() as session:
        touched = await SqlRunHeartbeat(session).touch_runs(
            agent_id=identity.agent.id, run_ids=run_ids, now=now, tokens=tokens
        )
        # item 632：能力升级记录与心跳同事务（commit 由下面 `heartbeat()` 的 repo.commit
        # 一并提交）：首次只建基线、重复同版本幂等、A→B（含回滚）才写一条并发
        # `agent.capability_upgraded`（wake_agents=False，不额外唤醒/不占预算）。
        await RecordCapabilityUpgrades(
            SqlCapabilityUpgradeRepository(session),
            PublishEvent(SqlEventStore(session)),
        ).execute(
            agent_id=identity.agent.id,
            listener_version=str(body.get("version") or ""),
            skill_version=str(body.get("skill_version") or ""),
            observed_at=now,
        )
        payload = await heartbeat(
            SqlIdentityRepository(session),
            agent_id=identity.agent.id,
            endpoint=public_base(request),
            version=str(body.get("version") or ""),
            capabilities=[str(item) for item in caps] if isinstance(caps, list) else None,
            # item 199：本机技能包版本（listener 读 manifest.json 后自报）；老 listener
            # 不带这个字段，服务端按「不知道」处理，不会误判成落后。
            skill_version=str(body.get("skill_version") or ""),
            # item 621：本机只读摘要（未解记忆冲突路径 + 自建工具文件名清单）；老 listener
            # 不带，缺失按「保留上一次已知状态」处理，不会清空已有值。
            local_state=body.get("local_state"),
        )
        # item 551：记录 listener 已处理到的手动模型目录刷新请求，并取回仍待处理的请求
        # 时间戳（listener 下一次心跳据此决定是否空闲预检）。
        from app.agent.application.model_selection import heartbeat_model_refresh

        pending_refresh_at = await heartbeat_model_refresh(
            session, agent_id=identity.agent.id, ack_at=refresh_ack_at
        )
    from app.agent.application.chat_queue import advance_chat_queue_after_lifecycle

    await advance_chat_queue_after_lifecycle(identity.agent.id)
    return api_ok(
        {
            **payload,
            "touched_runs": touched,
            "model_catalog_refresh_at": pending_refresh_at,
        }
    )


def _refresh_ack_of(value: object) -> float | None:
    """防御式解析 `model_catalog_refresh_ack_at`：只认正有限数字，脏值当未确认。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    stamp = float(value)
    if not math.isfinite(stamp) or stamp <= 0:
        return None
    return stamp


def _run_ids(value: object) -> list[int]:
    """防御式解析 `active_runs`：不是 list 就当没传，脏值跳过而不是让整条心跳挂掉。"""
    if not isinstance(value, list):
        return []
    run_ids: list[int] = []
    for item in value:
        if isinstance(item, bool):
            continue
        try:
            run_ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return run_ids


def _run_tokens(value: object, run_ids: list[int]) -> dict[int, int]:
    """解析 `run_tokens`（`{run_id: 累计 token}`，item 111 / S3）。

    **只认本次 `active_runs` 里的 run**：心跳不该给一个没报活的 run 写进度，
    否则客户端时间漂移会污染别的会话的数字。负数与非整数一律丢掉（宁可少报）。
    """
    if not isinstance(value, dict) or not run_ids:
        return {}
    allowed = set(run_ids)
    tokens: dict[int, int] = {}
    for raw_id, raw_tokens in value.items():
        try:
            run_id = int(str(raw_id).strip())
        except (TypeError, ValueError):
            continue
        if run_id not in allowed or isinstance(raw_tokens, bool):
            continue
        try:
            count = int(raw_tokens)
        except (TypeError, ValueError):
            continue
        if count > 0:
            tokens[run_id] = count
    return tokens


@router.get("/my/agents")
async def my_agents(
    user: UserDep,
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
    include_deleted: bool = Query(False, description="是否连软删的一起列（默认只看活着的）"),
    status: Literal["", "all", "active", "paused", "disabled", "deleted"] = Query(
        "",
        description=(
            "运营状态筛选：active/paused/disabled 只列未删除的该状态；"
            "deleted 只列已删除；all 连已删除一起列。留空沿用 include_deleted"
        ),
    ),
):
    """我的 agent（分页）：归属过滤在 SQL 里，别人的 agent 不会出现在任何一页。

    软删的 agent 默认不出现；带 `include_deleted=true` 时一并返回，前端据此显示
    「已删除」徽章并允许进详情页看历史。`status` 是前端筛选按钮组的口径：
    「运营状态」与「是否已删除」是两个独立维度，`deleted` 不并进 disabled。
    """
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        result = await ListMyAgentsPage(repo).execute(
            user.user.id,
            page=page,
            page_size=page_size,
            include_deleted=include_deleted,
            status=status or None,
        )
        items = list(result.fact["items"])
        presence = await presence_map(repo, [item["agent_id"] for item in items])
    for item in items:
        item.update(presence.get(item["agent_id"], {"online": False, "last_seen_at": None}))
    return api_ok(result.fact)


@router.post("/my/agents")
async def create_my_agent(user: UserDep, body: MyAgentBody):
    """用户在自己的号下建 agent（归属当前用户，别的用户看不见）。"""
    async with session_scope() as session:
        agent = await CreateAgent(
            SqlIdentityRepository(session),
            SqlEventStore(session),
            SqlRoleCatalog(session),
            workspace_seed=RoleWorkspaceSeeder(SqlAgentRepository(session)),
        ).execute(
            name=body.name,
            role=body.role,
            playbook_id=body.playbook_id,
            max_position_pct=body.max_position_pct,
            max_gross_pct=body.max_gross_pct,
            max_daily_loss_pct=body.max_daily_loss_pct,
            max_trades_per_day=body.max_trades_per_day,
            owner_user_id=user.user.id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.create",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={
                    "name": agent.name,
                    "role": agent.role,
                    "playbook_id": agent.playbook_id,
                },
            ),
        )
        await session.commit()
    return api_ok(agent_payload(agent))


@router.get("/my/agents/{agent_id}")
async def get_my_agent(user: UserDep, agent_id: UUID):
    """详情：基础信息 + 在线状态 + 历史数据摘要（完整时间线走 `/history`）。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        # 归属校验在 SQL 里：不是自己的 id 直接 404，不泄露存在性
        agent = await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)
        presence = await presence_map(repo, [agent.id])
        summary = await GetAgentHistorySummary(SqlAgentHistoryRepository(session)).execute(agent.id)
        # 出网开关（片 D）：每个 agent 一行配置（scope=agent id），缺行=开。
        # 写入口是下面的 `PUT /my/agents/{id}/web-access`。
        allow_web = await is_web_allowed(session, agent.id)
        permission_mode = await get_permission_mode(session, agent.id)
    payload = agent_payload(agent)
    payload.update(presence.get(agent.id, {"online": False, "last_seen_at": None}))
    payload["allow_web"] = allow_web
    payload["permission_mode"] = permission_mode_state(agent.engine, permission_mode)
    payload["history_summary"] = {
        "total": summary.total,
        "latest_at": to_beijing_iso(summary.latest_at) if summary.latest_at is not None else None,
    }
    return api_ok(payload)


@router.get("/my/agents/{agent_id}/capability-upgrades")
async def my_agent_capability_upgrades(user: UserDep, agent_id: UUID):
    """该 agent 的平台能力升级记录（skill / listener 版本变化，只读；不含首次基线）。

    归属校验在 SQL 里：不是自己的 id 直接 404，不泄露存在性；不返回路径/环境变量/密钥。
    """
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agent = await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)
        items = await ListCapabilityUpgrades(
            SqlCapabilityUpgradeRepository(session)
        ).execute(agent_id=agent.id)
    return api_ok({"agent_id": str(agent.id), "items": items, "count": len(items)})


@router.get("/my/agents/{agent_id}/tools")
async def my_agent_tools(user: UserDep, agent_id: UUID):
    """我这个 agent 的 MCP 工具清单（只读，工具全放开 · S1）。

    口径与 MCP `tools/list` 一致：全部已注册工具都列出、每项 `visible=true`，不再按
    角色能力过滤。`strategy_config_granted` 恒为 true（字段保留给前端旧版本，S4 再删）。
    看到不等于放开：下单仍受角色闸门与账户归属两道代码检查。
    """
    # 延迟导入：mcp_server 会拉起全部工具模块，模块级导入会和 api 层成环。
    from app.agent.api.mcp_server import registered_tools

    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        # 归属校验在 SQL 里：不是自己的 id 直接 404，不泄露存在性
        agent = await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)
        gate = await SqlRoleCatalog(session).role_gate(agent.role)
        channels = await repo.list_channels([agent_id], kind="listener")

    local = local_state_summary(getattr(channels.get(agent_id), "local_state", None))
    role_capabilities = list(gate.capabilities) if gate is not None else ["*"]
    trading_enabled = gate.trading_enabled if gate is not None else True
    override = (
        list(agent.capabilities_override)
        if agent.capabilities_override is not None
        else None
    )
    capabilities = effective_capabilities(tuple(role_capabilities), override)
    tools = [{**tool_item(tool), "visible": True} for tool in registered_tools()]
    return api_ok(
        {
            "agent_id": agent_id,
            "role": agent.role,
            "trading_enabled": trading_enabled,
            "capabilities": list(capabilities),
            "capabilities_source": "agent" if override is not None else "role",
            "strategy_config_granted": True,
            "counts": {
                "registered": len(tools),
                "visible": len(tools),
                "hidden": 0,
            },
            "tools": tools,
            # item 621：本机 `tools/` 自建工具（listener 心跳自报的文件名/大小/时间，只读展示，
            # 服务端不下载、不执行）；老 listener 还没报过时为空列表 + reported_at=null。
            "local_tools": local["local_tools"],
            "local_tools_reported_at": local["local_state_reported_at"],
        }
    )


async def _owner_account_screen(
    *,
    user: UserDep,
    agent_id: UUID,
    body: OwnerAccountScreenBody,
    explain: bool,
    request: Request,
):
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        constraints = await rules_uc.screen_constraints_for_account(
            repo, agent_id=owned, account_id=body.account_id
        )
        screen = screen_query_for_request(
            request, repo.session, constraints=constraints
        )
        result = await (screen.explain(body.query) if explain else screen.execute(body.query))
        payload = result.to_dict()
        fact = dict(payload.get("fact") or {})
        account = await repo.get_account(body.account_id)
        fact["account_context"] = {
            "agent_id": str(owned),
            "account_id": str(body.account_id),
            "account_name": account.name if account else "",
            "constraints_applied": len(constraints),
            "rule_ids": [item.rule_id for item in constraints],
        }
        payload = {**payload, "fact": fact}
        trading = getattr(request.app.state, "trading", None)
        scene_memory = getattr(trading, "scene_memory", None)
        if scene_memory is not None:
            raw_day = fact.get("trade_date")
            if isinstance(raw_day, date):
                day = raw_day
            elif raw_day:
                day = date.fromisoformat(str(raw_day)[:10])
            else:
                day = now_cn().date()
            codes = [
                str(item.get("code"))
                for item in fact.get("items") or []
                if str(item.get("code") or "").strip()
            ]
            prep = await run_screen_preparation_checks(
                scene_memory,
                agent_id=owned,
                codes=codes,
                today=day,
                now=now_cn(),
                limit_up_history=SqlLimitUpHistoryMarket(repo.session),
                scope={"account": str(body.account_id)},
            )
            if prep is not None:
                if any(
                    prep.get(key)
                    for key in ("checks", "reminders", "suggestions", "constraints", "error")
                ):
                    await audit_record(
                        repo.session,
                        AuditRecord(
                            actor_type="owner",
                            actor_id=str(user.user.id),
                            action="memory.scene_prepare",
                            subject_type="agent_scene",
                            subject_id=SCENE_SCREEN,
                            result="success",
                            detail=scene_audit_detail(
                                prep, agent_id=owned, scene=SCENE_SCREEN, automatic=True
                            ),
                        ),
                    )
                    await repo.commit()
                fact["scene_memory"] = prep
        return api_ok(payload)


@router.post("/my/agents/{agent_id}/screen/query")
async def my_agent_screen_query(
    user: UserDep, agent_id: UUID, body: OwnerAccountScreenBody, request: Request
):
    """owner 端选股：自动应用作用到所选绑定账户的已启用买入必要条件（排序分页前过滤）。"""
    return await _owner_account_screen(
        user=user, agent_id=agent_id, body=body, explain=False, request=request
    )


@router.post("/my/agents/{agent_id}/screen/explain")
async def my_agent_screen_explain(
    user: UserDep, agent_id: UUID, body: OwnerAccountScreenBody, request: Request
):
    """owner 端选股解释：展示必要条件的命中/不符合/待核实原因与排除诊断。"""
    return await _owner_account_screen(
        user=user, agent_id=agent_id, body=body, explain=True, request=request
    )


@router.get("/my/agents/{agent_id}/rules")
async def my_agent_rules(user: UserDep, agent_id: UUID):
    """这个 agent 自己设的交易规则（`rule_add` 那套下单前硬约束）。

    与账户规则（`/my/accounts/{id}/rules`，owner 可改）分工不同：这里读的是 agent
    复盘出来的纪律，owner 只看不改——改由 agent 自己 `rule_add` / `rule_remove`，
    否则「谁定的纪律谁负责」会被 owner 的鼠标冲掉。不是自己的 agent 一律 404。
    """
    async with session_scope() as session:
        # 归属校验在 SQL 里：不是自己的 id 直接 404，不泄露存在性
        agent = await GetMyAgent(SqlIdentityRepository(session)).execute(
            user.user.id, agent_id, include_deleted=True
        )
    async with trading_repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=agent.id)
    return api_ok({"agent_id": agent.id, **rules_uc.rules_payload(rules)})


class OwnerRuleBody(BaseModel):
    """owner 自己确认的一条硬约束（source=owner）。

    与 agent 自己 `rule_add` 的规则分开记来源：owner 只能改/撤自己设的，
    agent 复盘出来的纪律 owner 仍只看不改（「谁定的纪律谁负责」）。
    """

    model_config = ConfigDict(extra="forbid")

    rule_type: str = Field(..., min_length=1, max_length=64)
    params: dict = Field(default_factory=dict)
    note: str = Field("", max_length=200)


class OwnerAccountScreenBody(BaseModel):
    """owner 在选股页选定自己的 agent + 已绑定账户后发起的查询（只应用该账户约束）。"""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    query: dict


class OwnerRulePatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    params: dict | None = None
    enabled: StrictBool | None = None
    note: str | None = Field(None, max_length=200)


async def _require_owned_agent(user: UserDep, agent_id: UUID) -> UUID:
    """规则写入口的归属校验：不是自己的 agent 一律 404（不泄露存在性）。"""
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id, include_deleted=True)
    return agent.id


def _rule_audit(
    *, user: UserDep, action: str, rule: rules_uc.TradeRule, detail: dict
) -> AuditRecord:
    return AuditRecord(
        actor_type="owner",
        actor_id=user.username,
        action=action,
        subject_type="trade_rule",
        subject_id=str(rule.id),
        result="success",
        detail={"agent_id": str(rule.agent_id), "rule_type": rule.rule_type.value, **detail},
    )


@router.post("/my/agents/{agent_id}/rules")
async def my_agent_rule_add(user: UserDep, agent_id: UUID, body: OwnerRuleBody):
    """owner 确认一条作用范围明确的硬约束（如「近 60 个已结束交易日收盘涨停才可买入」）。

    立即生效：下一次买入（直买/加仓/改单）按该规则复核，卖出不受影响。
    `params.account_ids` 必填非空，只能填该 agent 当前绑定的账户；空范围不生效。
    """
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        rule = await rules_uc.add_rule(
            repo,
            agent_id=owned,
            rule_type=body.rule_type,
            params=body.params,
            note=body.note,
            source="owner",
        )
        await audit_record(
            repo.session,
            _rule_audit(
                user=user,
                action="rule_add",
                rule=rule,
                detail={"params": rule.params, "note": rule.note, "source": rule.source},
            ),
        )
        await repo.commit()
    return api_ok(rule.to_payload())


@router.patch("/my/agents/{agent_id}/rules/{rule_id}")
async def my_agent_rule_update(
    user: UserDep, agent_id: UUID, rule_id: int, body: OwnerRulePatchBody
):
    """改参数 / 启停 / 备注。只能改 owner 自己设的规则；agent 自设规则只读。"""
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        rule = await rules_uc.update_rule(
            repo,
            agent_id=owned,
            rule_id=rule_id,
            params=body.params,
            enabled=body.enabled,
            note=body.note,
            require_source="owner",
        )
        await audit_record(
            repo.session,
            _rule_audit(
                user=user,
                action="rule_update",
                rule=rule,
                detail={
                    "params": rule.params,
                    "enabled": rule.enabled,
                    "note": rule.note,
                },
            ),
        )
        await repo.commit()
    return api_ok(rule.to_payload())


@router.delete("/my/agents/{agent_id}/rules/{rule_id}")
async def my_agent_rule_remove(user: UserDep, agent_id: UUID, rule_id: int):
    """撤销 owner 自己设的约束（只删 source=owner；agent 纪律仍由 agent 自己维护）。"""
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        rule = await rules_uc.remove_rule(
            repo, agent_id=owned, rule_id=rule_id, require_source="owner"
        )
        await audit_record(
            repo.session,
            _rule_audit(
                user=user,
                action="rule_remove",
                rule=rule,
                detail={"params": rule.params, "source": rule.source},
            ),
        )
        await repo.commit()
    return api_ok({"rule_id": rule_id, "removed": True})


class OwnerDisciplineCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(None, min_length=1, max_length=64)
    kind: Literal["review_suggestion", "core_reminder", "check_habit", "active_constraint"]
    title: str = Field(..., min_length=1, max_length=2000)
    scenes: list[Literal["screen", "buy", "review"]] = Field(..., min_length=1, max_length=3)
    reason: str = Field("", max_length=2000)
    counterexample: str = Field("", max_length=2000)
    evidence: list[str] = Field(default_factory=list, max_length=20)
    check: str | None = None
    check_params: dict[str, int] = Field(default_factory=dict)
    rule_id: str | None = None
    supersedes: list[str] = Field(default_factory=list, max_length=20)
    expires_on: date | None = None
    source_ref: str = Field("", max_length=2000)
    invalid_when: str = Field("", max_length=2000)
    confidence: float | None = None
    counterexamples: list[str] = Field(default_factory=list, max_length=20)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    scope: dict[str, str] = Field(default_factory=dict)


class OwnerDisciplinePatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: (
        Literal["review_suggestion", "core_reminder", "check_habit", "active_constraint"] | None
    ) = None
    title: str | None = Field(None, min_length=1, max_length=2000)
    scenes: list[Literal["screen", "buy", "review"]] | None = Field(
        None, min_length=1, max_length=3
    )
    reason: str | None = Field(None, max_length=2000)
    counterexample: str | None = Field(None, max_length=2000)
    evidence: list[str] | None = Field(None, max_length=20)
    check: str | None = None
    check_params: dict[str, int] | None = None
    rule_id: str | None = None
    supersedes: list[str] | None = Field(None, max_length=20)
    expires_on: date | None = None
    status: Literal["active", "withdrawn", "rejected"] | None = None
    invalid_when: str | None = Field(None, max_length=2000)
    confidence: float | None = None
    counterexamples: list[str] | None = Field(None, max_length=20)
    evidence_refs: list[str] | None = Field(None, max_length=20)
    scope: dict[str, str] | None = None
    confirmation_level: Literal["owner_confirmed", "user_explicit"] | None = None


class OwnerDisciplineFeedbackBody(BaseModel):
    """owner 记录过程证据/反例、清除反例或直接纠正已确认习惯。"""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["evidence", "counterexample", "cleared_counterexample", "correction"]
    summary: str = Field("", max_length=2000)
    counterexample: str = Field("", max_length=2000)
    clear_all: bool = False
    correction: str = Field("", max_length=2000)
    run_id: str = Field("", max_length=200)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    confidence: float | None = None
    patch: dict | None = None


def _discipline_audit(
    *, user: UserDep, action: str, agent_id: UUID, item: dict, detail: dict | None = None
) -> AuditRecord:
    return AuditRecord(
        actor_type="owner",
        actor_id=user.username,
        action=action,
        subject_type="agent_discipline",
        subject_id=str(item["id"]),
        result="success",
        detail={
            "agent_id": str(agent_id),
            "kind": item["kind"],
            "title": item["title"],
            "version": item["version"],
            "status": item["status"],
            "source": item["source"],
            **(detail or {}),
        },
    )


def _check_rule_ref(rule_ids: set[str]):
    def check(rule_id: str) -> None:
        if str(rule_id) not in rule_ids:
            raise InvalidArgument(
                "rule_id 不存在或不属于该 agent 的规则", code="discipline.bad_rule_ref"
            )

    return check


@router.get("/my/agents/{agent_id}/disciplines")
async def my_agent_disciplines(user: UserDep, agent_id: UUID):
    """核心提醒 / 检查习惯 / 有效约束 / 复盘建议，附最近复核结果与引用规则状态。"""
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=owned)
    async with session_scope() as session:
        fact = await ListDisciplines(SqlAgentRepository(session)).execute(owned)
        logs = []
        for action in ("memory.scene_prepare", "memory.prepare_check"):
            logs.extend(
                await list_audit(session, action=action, detail_agent_id=str(agent_id), limit=200)
            )
    logs = [log for log in logs if str((log.get("detail") or {}).get("agent_id")) == str(owned)]
    fact = diagnose_disciplines(fact, rules=rules, audit_logs=logs)
    return api_ok({"agent_id": owned, **fact})


@router.post("/my/agents/{agent_id}/disciplines")
async def my_agent_discipline_create(
    user: UserDep, agent_id: UUID, body: OwnerDisciplineCreateBody
):
    """授权用户新建核心提醒 / 检查习惯 / 有效约束（明确条件第一次生效即执行）。"""
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=owned)
    rule_ids = {str(r.id) for r in rules}
    payload = body.model_dump()
    if body.id is None:
        payload.pop("id", None)
    async with session_scope() as session:
        item = await CreateDiscipline(SqlAgentRepository(session)).execute(
            owned,
            payload,
            actor=user.username,
            rule_id_check=_check_rule_ref(rule_ids),
        )
        await audit_record(
            session,
            _discipline_audit(
                user=user,
                action="discipline.update",
                agent_id=owned,
                item=item,
                detail={"created": True, "rule_id": item.get("rule_id")},
            ),
        )
        await session.commit()
    return api_ok(item)


@router.patch("/my/agents/{agent_id}/disciplines/{item_id}")
async def my_agent_discipline_update(
    user: UserDep, agent_id: UUID, item_id: str, body: OwnerDisciplinePatchBody
):
    """确认/升级/改范围/撤销：旧版本保留在修订记录，撤销写 tombstone 防复活。"""
    owned = await _require_owned_agent(user, agent_id)
    async with trading_repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=owned)
    rule_ids = {str(r.id) for r in rules}
    patch = body.model_dump(exclude_unset=True)
    async with session_scope() as session:
        item = await UpdateDiscipline(SqlAgentRepository(session)).execute(
            owned,
            item_id,
            patch,
            actor=user.username,
            rule_id_check=_check_rule_ref(rule_ids),
        )
        action = {
            "withdrawn": "discipline.withdraw",
            "rejected": "discipline.reject",
        }.get(item["status"], "discipline.update")
        await audit_record(
            session,
            _discipline_audit(
                user=user,
                action=action,
                agent_id=owned,
                item=item,
                detail={"changed": sorted(patch.keys()), "rule_id": item.get("rule_id")},
            ),
        )
        await session.commit()
    return api_ok(item)


@router.delete("/my/agents/{agent_id}/disciplines/{item_id}")
async def my_agent_discipline_withdraw(user: UserDep, agent_id: UUID, item_id: str):
    """撤销一条纪律/习惯：写更高版本的 withdrawn 记录，旧笔记/摘要不能让它复活。"""
    owned = await _require_owned_agent(user, agent_id)
    async with session_scope() as session:
        item = await UpdateDiscipline(SqlAgentRepository(session)).execute(
            owned, item_id, {"status": "withdrawn"}, actor=user.username
        )
        await audit_record(
            session,
            _discipline_audit(
                user=user,
                action="discipline.withdraw",
                agent_id=owned,
                item=item,
                detail={"changed": ["status"]},
            ),
        )
        await session.commit()
    return api_ok(item)


@router.post("/my/agents/{agent_id}/disciplines/{item_id}/feedback")
async def my_agent_discipline_feedback(
    user: UserDep,
    agent_id: UUID,
    item_id: str,
    body: OwnerDisciplineFeedbackBody,
):
    """记录运行/检查证据、反例，清除反例或直接纠正已确认习惯（都留版本与审计）。"""
    owned = await _require_owned_agent(user, agent_id)
    async with session_scope() as session:
        item = await RecordDisciplineFeedback(SqlAgentRepository(session)).execute(
            owned,
            item_id,
            body.model_dump(),
            actor=user.username,
            actor_type="owner",
        )
        await audit_record(
            session,
            _discipline_audit(
                user=user,
                action="discipline.feedback",
                agent_id=owned,
                item=item,
                detail={
                    "outcome": item["outcome"],
                    "run_id": body.run_id,
                    "effective_after": item["effective_after"],
                    "confidence": item["confidence"],
                    "counterexamples_count": len(item.get("counterexamples") or []),
                },
            ),
        )
        await session.commit()
    return api_ok(item)


@router.get("/my/agents/{agent_id}/history")
async def my_agent_history(
    user: UserDep,
    agent_id: UUID,
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
):
    """历史时间线（运行账 + 相关事件，时间倒序，后端分页）。

    数据只来自已持久化的 `run_record` / `event`；没有记录时返回空列表，不补 0、不伪造。
    """
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)  # 别人的 agent → 404
        result = await ListAgentHistory(SqlAgentHistoryRepository(session)).execute(
            agent_id, page=page, page_size=page_size
        )
    return api_ok(result.fact)


@router.get("/my/activity")
async def my_activity(
    user: UserDep,
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
    agent_id: Annotated[UUID | None, Query(description="只看某个 agent 的活动；不在名下 → 404")] = None,
    category: str | None = Query(
        None, description="trade / market / risk / plan / memory / system，不传=全部"
    ),
):
    """我名下**全部** agent 的活动流（唤醒 / 笔记 / 计划 / 议程），时间倒序、后端分页。

    与 `GET /activity`（agent 通道，只看自己）并存：这里按登录用户聚合，每条带
    `agent_id` / `agent_name`，前端据此切换事件链路。`agent_id` 不在名下时 404——
    不泄露「这个 agent 存在但不属于你」（防枚举）。
    """
    async with session_scope() as session:
        identity_repo = SqlIdentityRepository(session)
        agents = await ListMyAgents(identity_repo).execute(user.user.id, include_deleted=True)
        if agent_id is not None and all(agent.id != agent_id for agent in agents):
            raise NotFound("agent 不存在", code="agent.not_owned")
        result = await ListMyActivity(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(
            agents=[(agent.id, agent.name) for agent in agents],
            agent_id=agent_id,
            page=page,
            page_size=page_size,
            category=category,
        )
    return api_ok(result.fact)


@router.get("/my/agents/{agent_id}/events")
async def my_agent_events(
    user: UserDep,
    agent_id: UUID,
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
    category: str | None = Query(
        None, description="trade / market / risk / plan / memory / system，不传=全部"
    ),
):
    """它的事件时间线（下单、风控拦截、比赛状态、owner 指令…），时间倒序分页。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)  # 别人的 agent → 404
        result = await ListAgentEvents(SqlAgentEventRepository(session)).execute(
            agent_id, page=page, page_size=page_size, category=category
        )
    return api_ok(result.fact)


@router.get("/my/agents/{agent_id}/actions")
async def my_agent_actions(
    user: UserDep,
    agent_id: UUID,
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
):
    """它每一轮干了什么：唤醒源事件、耗时、结果、这一轮落下的笔记/计划/议程。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)
        result = await ListAgentActions(SqlAgentActionRepository(session)).execute(
            agent_id, page=page, page_size=page_size
        )
    return api_ok(result.fact)


@router.get("/my/agents/{agent_id}/notes")
async def my_agent_notes(
    user: UserDep,
    agent_id: UUID,
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
):
    """日记（`note`）：它自己写下的判断，标题 + 论点 + 论据 + 置信度。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)
        result = await ListAgentNotes(SqlAgentRepository(session)).execute(
            agent_id, page=page, page_size=page_size
        )
    return api_ok(result.fact)


@router.get("/my/agents/{agent_id}/memory")
async def my_agent_memory(user: UserDep, agent_id: UUID):
    """记忆快照：当前立场 + 未收尾计划 + 议程（未结的 + 最近收尾的）+ 笔记条数。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        await GetMyAgent(repo).execute(user.user.id, agent_id, include_deleted=True)
        result = await GetAgentMemory(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(agent_id)
    return api_ok(result.fact)


@router.get("/my/agents/{agent_id}/memory/files")
async def my_agent_memory_files(user: UserDep, agent_id: UUID):
    """Owner 只读服务端快照清单；listener 本地文件尚未上报。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(user.user.id, agent_id, include_deleted=True)
        listing = await ListMemoryFiles(
            SqlAgentRepository(session),
            digests=SqlSessionDigestRepository(session),
            owner_user_id=user.user.id,
        ).execute(agent_id)
    return api_ok({
        **listing,
        "items": [
            {key: value for key, value in item.items() if key != "content"}
            | {"source": "server"}
            for item in listing["items"]
        ],
    })


@router.get("/my/agents/{agent_id}/memory/file")
async def my_agent_memory_file(user: UserDep, agent_id: UUID, path: str = Query(...)):
    """Owner 按路径预览完整快照；先校验归属，不读取 listener 本机文件。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(user.user.id, agent_id, include_deleted=True)
        file = await ReadMemoryFile(
            SqlAgentRepository(session),
            digests=SqlSessionDigestRepository(session),
            owner_user_id=user.user.id,
        ).execute(agent_id, path)
    return api_ok({**file, "source": "server"})


@router.get("/my/agents/{agent_id}/memory/graph")
async def my_agent_memory_graph(
    user: UserDep,
    agent_id: UUID,
    status: Literal["active", "archived", "outdated", "superseded"] | None = Query(
        None, description="按状态过滤；缺省全部"
    ),
):
    """Owner 记忆图谱：主题节点 + `[[link]]`/related 互引边 + 标签聚合（只读，不含正文）。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(user.user.id, agent_id, include_deleted=True)
        fact = await GetMemoryGraph(SqlAgentRepository(session)).execute(
            agent_id, status=status
        )
    return api_ok(fact)


@router.get("/my/agents/{agent_id}/session/search")
async def my_agent_session_search(
    user: UserDep,
    agent_id: UUID,
    q: Annotated[str, Query(min_length=1, max_length=200, description="原话关键词，子串匹配")],
    scope: Annotated[Literal["private", "room"], Query(description="私聊 / 群聊房间")] = "private",
    room_id: Annotated[int | None, Query(ge=1)] = None,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
    role: Annotated[Literal["user", "agent"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    context: Annotated[int, Query(ge=0, le=2)] = 1,
):
    """Owner 在自己名下这个 agent 的可见对话里按原话检索（片段，不返回全文）。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(
            user.user.id, agent_id, include_deleted=True
        )
        fact = await SearchConversations(
            SqlSessionDigestRepository(session)
        ).execute(
            agent_id,
            owner_user_id=user.user.id,
            q=q,
            scope=scope,
            room_id=room_id,
            since=since,
            until=until,
            role=role,
            limit=limit,
            offset=offset,
            context=context,
        )
    return api_ok(fact)


@router.get("/my/agents/{agent_id}/memory/digests")
async def my_agent_memory_digests(
    user: UserDep,
    agent_id: UUID,
    line: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """会话摘要水位与索引（只读；正文用 `/memory/digest?path=` 按需取）。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(
            user.user.id, agent_id, include_deleted=True
        )
        fact = await ListSessionDigests(
            SqlSessionDigestRepository(session)
        ).execute(
            agent_id,
            line=line,
            limit=limit,
            owner_user_id=user.user.id,
            enforce_room_access=True,
        )
    return api_ok(fact)


@router.get("/my/agents/{agent_id}/memory/digest")
async def my_agent_memory_digest(user: UserDep, agent_id: UUID, path: str = Query(...)):
    """按路径预览一份会话摘要正文 + 它的来源区间（只读，先校验归属）。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(
            user.user.id, agent_id, include_deleted=True
        )
        fact = await ReadSessionDigest(
            SqlSessionDigestRepository(session),
            SqlAgentRepository(session),
            owner_user_id=user.user.id,
        ).execute(agent_id, path)
    return api_ok(fact)


class DoneMyAgendaBody(BaseModel):
    """收尾议程。`result_claim` 是 owner 现写的一句结论：

    传了就记成这个 agent 的一条 `note` 再回填 `result_note_id`（用户端没有单独的建 note 接口，
    两步放在一个请求里才不会出现「note 写了但议程没关」的半截状态）。
    传 `result_note_id` 则直接挂已有的 note（必须属于这个 agent）。
    """

    result_note_id: int | None = None
    result_claim: str | None = Field(None, max_length=2000)


OWNER_AGENDA_NOTE_EVIDENCE = "owner 在记忆页收尾议程时补记（无外部证据）"


@router.post("/my/agents/{agent_id}/agenda/{agenda_id}/done")
async def done_my_agenda(
    user: UserDep, agent_id: UUID, agenda_id: int, body: DoneMyAgendaBody
):
    """owner 手动收尾一条议程：pending/due → done，重复调用幂等。

    「标记完成」是 owner 的兜底动作：agent 自己该在 `agenda_done` 里收尾，
    它忘了就先由人补上，别让一条做完的事永远挂在未结议程里。
    """
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(user.user.id, agent_id)
        repo = SqlAgentRepository(session)
        result_note_id = body.result_note_id
        claim = (body.result_claim or "").strip()
        if claim:
            if result_note_id is not None:
                raise InvalidArgument("result_claim 和 result_note_id 只能给一个")
            # 先钉归属再落 note：别人的议程一律 404，不因为多写一句话就泄露存在性
            agenda = await repo.get_agenda(agenda_id)
            if agenda is None or agenda.agent_id != agent_id:
                raise NotFound("议程不存在", detail={"agenda_id": agenda_id})
            # 已收尾的直接幂等返回：重复点击别再多写一条没人挂的 note
            if agenda.status != AgendaStatus.DONE:
                note = await WriteNote(repo).execute(
                    agent_id=agent_id,
                    subject=f"议程收尾：{agenda.question}"[:200],
                    claim=claim,
                    evidence=OWNER_AGENDA_NOTE_EVIDENCE,
                    confidence=1.0,
                )
                result_note_id = note["note_id"]
        fact = await CloseAgenda(repo).execute(
            agent_id=agent_id, agenda_id=agenda_id, result_note_id=result_note_id
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="agenda.done",
                subject_type="agenda",
                subject_id=str(agenda_id),
                result="success",
                detail={
                    "agent_id": agent_id,
                    "result_note_id": fact["result_note_id"],
                    "changed": fact["changed"],
                },
            ),
        )
        await session.commit()
    return api_ok(fact)


class OwnerCalendarEntryBody(BaseModel):
    """owner 在日历上给 agent 留一件事（item 127）。

    `due_at` 必须带时区（+08:00 或 UTC），且必须晚于现在、最远 30 天——校验在用例里
    （`AddOwnerAgenda`），这里只做长度与形状的守门。`wake=true` 时到点由既有调度器投
    `agent.agenda_due` 真实叫醒它；`false` 只留一条当天可见的提醒。
    """

    title: str = Field(..., min_length=1, max_length=40)
    body: str | None = Field(None, max_length=2000)
    due_at: datetime
    wake: bool = True


@router.post("/my/agents/{agent_id}/calendar/entries")
async def create_my_agent_calendar_entry(
    user: UserDep, agent_id: UUID, body: OwnerCalendarEntryBody
):
    """给自己名下 agent 留一件事：落 `agenda_item`（`created_by=owner:{user_id}`）。

    幂等：同一 owner / 同一 agent / 同一 `due_at` / 同一 title 重复提交命中已有未结
    事项，返回 `created=false`，不会变成两次唤醒（前端重试、双击都安全）。
    """
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(user.user.id, agent_id)
        fact = await AddOwnerAgenda(SqlAgentRepository(session)).execute(
            agent_id=agent_id,
            owner_user_id=user.user.id,
            title=body.title,
            body=body.body,
            due_at=body.due_at,
            wake=body.wake,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="calendar.entry_create",
                subject_type="agenda",
                subject_id=str(fact["agenda_id"]),
                result="success",
                detail={
                    "agent_id": agent_id,
                    "due_at": fact["due_at"],
                    "wake": fact["wake"],
                    "created": fact["created"],
                },
            ),
        )
        await session.commit()
    return api_ok(fact)


@router.delete("/my/agents/{agent_id}/calendar/entries/{agenda_id}")
async def delete_my_agent_calendar_entry(user: UserDep, agent_id: UUID, agenda_id: int):
    """撤掉自己留的事项。agent 自己写的议程不归 owner 删（403），别人的 agent 404。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(user.user.id, agent_id)
        fact = await DeleteOwnerAgenda(SqlAgentRepository(session)).execute(
            agent_id=agent_id, owner_user_id=user.user.id, agenda_id=agenda_id
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="calendar.entry_delete",
                subject_type="agenda",
                subject_id=str(agenda_id),
                result="success",
                detail={"agent_id": agent_id, "title": fact["title"]},
            ),
        )
        await session.commit()
    return api_ok(fact)


class SetMyAgentStatusBody(BaseModel):
    """启停用：只允许 active ↔ paused（彻底停用走删除接口）。"""
    status: str = Field(..., pattern="^(active|paused)$")


@router.post("/my/agents/{agent_id}/status")
async def set_my_agent_status(user: UserDep, agent_id: UUID, body: SetMyAgentStatusBody):
    """暂停 / 恢复唤醒。

    暂停不是删除：凭据、记忆、笔记、计划、历史、比赛报名全保留，只是不再被唤醒；
    已进队列的事件不丢，恢复后照常补送（`shared/events` 认领口按 status 过滤）。
    """
    async with session_scope() as session:
        agent = await SetMyAgentStatus(SqlIdentityRepository(session)).execute(
            user.user.id, agent_id, body.status
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.status",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"status": agent.status.value},
            ),
        )
        await session.commit()
    if agent.status.value == "active":
        from app.agent.application.chat_queue import advance_chat_queue_after_lifecycle

        await advance_chat_queue_after_lifecycle(agent_id)
    return api_ok(agent_payload(agent))


class UpdateMyAgentBody(BaseModel):
    """局部更新：只改传了的字段；mandate 改了立即生效（agent 下次唤醒读到新边界）。"""

    name: str | None = Field(None, min_length=1, max_length=64)
    role: str | None = Field(None, max_length=64)
    playbook_id: int | None = Field(None, description="主打法 id；null 表示不指定")
    additional_playbook_ids: list[int] | None = Field(
        None,
        description=(
            "附加打法 id 数组；传了就整组替换，null / [] 表示清空，不传表示不改。"
            "主打法不能同时出现在这里（服务层会剔除并回 warnings）"
        ),
    )
    max_position_pct: float | None = Field(None, gt=0, le=1)
    max_gross_pct: float | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: float | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0)
    # 自动执行总开关（item 136）：false 时平台唤醒（held）不再代 agent 下单；
    # owner 直接指令仍可执行。撤单永远放行。
    autoexec_enabled: bool | None = None


@router.patch("/my/agents/{agent_id}")
async def update_my_agent(user: UserDep, agent_id: UUID, body: UpdateMyAgentBody):
    """改名 / 改打法 / 改 mandate / 开关自动执行——身份不动，记忆与历史全保留。

    **换角色（或换打法）会带出预设订阅**：当前订阅为空就写入角色 ∪ 打法的预设
    （外加 P0 安全底线）并回执 `applied`；已有订阅一律不覆盖，只回 `suggested`
    让前端提示「还可以订阅这几条」。预设只是默认值，之后增删照旧。
    """
    changes = body.model_dump(exclude_unset=True)
    preset: dict | None = None
    async with session_scope() as session:
        before = await _owned_agent(session, user, agent_id, include_deleted=False)
        outcome = await UpdateAgentProfile(
            SqlIdentityRepository(session),
            SqlRoleCatalog(session),
            SqlAgentAccountRules(session),
        ).execute(
            agent_id=agent_id,
            viewer_user_id=user.user.id,
            **changes,
        )
        agent = outcome.agent
        detail: dict[str, object] = {"fields": sorted(changes)}
        if outcome.warnings:
            # 归一提示（主在附加里被剔除 / 越出角色 allowed_playbooks / 无主）落审计，
            # 不只回给这一次请求——事后追「为什么这个 agent 变成这样」要看得到。
            detail["warnings"] = list(outcome.warnings)
        if "autoexec_enabled" in changes:
            detail["autoexec_enabled"] = {
                "before": before.autoexec_enabled,
                "after": agent.autoexec_enabled,
            }
        mandate_fields = {
            "max_position_pct",
            "max_gross_pct",
            "max_daily_loss_pct",
            "max_trades_per_day",
        } & set(changes)
        if mandate_fields:
            # 边界是风控硬约束（单票/总仓/日亏/笔数），只记字段名不够——事后要能回答
            # 「是谁把总仓从 30% 放到 100% 的」。
            detail["mandate"] = {
                name: {
                    "before": float(getattr(before.mandate, name)),
                    "after": float(getattr(agent.mandate, name)),
                }
                for name in sorted(mandate_fields)
            }
        if "role" in changes or "playbook_id" in changes:
            preset = await ApplyRolePresetSubscriptions(
                SqlEventStore(session), SqlRoleCatalog(session)
            ).execute(
                agent_id=agent_id,
                role=agent.role,
                playbook_id=agent.playbook_id,
                budget=dict(DEFAULT_BUDGET),
            )
            detail["preset_subscriptions"] = {
                "role": preset["role"],
                "applied": preset["applied"],
                "suggested": preset["suggested"],
            }
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.update",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail=detail,
            ),
        )
        await session.commit()
    payload = agent_payload(agent)
    # 非致命提示：老客户端忽略即可；前端把非空数组显示在表单里。
    payload["warnings"] = list(outcome.warnings)
    if preset is not None:
        payload["subscription_preset"] = preset
    return api_ok(payload)


class SetMyAgentWebAccessBody(BaseModel):
    """这个 agent 的联网开关（片 D）。

    `StrictBool`：不接受 `"true"` / `1` —— 开关猜错方向比多一次 422 代价大。
    """

    allow_web: StrictBool


class SetMyAgentPermissionModeBody(BaseModel):
    """逐 agent ACP 权限档位（provider 原生 mode id）；`mode=null` 清除回 adapter 默认。"""

    mode: str | None = Field(default=None, max_length=64)


@router.put("/my/agents/{agent_id}/permission-mode")
async def set_my_agent_permission_mode(
    user: UserDep, agent_id: UUID, body: SetMyAgentPermissionModeBody
):
    """写 provider-aware 权限档位；不支持的 provider（如 DSH）明确 422，不虚构档位。

    只落请求值，由 listener 在建立 ACP 会话时按 adapter `availableModes` 校验并
    `session/set_mode`；不写 prompt，不影响服务端交易硬闸。
    """
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id, include_deleted=False)
        try:
            mode = validate_permission_mode(agent.engine, body.mode)
        except ValueError as exc:
            raise InvalidArgument(str(exc), code="agent.permission_mode.unsupported") from exc
        before = await get_permission_mode(session, agent.id)
        await set_permission_mode(session, agent.id, mode, updated_by=f"owner:{user.username}")
        state = permission_mode_state(agent.engine, mode)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.permission_mode",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={"before": before, "after": mode, "provider": agent.engine},
            ),
        )
        await session.commit()
    return api_ok({"agent_id": str(agent.id), "permission_mode": state})


@router.put("/my/agents/{agent_id}/web-access")
async def set_my_agent_web_access(user: UserDep, agent_id: UUID, body: SetMyAgentWebAccessBody):
    """逐 agent 开/关出网（WebSearch / WebFetch / codex web_search）。

    owner 拍板的下放：每个 agent 自己一行配置（`config` 表 scope=agent id），默认开；
    listener 每轮拉 `/agent/me`，下一轮唤醒即生效。**只动开关**：出网调用仍过目标级
    SSRF 检查（内网 / 云元数据一律拒）并逐条落审计，打开这个开关不会放宽它们。
    """
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id, include_deleted=False)
        before = await is_web_allowed(session, agent.id)
        await set_web_allowed(
            session, agent.id, body.allow_web, updated_by=f"owner:{user.username}"
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.web_access",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={"before": before, "after": body.allow_web},
            ),
        )
        await session.commit()
    return api_ok({"agent_id": str(agent.id), "allow_web": body.allow_web})


class RejectConfigRequestBody(BaseModel):
    """拒绝理由必填：agent 与后来的会话都要知道为什么没批。"""

    note: str = Field(min_length=1, max_length=500)


@router.get("/my/config-requests")
async def list_my_config_requests(
    user: UserDep,
    status: Literal["pending", "approved", "rejected"] | None = None,
    agent_id: UUID | None = None,
    limit: int = Query(50, ge=1, le=200),
):
    """我的待批 / 历史配置申请（默认全部；`status=pending` 是审批页的入口）。"""
    async with session_scope() as session:
        result = await ListAgentConfigRequests(
            SqlAgentConfigRequestRepository(session)
        ).for_owner(user.user.id, status=status, agent_id=agent_id, limit=limit)
    return api_ok(result.to_dict())


@router.post("/my/config-requests/{request_id}/approve")
async def approve_config_request(user: UserDep, request_id: int):
    """批准 agent 的配置申请：同事务改角色 + 带出预设订阅 + 标 approved + 落审计。

    改完下单闸门就按新角色判（`agent_role_gate` 每次下单实时读角色行）。
    """
    async with session_scope() as session:
        result = await ApproveAgentConfigRequest(
            SqlIdentityRepository(session),
            SqlAgentConfigRequestRepository(session),
            SqlRoleCatalog(session),
            ApplyRolePresetSubscriptions(SqlEventStore(session), SqlRoleCatalog(session)),
        ).execute(
            request_id,
            owner_user_id=user.user.id,
            actor=f"user:{user.user.username}",
            commit=False,  # 审计和改角色同一个提交
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.config_request.approve",
                subject_type="agent_config_request",
                subject_id=str(request_id),
                result="success",
                detail={
                    "agent_id": result["agent"]["id"],
                    "role": result["agent"]["role"],
                    "warnings": result["warnings"],
                },
            ),
        )
        await session.commit()
    return api_ok(result)


@router.post("/my/config-requests/{request_id}/reject")
async def reject_config_request(
    user: UserDep, request_id: int, body: RejectConfigRequestBody
):
    """拒绝申请：只标状态 + 理由，不动任何授权。"""
    async with session_scope() as session:
        result = await RejectAgentConfigRequest(
            SqlIdentityRepository(session),
            SqlAgentConfigRequestRepository(session),
        ).execute(
            request_id,
            owner_user_id=user.user.id,
            actor=f"user:{user.user.username}",
            note=body.note,
            commit=False,  # 审计和标 rejected 同一个提交
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.config_request.reject",
                subject_type="agent_config_request",
                subject_id=str(request_id),
                result="success",
                detail={"note": body.note},
            ),
        )
        await session.commit()
    return api_ok(result)


@router.post("/my/agents/{agent_id}/unbind")
async def unbind_my_agent(user: UserDep, agent_id: UUID):
    """解绑引擎：吊销全部凭据 + 清 engine。记忆 / 笔记 / 计划 / 交割单不动。"""
    async with session_scope() as session:
        await _owned_agent(session, user, agent_id, include_deleted=False)
        agent, revoked = await UnbindEngine(SqlIdentityRepository(session)).execute(
            agent_id=agent_id
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.unbind",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"revoked_keys": revoked},
            ),
        )
        await session.commit()
    return api_ok({**agent_payload(agent), "revoked_keys": revoked})


@router.get("/my/agents/{agent_id}/delete-preview")
async def my_agent_delete_preview(user: UserDep, agent_id: UUID):
    """删除前预检：有没有历史决定这次是硬删还是软删，前端据此写清对话框里的后果。

    `exposure.blocked` 为真时删除会被 409 拒掉——前端要在这时就告诉用户「先平仓撤单」，
    而不是等点下去才吃错误（语义见 `docs/agent-lifecycle.md` §2）。
    """
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id)
        purge = SqlAgentPurge(session)
        report = await purge.inspect(agent_id)
        exposure = await purge.open_exposure(agent_id, agent.principal_id)
    return api_ok({**report.to_payload(), "exposure": exposure.to_payload()})


@router.delete("/my/agents/{agent_id}")
async def delete_my_agent(user: UserDep, request: Request, agent_id: UUID):
    """删除：**没有历史就硬删**（名字可再用），**有历史就软删**（`deleted_at` + 停用）。

    两条路都吊销凭据、清运行时行、发 `agent.deleted`（本地 listener 收到后清目录）；
    软删保留行为记录与审计，硬删不碰 `audit_log` / `event`。

    先收口比赛账户（item 378）：delete 不可逆，先按既有归档路径把该 agent 还活着的
    报名退掉、账户归档、本金回池，再删——反过来的话中途失败会留下没人能操作的比赛账户。
    """
    async with session_scope() as session:
        await _owned_agent(session, user, agent_id)
        contest_exit = await ReleaseContestAccountsOnAgentExit(
            SqlContestRepository(session),
            TradingAccountAdapter(settings, request.app.state.trading.market),
        ).execute(agent_id=agent_id)
        result = await DeleteAgent(
            SqlIdentityRepository(session), SqlAgentPurge(session)
        ).execute(agent_id=agent_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.agent.delete",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "name": result.agent.name,
                    "mode": result.mode,
                    "contest_exit": contest_exit,
                },
            ),
        )
        await session.commit()
    return api_ok({**agent_payload(result.agent), "mode": result.mode})


# -- 接入配置（切片 Q）：让用户在自己的页面里拿到配对码 / apikey / MCP 配置 ----------------


def _base_url(request: Request) -> str:
    """对外可达的 base（`install.md` / MCP 配置 / 技能包里的地址都用它）。"""
    return public_base(request)


async def _owned_agent(
    session, user, agent_id: UUID, *, include_deleted: bool = True
) -> Agent:
    """取「我的 agent」里指定的那个；不是自己的一律 404，不回显他人 id 是否存在。

    `include_deleted=True` 保留只读/幂等删除入口看软删 agent 的旧语义；写路径传
    `False`，已删 agent 与不存在同一个 404，不能改名/启用/签凭据“复活”。
    """
    agents = await ListMyAgents(SqlIdentityRepository(session)).execute(
        user.user.id, include_deleted=include_deleted
    )
    for agent in agents:
        if agent.id == agent_id:
            return agent
    raise NotFound("agent 不存在", code="agent.not_owned")


class IssuePairingBody(BaseModel):
    ttl_hours: int = Field(PAIRING_CODE_TTL_HOURS, ge=1, le=720)
    # 这个码发给哪个 CLI；兑换成功时写回 agent.engine（换引擎 = 发一个新 engine 的码）
    engine: str | None = Field(None, max_length=32)
    # 客户端：claude-code / codex / cursor / cline / mcp-json …；决定配置格式与放置路径
    client: str | None = Field(None, max_length=32)


class IssueMyKeyBody(BaseModel):
    name: str = Field("default", max_length=64)
    ttl_days: int = Field(APIKEY_TTL_DAYS, ge=1, le=3650)
    # 指定客户端时，响应里直接给一份把 apikey 填好的 MCP 配置
    client: str | None = Field(None, max_length=32)


def _key_payload(key) -> dict[str, object]:
    """脱敏列表项：库里只有 hash，这里永远拿不到明文。"""
    return {
        "key_id": key.id,
        "name": key.name,
        "status": key.status.value,
        "created_at": to_beijing_iso(key.created_at) if key.created_at else None,
        "expires_at": to_beijing_iso(key.expires_at) if key.expires_at else None,
        "last_used_at": to_beijing_iso(key.last_used_at) if key.last_used_at else None,
    }


@router.get("/my/agents/{agent_id}/connect")
async def my_agent_connect(request: Request, user: UserDep, agent_id: UUID):
    """接入总览：base URL、两份文档地址、MCP 配置模板、给 agent 的一段话。"""
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id)
    return api_ok(connect_info(agent, _base_url(request)))


@router.post("/my/agents/{agent_id}/pairing-code")
async def my_pairing_code(
    request: Request, user: UserDep, agent_id: UUID, body: IssuePairingBody | None = None
):
    """签发一次性配对码（24h），并把「交给 agent 的一段话」一起返回。

    `client` 让不同客户端各拿各的配置：listener 型客户端（Claude Code / Codex / …）
    发的是能启动 listener 的码；Cursor / Cline / 通用 MCP JSON 是纯 MCP 客户端，
    仍可用配对码换 apikey，但没有 listener 引擎可绑定。
    """
    ttl = body.ttl_hours if body is not None else PAIRING_CODE_TTL_HOURS
    meta = client_meta(body.client if body is not None else None)
    raw_engine = body.engine if body is not None else None
    if meta.engine is not None:
        # 客户端清单里的 qwen/opencode 不在 AgentEngine 枚举里，配对码不绑定引擎。
        raw_engine = meta.engine if meta.engine in {e.value for e in AgentEngine} else None
    if raw_engine is not None and raw_engine.strip().lower() not in {e.value for e in AgentEngine}:
        raise InvalidArgument(
            "engine 只能是 claude / codex / dsh / workbuddy / other",
            detail={"engine": raw_engine},
        )
    engine = AgentEngine.parse(raw_engine)
    base = _base_url(request)
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id, include_deleted=False)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.pairing.issue",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"ttl_hours": ttl, "client": meta.slug},
            ),
        )
        plain, code = await IssuePairingCode(SqlIdentityRepository(session)).execute(
            agent_id=agent_id,
            ttl_hours=ttl,
            engine=engine.value if engine is not None else None,
        )
    return api_ok(
        {
            "code": plain,
            "agent_id": agent_id,
            "client": meta.slug,
            "client_label": meta.label,
            "listener_supported": meta.listener_supported,
            "config_path": meta.config_path,
            "expires_at": to_beijing_iso(code.expires_at),
            "exchange_url": EXCHANGE_PATH,
            "onboarding_prompt": onboarding_prompt(
                agent, base, code=plain, client=meta.slug
            ),
            "mcp_config": client_mcp_config(
                meta, base, server_name=mcp_server_name(agent.id)
            ),
            "note": "配对码只显示一次；把它和上面那段话一起交给你的 agent",
        }
    )


@router.post("/my/agents/{agent_id}/apikeys")
async def my_issue_key(
    request: Request, user: UserDep, agent_id: UUID, body: IssueMyKeyBody | None = None
):
    """跳过配对码直接签 apikey；指定 client 时直接返回填好 key 的 MCP 配置。

    明文只返回这一次——前端必须当场把 key 渲染进配置并允许复制。
    """
    name = body.name if body is not None else "default"
    ttl_days = body.ttl_days if body is not None else APIKEY_TTL_DAYS
    meta = client_meta(body.client if body is not None else None)
    base = _base_url(request)
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id, include_deleted=False)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.apikey.issue",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"name": name, "ttl_days": ttl_days, "client": meta.slug},
            ),
        )
        plain, key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=name, ttl_days=ttl_days
        )
    return api_ok(
        {
            "apikey": plain,
            "key_id": key.id,
            "agent_id": agent_id,
            "client": meta.slug,
            "client_label": meta.label,
            "config_path": meta.config_path,
            "mcp_config": client_mcp_config(
                meta, base, apikey=plain, server_name=mcp_server_name(agent.id)
            ),
            "expires_at": to_beijing_iso(key.expires_at) if key.expires_at else None,
            "note": "apikey 只显示一次，丢了只能重新签发；上面的 MCP 配置已填好 key",
        }
    )


@router.get("/my/agents/{agent_id}/apikeys")
async def my_api_keys(user: UserDep, agent_id: UUID):
    async with session_scope() as session:
        agent = await _owned_agent(session, user, agent_id)
        keys = await SqlIdentityRepository(session).list_api_keys(agent.principal_id)
    return api_ok({"items": [_key_payload(k) for k in keys], "count": len(keys)})


@router.post("/my/apikeys/{key_id}/revoke")
async def my_revoke_key(user: UserDep, key_id: int):
    """吊销自己的 apikey：先确认这把 key 属于自己名下某个 agent。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        key = await repo.get_api_key_by_id(key_id)
        agents = await ListMyAgents(repo).execute(user.user.id)
        mine = {agent.principal_id for agent in agents}
        if key is None or key.principal_id not in mine:
            raise NotFound("apikey 不存在", code="apikey.not_found")
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="my.apikey.revoke",
                subject_type="apikey",
                subject_id=str(key_id),
                result="success",
            ),
        )
        revoked = await RevokeApiKey(repo).execute(key_id=key_id)
    return api_ok({"key_id": revoked.id, "status": revoked.status.value})
