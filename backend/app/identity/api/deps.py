"""认证依赖：apikey → agent 身份（`docs/security.md` §二）。

身份**只**来自 `Authorization: Bearer <apikey>` 或 `X-API-Key`，
请求体里的任何 `agent_id` 一律不认（防越权）。
`api_auth_required=false` 时默认仍需凭证；只有显式 dev 环境且开启
`DEV_ANONYMOUS_FALLBACK=true` 才退化为 dev 主体（本地开发便利，默认关闭）。
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth_config import dev_anonymous_fallback_enabled
from app.core.config import settings
from app.identity.application.agents import (
    APIKEY_PREFIX,
    Authenticate,
    agent_access_block_reason,
    apikey_identity_block,
    raise_agent_access_blocked,
)
from app.identity.application.user_sessions import access_row_usable
from app.identity.application.users import (
    UserContext,
    load_user,
    pick_owned_agent,
    token_version_matches,
)
from app.identity.domain.models import AgentIdentity
from app.identity.infrastructure.session_repository import SqlUserSession
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Forbidden, NotFound, Unauthorized
from app.shared.kernel.jwt import TokenError, decode_token
from app.shared.kernel.time import now_utc
from app.shared.security.auth_dependency import (
    auth_dependency,
    auth_side_effects_managed,
    run_auth_side_effect,
)

logger = logging.getLogger(__name__)


def _jti_of(payload: dict) -> str | None:
    """access JWT 的 `jti`（item 224 撤销锚点）；旧形态 token 没有它。"""
    raw = payload.get("jti")
    return raw if isinstance(raw, str) and raw else None


async def _ensure_access_session_live(
    session: AsyncSession, payload: dict, *, uid: UUID
) -> None:
    """带 `jti` 的 access 必须回 `user_session` 确认「存在、未撤销、未过期、归属对得上」。

    **兼容分支**：升级前签发的旧 token 没有 `jti`，直接放行给 `token_version` 水位
    兜底（`docs/security.md` §一「兼容窗口」）——不许把老用户大爆炸式踢下线。
    判定与 `user_from_token` / `user_identity` / SSE 复查共用这一个函数，口径不分叉。
    """
    jti = _jti_of(payload)
    if jti is None:
        return
    try:
        jti_uuid = UUID(jti)
    except ValueError as exc:
        raise TokenError("登录已失效，请重新登录") from exc
    row = await access_row_usable(SqlUserSession(session), jti=jti_uuid, now=now_utc())
    if row is None or row.user_id != uid:
        raise TokenError("登录已失效，请重新登录")


def _token_matches(provided: str, expected: str) -> bool:
    """常量时间比较 token，避免按字节时序侧信道（审计 P3）。

    `compare_digest` 对非 ASCII str 会抛 TypeError；统一按 UTF-8 字节比较。
    """
    if not expected:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def extract_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


async def authenticate_key(key: str) -> AgentIdentity | None:
    """apikey → 身份。

    `last_used_at`（touch）在预检缓存管理的请求里**延后**到请求被受理后再写：
    预检只做只读校验，真实依赖求解也只登记，由预检中间件在响应阶段（2xx/3xx）
    统一 flush——避免「凭证有效 + 畸形 body / 字段非法」的 422 提前留下使用痕迹
    （item 158 P2-B / item 161 R2）。无预检缓存的请求保持原来的「同一事务内 touch」。
    """
    defer_touch = auth_side_effects_managed()
    async with session_scope() as session:
        identity = await Authenticate(
            SqlIdentityRepository(session), touch=not defer_touch
        ).execute(key)
    if defer_touch and identity is not None:
        key_id = getattr(identity, "api_key_id", None)
        if key_id is not None:
            at = now_utc()
            await run_auth_side_effect(lambda: _touch_api_key_used(key_id, at))
    return identity


async def _touch_api_key_used(key_id: int, at: datetime) -> None:
    """延后的 apikey `last_used_at` 写入（预检中间件在响应阶段执行，独立小事务）。"""
    async with session_scope() as session:
        await SqlIdentityRepository(session).touch_api_key(key_id, at)
        await session.commit()


async def dev_identity() -> AgentIdentity:
    """dev 兜底：取 `dev_principal_id` 对应 agent，否则取第一个在册 agent。

    只有显式 dev 环境（`APP_ENV=dev/test/local`）且显式开启
    `DEV_ANONYMOUS_FALLBACK=true`、并且 `API_AUTH_REQUIRED=false` 时才可用；
    默认关闭——共享/内网实例即使 `APP_ENV=dev`，匿名请求也不能变成某个真实 agent。
    """
    if not dev_anonymous_fallback_enabled(settings):
        # 客户端只看到通用 401；具体是环境/开关/强制鉴权哪条不满足只进服务端日志。
        logger.debug(
            "匿名 dev 兜底不可用：app_env=%s api_auth_required=%s dev_anonymous_fallback=%s",
            settings.app_env,
            settings.api_auth_required,
            settings.dev_anonymous_fallback,
        )
        raise Unauthorized(
            "缺少 apikey（Authorization: Bearer <key>）", code="auth.missing_credential"
        )
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agent = (await repo.get_agent_by_principal(settings.dev_principal_id)
                 if settings.dev_principal_id is not None else None)
        if agent is not None and (agent.deleted_at is not None or not agent.tradable):
            agent = None
        if agent is None:
            # 只取在册（active + 未软删）的第一个：软删 agent 不能成为匿名身份。
            active = await repo.list_active_agents()
            agent = await repo.get_agent(active[0][0]) if active else None
        if agent is None:
            raise Unauthorized("尚未创建 agent，先 POST /api/v1/agents 建一个")
        principal = await repo.get_principal(agent.principal_id)
        if principal is None:
            raise Unauthorized("agent 的 principal 缺失")
        return AgentIdentity(principal=principal, agent=agent, api_key_id=None)


AGENT_HEADER = "X-Arena-Agent"
#: 服务间事件发布 token 的 header（item 92）；与 agent apikey / owner key 分开。
SERVICE_TOKEN_HEADER = "X-Arena-Service-Token"


def _looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2


async def user_identity(
    token: str, wanted: str, *, include_deleted: bool = False
) -> AgentIdentity:
    """用户 JWT → 选一个「我的 agent」作为操作身份（`X-Arena-Agent` 指定，缺省取 active）。

    用户只能操作自己的 agent；选他人的一律 404（防枚举）。`include_deleted=True` 只给
    只读历史入口用：软删 agent 的 DM 历史仍属于这个用户，但写路径绝不能借这个开关复活。
    """
    payload = decode_token(token, secret=settings.user_jwt_secret)
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user = await load_user(repo, payload["subject"])
        if user.user.id != payload["uid"]:
            raise Unauthorized("登录凭证与账号不匹配")
        if not token_version_matches(payload, user.user):
            # 改口令 / 管理员重置后旧 token 一律作废；不区分「版本不对」还是「凭证坏」。
            raise TokenError("登录已失效，请重新登录")
        await _ensure_access_session_live(session, payload, uid=user.user.id)
        agent = pick_owned_agent(
            await repo.list_agents_by_owner(
                user.user.id, include_deleted=include_deleted
            ),
            wanted,
            # 用户 JWT 写路径与 apikey 同一道闸（`pick_owned_agent` 内查
            # `agent_access_block_reason`）；`include_deleted=True` 是只读历史入口，
            # 允许选自己名下已软删的 agent 看聊天历史。
            allow_blocked=include_deleted,
        )
        principal = await repo.get_principal(agent.principal_id)
        if principal is None:
            raise Unauthorized("agent 的 principal 缺失")
        return AgentIdentity(
            principal=principal,
            agent=agent,
            api_key_id=None,
            user_id=user.user.id,
            auth_user_id=user.user.id,
            auth_version=int(payload.get("ver", 0)),
            auth_jti=_jti_of(payload),
        )


async def _resolve_agent(request: Request, *, include_deleted: bool) -> AgentIdentity:
    key = extract_key(request)
    if key and _looks_like_jwt(key):
        return await user_identity(
            key,
            request.headers.get(AGENT_HEADER, "").strip(),
            include_deleted=include_deleted,
        )
    if key:
        keyed_identity = await authenticate_key(key)
        if keyed_identity is None:
            raise Unauthorized("apikey 无效或已过期")
        return keyed_identity
    if settings.api_auth_required:
        raise Unauthorized("缺少 apikey（Authorization: Bearer <key>）")
    return await dev_identity()


@auth_dependency
async def require_agent(request: Request) -> AgentIdentity:
    """需要 agent 身份（MCP 工具 / 会话接口）。

    三种凭证来源，优先级：用户 JWT（带 `X-Arena-Agent` 选 agent）→ apikey → dev 兜底。
    """
    return await _resolve_agent(request, include_deleted=False)


@auth_dependency
async def require_read_agent(request: Request) -> AgentIdentity:
    """只读历史入口的 agent 身份：用户 JWT 可以选自己名下已软删的 agent。

    只有 `GET /chat/messages`、附件下载这类「看历史」的路由用它；任何写路径仍走
    `require_agent`，软删 agent 拿不到可操作身份。
    """
    return await _resolve_agent(request, include_deleted=True)


def owner_key_matches(request: Request) -> bool:
    """只判断请求是否带了**配置值匹配**的 `X-ZT-Key`（不启用 dev owner:dev 兜底）。

    注册路由用它区分「owner 开户通道」与匿名自助注册：closed 模式已由
    `require_owner` 做鉴权；open 模式下有效 owner key 也不消耗匿名注册 IP 配额。
    """
    provided = request.headers.get("x-zt-key", "")
    return _token_matches(provided, settings.zt_owner_key)


@auth_dependency
async def require_owner(request: Request) -> str:
    """需要 owner 通道（管理 agent / 签发 apikey）。返回 actor_id。

    `owner:dev` 兜底只在显式 dev 环境、显式开启 `DEV_ANONYMOUS_FALLBACK=true`
    且未配置 `ZT_OWNER_KEY` 时启用（item 92 + 安全整改 A）：否则匿名就能用 owner
    通道建 agent、签 apikey。非 dev 环境没有 owner key 直接 403（启动期还会由
    `auth_config` 拒绝弱配置启动）。
    """
    if not settings.zt_owner_key:
        if not dev_anonymous_fallback_enabled(settings):
            raise Forbidden(
                "未配置 ZT_OWNER_KEY，owner 写接口已关闭",
                code="auth.owner_key_unconfigured",
            )
        _warn_dev_owner_once()
        return "owner:dev"
    provided = request.headers.get("x-zt-key", "")
    if not _token_matches(provided, settings.zt_owner_key):
        raise Forbidden("owner key 无效", code="auth.owner_key_invalid")
    return "owner:main"


_dev_owner_warned = False


def _warn_dev_owner_once() -> None:
    """dev owner 兜底是「谁都能调」的便利：进程内留一条 warning（写操作本身都会以
    `owner:dev` 落审计，审计链上可追）。只提示一次，避免每次请求刷日志。"""
    global _dev_owner_warned
    if _dev_owner_warned:
        return
    _dev_owner_warned = True
    logger.warning(
        "owner:dev 兜底已启用（APP_ENV=%s，未配置 ZT_OWNER_KEY）："
        "所有 owner 写接口无需凭证，仅限本地开发",
        settings.app_env,
    )


AgentIdentityDep = Annotated[AgentIdentity, Depends(require_agent)]
ReadAgentIdentityDep = Annotated[AgentIdentity, Depends(require_read_agent)]
OwnerDep = Annotated[str, Depends(require_owner)]


@auth_dependency
async def require_owner_when_registration_closed(request: Request) -> None:
    """`POST /auth/register` 的条件鉴权：自助注册关闭时才要求 owner key（评审 P2-3）。

    写成 FastAPI 依赖而不是 handler 体内的 `if ...: await require_owner(request)`，
    是为了让 OpenAPI 依赖图能看到它——原来写在 handler 体内，规范把 register
    静默标成了公开（`security: []`）。开启 `USER_REGISTRATION_OPEN`（默认）时匿名
    可用，关闭后必须带 `X-ZT-Key`；OpenAPI 对应声明为 `OwnerKey` OR 匿名 `{}`。
    """
    if not settings.user_registration_open:
        await require_owner(request)


@auth_dependency
async def require_owner_identity(identity: AgentIdentityDep) -> AgentIdentity:
    """「人」这一侧的 agent 身份：用户 JWT 或本地 dev 无凭证兜底；agent apikey 一律 403。

    判据是 `AgentIdentity.is_owner`（`api_key_id is None`）。用户发消息
    （`POST /chat/messages`、`POST /messages`）会落 `human.directive` 并把被唤醒会话
    授成 `full`——凭证类型就是权限边界，agent 拿自己的 apikey 调这两个入口等于替
    自己伪造一条 owner 指令，绕过 held 的时段/每日笔数限制与 `autoexec_enabled=false`
    （审计 P0-1，item 91）。agent 的回复/回灌走 `POST /chat/messages/agent`，不受影响。

    与 `require_owner`（`X-ZT-Key` 机器通道）不是一回事：这里说的是「人这边的身份」，
    读接口的 dev 兜底仅在显式 `DEV_ANONYMOUS_FALLBACK=true` 时保留，否则本机也需凭证。
    """
    if not identity.is_owner:
        raise Forbidden(
            "该接口只接受用户登录凭证（Authorization: Bearer <jwt>）；"
            "agent apikey 不能发送用户消息",
            code="auth.forbidden",
        )
    return identity


OwnerIdentityDep = Annotated[AgentIdentity, Depends(require_owner_identity)]


#: owner 通道的 actor 口径与 `require_owner` 一致。拆成两段拼接，避免
#: `tests/test_labels_inventory.py` 把 `human:owner:main` 当成 `域:资源:动作` 权限点。
_OWNER_ACTOR = "owner:main"
_OWNER_EVENT_ORIGIN = f"human:{_OWNER_ACTOR}"


@dataclass(frozen=True, slots=True)
class EventPublisher:
    """`POST /api/v1/events` 的调用方身份（item 86 / item 92）。

    `origin` **只由凭证推导**，请求体自报的一律不认：agent 只能写自己的
    `agent:{id}`，owner key 写人工来源 `human:owner:main`。事件来源决定被唤醒会话的
    授权级别（`human:` 前缀 = full，见 `shared/events/domain/models.py`），所以
    「谁能拼出 origin」就是权限边界，不能交给调用方。

    服务间 token（item 92）是受信基础设施：origin 由事件类型在目录里的生产者推导
    （`shared/events/domain/producer.py::service_origin_for`），同样不来自请求体。
    """

    kind: Literal["agent", "owner", "service"]
    origin: str
    agent_id: UUID | None = None

    @property
    def actor_id(self) -> str:
        """审计操作者 id：agent 用自身 UUID，owner/service 用固定 actor 口径。"""
        if self.agent_id is not None:
            return str(self.agent_id)
        return _OWNER_ACTOR if self.kind == "owner" else "service"

    @property
    def actor_type(self) -> str:
        """`audit_log.actor_type` 的取值：受 `ck_audit_log_actor_type` 约束
        （owner/agent/system/admin），服务间 token 归到 system（actor_id=service）。"""
        return "system" if self.kind == "service" else self.kind

    def scoped_dedupe_key(self, raw: str | None) -> str:
        """把去重键收进调用方自己的命名空间（item 92，审计 P0-1 派生项）。

        `dedupe_key` 决定「后续同 key 事件是否被静默抑制」。agent 若能写
        `directive:{message.id}`，就能预占 owner 真实指令的槽位让它永远投不出去。
        agent → `agent:{id}:`、服务 → `service:`，owner 不加前缀（`directive:*`
        等既有键不变）。跨身份因此不可能互相占用。

        注意这是**单向门**：owner 是最高信任主体，它的键不进命名空间，理论上仍能
        写出与 agent 前缀同形的键（`agent:{other}:...`）——但 agent 的键永远会被
        再包一层自己的前缀，压不到别人；信任方向与 owner 的权限一致（评审 P3）。
        """
        key = (raw or "").strip()
        if not key:
            return ""
        if self.kind == "agent":
            return f"agent:{self.agent_id}:{key}"
        if self.kind == "service":
            return f"service:{key}"
        return key


@auth_dependency
async def require_event_publisher(request: Request) -> EventPublisher:
    """写事件通道的严格凭证：agent apikey、owner key 或服务间 token，匿名一律 401。

    与 `require_agent` 的区别：**不读 `api_auth_required`、不回落到 dev 主体**。
    读接口的本地 dev 便利不能扩到写通道——否则任何能发 HTTP 的进程都能以 `human:`
    来源发布指令（审计 P0-1）。owner key 优先于服务 token；各类凭证校验失败都是
    403/401，不静默降级成另一种身份，避免「拿着错 key 以为自己是 owner」。
    """
    owner_key = request.headers.get("x-zt-key", "").strip()
    if owner_key:
        if not settings.zt_owner_key:
            raise Unauthorized(
                "owner 通道未配置（ZT_OWNER_KEY），写事件请使用 agent apikey",
                code="auth.owner_key_unconfigured",
            )
        if not _token_matches(owner_key, settings.zt_owner_key):
            raise Forbidden("owner key 无效", code="auth.owner_key_invalid")
        # 与 `require_owner` 的 actor 口径一致；`human:` 前缀 = owner 当次授权 full。
        return EventPublisher(kind="owner", origin=_OWNER_EVENT_ORIGIN)

    service_token = request.headers.get(SERVICE_TOKEN_HEADER, "").strip()
    if service_token:
        if not settings.arena_service_token:
            raise Unauthorized(
                "服务间 token 未配置（ARENA_SERVICE_TOKEN），写事件请使用 agent apikey",
                code="auth.service_token_unconfigured",
            )
        if not _token_matches(service_token, settings.arena_service_token):
            raise Forbidden("服务间 token 无效", code="auth.service_token_invalid")
        # origin 不在这里定：服务身份按事件类型的目录生产者推导（见
        # `shared/events/domain/producer.py`），请求体里的 origin 只做一致性校验。
        return EventPublisher(kind="service", origin="")

    key = extract_key(request)
    if not key:
        raise Unauthorized(
            "缺少凭证：agent apikey（Authorization: Bearer zt_...）或 owner key（X-ZT-Key）",
            code="auth.missing_credential",
        )
    if _looks_like_jwt(key):
        raise Unauthorized(
            "该接口只接受 agent apikey 或 owner key，不接受用户 JWT",
            code="auth.agent_key_required",
        )
    identity = await authenticate_key(key)
    if identity is None:
        raise Unauthorized("apikey 无效或已过期", code="auth.invalid_apikey")
    return EventPublisher(
        kind="agent", origin=f"agent:{identity.agent.id}", agent_id=identity.agent.id
    )


EventPublisherDep = Annotated[EventPublisher, Depends(require_event_publisher)]


# ---------------------------------------------------------------- 用户通道（JWT）

USER_HEADER = "Authorization"


@auth_dependency
async def require_user(request: Request) -> UserContext:
    """需要用户身份（前端登录后的 `/my/*` 接口）：`Authorization: Bearer <jwt>`。

    与 agent 的 apikey 分开：一个 header，两种凭证，按前缀解出 `typ=user` 才算用户。

    **apikey 不是「凭证坏了」**（item 236 D1）：agent 的 `zt_` apikey 本身有效，
    只是没有用户通道权限（挪本金等 owner-only 操作）。以前这里统一报
    `auth.token_invalid`（「登录凭证无效」），会把 agent/owner 引去查 apikey 或重新登录；
    现在按凭证类型分开报：`auth.forbidden` = 没权限，`auth.token_invalid` = JWT 真坏了。
    """
    token = extract_key(request)
    if not token:
        raise Unauthorized("缺少登录凭证（Authorization: Bearer <token>）", code="auth.missing_token")
    if not _looks_like_jwt(token) and token.startswith(APIKEY_PREFIX):
        raise Forbidden(
            "该 agent 的 apikey 没有用户通道权限：这类操作只接受 owner 登录凭证"
            "（资金管理等 owner-only 操作请由 owner 在用户端完成）",
            code="auth.forbidden",
        )
    return await user_from_token(token)


async def user_from_token(token: str) -> UserContext:
    """JWT → 当前用户（回库确认状态，权限每次从库读）。

    会话撤销片（item 224）：带 `jti` 的 access 还要过撤销表（登出/重用/改口令后
    立即失效）；升级前签发的无 `jti` 旧 token 走兼容分支，仅按水位判。
    """
    payload = decode_token(token, secret=settings.user_jwt_secret)
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user = await load_user(repo, payload["subject"])
        if user.user.id != payload["uid"]:
            raise Unauthorized("登录凭证与账号不匹配")
        if not token_version_matches(payload, user.user):
            raise TokenError("登录已失效，请重新登录")
        await _ensure_access_session_live(session, payload, uid=user.user.id)
        return user


UserDep = Annotated[UserContext, Depends(require_user)]


#: SSE 长连接复查身份凭证的间隔（秒）。
#: 连接建立时的凭证快照只代表那一刻——口令重置不会主动踢掉已经建立的连接，
#: 所以流式循环按这个间隔回库比对。取 30s：远小于常见反代 60s 空闲超时，
#: 也不至于让每个空闲连接频繁查库；心跳仍按各端点自己的节奏（7.5–15s）发送。
SSE_AUTH_RECHECK_SECONDS = 30.0


async def identity_credentials_current(identity: AgentIdentity) -> str | None:
    """SSE 长连接复查：返回失效原因码（`None` = 仍有效）。

    - 用户 JWT：`token_version` + 账号 active（与 `load_user` 同口径），失效 `auth.token_invalid`；
      **带 `jti` 的 access 一并复查 `user_session` 撤销表**（item 224：登出、刷新重用、
      改口令整族撤销后，已建立的流在下一次复查内收流）；缺 `jti` 的旧 token 走兼容分支
      仅按水位判。**并复查 agent 终态**（#344 同判据 `agent_access_block_reason`，deleted 优先，
      `paused` 不拦）——管理员停用/软删 agent 后，已建立的用户侧流也必须收流，
      不能只拦新建请求。只读历史入口（`ReadAgentIdentityDep`）不在此列，仍可读。
    - agent apikey：与 `Authenticate` 同一判据（共用 `apikey_identity_block`）——key 仍
      active、未过期、agent 未删除/停用（#343，deleted 优先）、owner 的
      `credential_version` 未变。**平台 agent（`owner_user_id IS NULL`）没有 owner 水位，
      但 key 自身状态/过期与 agent 终态照常复查，不再提前放行。**
    - **不看 owner.active**（停用/启用的凭据语义归 #344，与 `Authenticate` 保持一致，
      避免「新请求能过、SSE 却被每 30s 踢掉」的抖动）。
    - dev 兜底：无凭证绑定，直接放行。
    """
    if identity.api_key_id is not None:
        async with session_scope() as session:
            repo = SqlIdentityRepository(session)
            key = await repo.get_api_key_by_id(identity.api_key_id)
            agent = await repo.get_agent(identity.agent.id)
            return await apikey_identity_block(repo, key, agent, now=now_utc())
    if identity.auth_user_id is None or identity.auth_version is None:
        return None
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user = await repo.get_user_by_id(identity.auth_user_id)
        if user is None or not user.active or user.token_version != identity.auth_version:
            return "auth.token_invalid"
        if identity.auth_jti is not None:
            # 会话撤销复查（item 224）：登出/重用/改口令撤掉的 jti，下一次复查收流。
            try:
                jti = UUID(identity.auth_jti)
            except ValueError:
                return "auth.token_invalid"
            row = await access_row_usable(
                SqlUserSession(session), jti=jti, now=now_utc()
            )
            if row is None or row.user_id != identity.auth_user_id:
                return "auth.token_invalid"
        # agent 终态复查与准入闸（`pick_owned_agent`→`raise_agent_access_blocked`）同判据：
        # 建流时 agent 可用、流中被管理员停用/软删 → 下一次复查即收流（BF3）。
        agent = await repo.get_agent(identity.agent.id)
        if agent is None:
            return "agent.deleted"
        return agent_access_block_reason(agent)


# ---------------------------------------------------------------- 双通道（owner / agent 共用）


@dataclass(frozen=True, slots=True)
class AgentScope:
    """「对某个 agent 操作」的调用方身份。

    `actor` 决定可见性权限（产出分享等）：`owner` 走用户 JWT，`agent` 走 apikey/ dev。
    两条通道共用同一批 REST 路由，避免为「owner 能不能设 room」再开一套接口。
    """

    agent_id: UUID
    actor: Literal["agent", "owner"]
    user_id: UUID | None = None


@auth_dependency
async def require_agent_scope(request: Request, agent_id: UUID) -> AgentScope:
    """路径里的 `agent_id` 必须归调用方所有：JWT 查归属，apikey/dev 查自身。

    越权一律 404（不泄露别人 agent 是否存在），与 `_require_own_agent` 同口径。
    """
    key = extract_key(request)
    if key and _looks_like_jwt(key):
        user = await user_from_token(key)
        async with session_scope() as session:
            agent = await SqlIdentityRepository(session).get_agent(agent_id)
        if (
            agent is None
            or agent.deleted_at is not None
            or agent.owner_user_id != user.user.id
        ):
            raise NotFound("agent 不存在", code="agent.not_owned")
        # 归属没问题但 agent 已停用：outputs 读写等作用域接口按「停用即全停」拒
        # （读也拒），403 + code，与 `require_agent` 同一口径（PR #344 复评 P3）。
        raise_agent_access_blocked(agent)
        return AgentScope(agent_id=agent.id, actor="owner", user_id=user.user.id)

    try:
        identity = await require_agent(request)
    except Unauthorized as exc:
        # apikey 通道的停用/软删在 `Authenticate` 是 401（凭据通道语义）；作用域
        # 接口统一按「停用即全停」回 403，和 JWT 路径同一个码（PR #344 复评 P3）。
        # 无效/过期 key 仍是 401，不在这里转。
        if exc.code in ("agent.disabled", "agent.deleted"):
            raise Forbidden(exc.message, code=exc.code) from None
        raise
    if identity.agent.id != agent_id:
        raise NotFound("agent 不存在", code="agent.not_found")
    return AgentScope(agent_id=identity.agent.id, actor="agent", user_id=None)

AgentScopeDep = Annotated[AgentScope, Depends(require_agent_scope)]


# ---------------------------------------------------------------- 唤醒运维通道（item 92）


@dataclass(frozen=True, slots=True)
class WakeReader:
    """`GET /wakes` 的读侧身份：`agent_id is None` = owner（可查任意 agent），
    否则只能看该 agent 自己的队列。"""

    agent_id: UUID | None


@auth_dependency
async def require_wakes_reader(request: Request) -> WakeReader:
    """唤醒队列读权限：owner key → 任意；agent apikey / 用户 JWT / dev → 只看自己。

    审计 P2-5：原路由没有任何身份依赖，匿名可读全平台唤醒队列（谁何时会被叫醒、
    载荷是什么）。读接口保留 dev 兜底（`require_agent` 自己按环境判定）。
    """
    if request.headers.get("x-zt-key", "").strip():
        await require_owner(request)
        return WakeReader(agent_id=None)
    identity = await require_agent(request)
    return WakeReader(agent_id=identity.agent.id)


WakeReaderDep = Annotated[WakeReader, Depends(require_wakes_reader)]


@auth_dependency
async def require_owner_or_service(request: Request) -> str:
    """运维通道（`POST /wakes/reap`）：owner key 或服务间 token，agent apikey 403。

    dev 环境只有在显式 `DEV_ANONYMOUS_FALLBACK=true` 时才保留无凭证兜底（本机排障）；
    其余情况缺凭证直接 401。调度器的 60s 回收是进程内直接调用用例，不经这条 HTTP
    路由，不受影响。
    """
    if request.headers.get("x-zt-key", "").strip():
        return await require_owner(request)
    service_token = request.headers.get(SERVICE_TOKEN_HEADER, "").strip()
    if service_token:
        if not settings.arena_service_token:
            raise Unauthorized(
                "服务间 token 未配置（ARENA_SERVICE_TOKEN）",
                code="auth.service_token_unconfigured",
            )
        if not _token_matches(service_token, settings.arena_service_token):
            raise Forbidden("服务间 token 无效", code="auth.service_token_invalid")
        return "service"
    if extract_key(request):
        # 带了凭证但不是这条通道接受的类型（典型：agent apikey）：认证已成立，
        # 只是没权限 → 403，避免调用方误以为「忘带凭证」。
        raise Forbidden(
            "该接口只接受 owner key（X-ZT-Key）或服务间 token（X-Arena-Service-Token）",
            code="auth.forbidden",
        )
    if not dev_anonymous_fallback_enabled(settings):
        raise Unauthorized(
            "缺少凭证：owner key（X-ZT-Key）或服务间 token（X-Arena-Service-Token）",
            code="auth.missing_credential",
        )
    return await require_owner(request)


OwnerOrServiceDep = Annotated[str, Depends(require_owner_or_service)]
