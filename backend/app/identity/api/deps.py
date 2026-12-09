"""认证依赖：apikey → agent 身份（`docs/security.md` §二）。

身份**只**来自 `Authorization: Bearer <apikey>` 或 `X-API-Key`，
请求体里的任何 `agent_id` 一律不认（防越权）。
`api_auth_required=false`（默认）时退化为 dev 主体，方便本地起前端。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Request

from app.core.config import settings
from app.identity.application.agents import APIKEY_PREFIX, Authenticate
from app.identity.application.users import UserContext, load_user, pick_owned_agent
from app.identity.domain.models import AgentIdentity
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Forbidden, NotFound, Unauthorized
from app.shared.kernel.jwt import decode_token


def extract_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


async def authenticate_key(key: str) -> AgentIdentity | None:
    async with session_scope() as session:
        return await Authenticate(SqlIdentityRepository(session)).execute(key)


async def dev_identity() -> AgentIdentity:
    """dev 兜底：取 `dev_principal_id` 对应 agent，否则取第一个 agent。"""
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agent = (await repo.get_agent_by_principal(settings.dev_principal_id)
                 if settings.dev_principal_id is not None else None)
        if agent is None:
            agents = await repo.list_agents()
            agent = agents[0] if agents else None
        if agent is None:
            raise Unauthorized("尚未创建 agent，先 POST /api/v1/agents 建一个")
        principal = await repo.get_principal(agent.principal_id)
        if principal is None:
            raise Unauthorized("agent 的 principal 缺失")
        return AgentIdentity(principal=principal, agent=agent, api_key_id=None)


AGENT_HEADER = "X-Arena-Agent"


def _looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2


async def user_identity(token: str, wanted: str) -> AgentIdentity:
    """用户 JWT → 选一个「我的 agent」作为操作身份（`X-Arena-Agent` 指定，缺省取 active）。

    用户只能操作自己的 agent；选他人的一律 404（防枚举）。
    """
    payload = decode_token(token, secret=settings.user_jwt_secret)
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user = await load_user(repo, payload["subject"])
        if user.user.id != payload["uid"]:
            raise Unauthorized("登录凭证与账号不匹配")
        agent = pick_owned_agent(await repo.list_agents_by_owner(user.user.id), wanted)
        principal = await repo.get_principal(agent.principal_id)
        if principal is None:
            raise Unauthorized("agent 的 principal 缺失")
        return AgentIdentity(
            principal=principal, agent=agent, api_key_id=None, user_id=user.user.id
        )


async def require_agent(request: Request) -> AgentIdentity:
    """需要 agent 身份（MCP 工具 / 会话接口）。

    三种凭证来源，优先级：用户 JWT（带 `X-Arena-Agent` 选 agent）→ apikey → dev 兜底。
    """
    key = extract_key(request)
    if key and _looks_like_jwt(key):
        return await user_identity(key, request.headers.get(AGENT_HEADER, "").strip())
    if key:
        identity = await authenticate_key(key)
        if identity is None:
            raise Unauthorized("apikey 无效或已过期")
        return identity
    if settings.api_auth_required:
        raise Unauthorized("缺少 apikey（Authorization: Bearer <key>）")
    return await dev_identity()


async def require_owner(request: Request) -> str:
    """需要 owner 通道（管理 agent / 签发 apikey）。返回 actor_id。"""
    if not settings.zt_owner_key:
        if settings.api_auth_required:
            raise Forbidden("未配置 ZT_OWNER_KEY，owner 写接口已关闭")
        return "owner:dev"
    if request.headers.get("x-zt-key", "") != settings.zt_owner_key:
        raise Forbidden("owner key 无效")
    return "owner:main"


AgentIdentityDep = Annotated[AgentIdentity, Depends(require_agent)]
OwnerDep = Annotated[str, Depends(require_owner)]


async def require_owner_identity(identity: AgentIdentityDep) -> AgentIdentity:
    """「人」这一侧的 agent 身份：用户 JWT 或本地 dev 无凭证兜底；agent apikey 一律 403。

    判据是 `AgentIdentity.is_owner`（`api_key_id is None`）。用户发消息
    （`POST /chat/messages`、`POST /messages`）会落 `human.directive` 并把被唤醒会话
    授成 `full`——凭证类型就是权限边界，agent 拿自己的 apikey 调这两个入口等于替
    自己伪造一条 owner 指令，绕过 held 的时段/每日笔数限制与 `autoexec_enabled=false`
    （审计 P0-1，item 91）。agent 的回复/回灌走 `POST /chat/messages/agent`，不受影响。

    与 `require_owner`（`X-ZT-Key` 机器通道）不是一回事：这里说的是「人这边的身份」，
    读接口的 dev 兜底（`api_auth_required=false`）保留，否则本机开发路径全断。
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
    """`POST /api/v1/events` 的调用方身份（item 86）。

    `origin` **只由凭证推导**，请求体自报的一律不认：agent 只能写自己的
    `agent:{id}`，owner key 写人工来源 `human:owner:main`。事件来源决定被唤醒会话的
    授权级别（`human:` 前缀 = full，见 `shared/events/domain/models.py`），所以
    「谁能拼出 origin」就是权限边界，不能交给调用方。
    """

    kind: Literal["agent", "owner"]
    origin: str
    agent_id: UUID | None = None

    @property
    def actor_id(self) -> str:
        """审计操作者 id：agent 用自身 UUID，owner 用 `require_owner` 的 actor 口径。"""
        return str(self.agent_id) if self.agent_id is not None else _OWNER_ACTOR


async def require_event_publisher(request: Request) -> EventPublisher:
    """写事件通道的严格凭证：agent apikey 或 owner key，匿名一律 401。

    与 `require_agent` 的区别：**不读 `api_auth_required`、不回落到 dev 主体**。
    读接口的本地 dev 便利不能扩到写通道——否则任何能发 HTTP 的进程都能以 `human:`
    来源发布指令（审计 P0-1）。两种凭证同时出现时 owner key 优先；owner key 校验
    失败直接 403，不静默降级成 agent，避免「拿着错 key 以为自己是 owner」。
    """
    owner_key = request.headers.get("x-zt-key", "").strip()
    if owner_key:
        if not settings.zt_owner_key:
            raise Unauthorized(
                "owner 通道未配置（ZT_OWNER_KEY），写事件请使用 agent apikey",
                code="auth.owner_key_unconfigured",
            )
        if owner_key != settings.zt_owner_key:
            raise Forbidden("owner key 无效", code="auth.owner_key_invalid")
        # 与 `require_owner` 的 actor 口径一致；`human:` 前缀 = owner 当次授权 full。
        return EventPublisher(kind="owner", origin=_OWNER_EVENT_ORIGIN)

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
    """JWT → 当前用户（回库确认状态，权限每次从库读）。"""
    payload = decode_token(token, secret=settings.user_jwt_secret)
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        user = await load_user(repo, payload["subject"])
        if user.user.id != payload["uid"]:
            raise Unauthorized("登录凭证与账号不匹配")
        return user


UserDep = Annotated[UserContext, Depends(require_user)]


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
        return AgentScope(agent_id=agent.id, actor="owner", user_id=user.user.id)

    identity = await require_agent(request)
    if identity.agent.id != agent_id:
        raise NotFound("agent 不存在", code="agent.not_found")
    return AgentScope(agent_id=identity.agent.id, actor="agent", user_id=None)


AgentScopeDep = Annotated[AgentScope, Depends(require_agent_scope)]
