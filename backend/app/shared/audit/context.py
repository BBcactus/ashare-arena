"""当前请求的客户端信息（IP / UA）。

`record()` 被几十处调用（下单、风控、后台写操作、事件重放……）且都没有 `Request`，
所以用 contextvar 由中间件灌进去。没有请求上下文时（定时任务、事件重放、测试）
返回 `(None, None)`——**不报错**：那些审计本来就没有「客户端」可言。

IP 取法（顺序不能反）：
1. `X-Forwarded-For`——**只在请求来自 `TRUSTED_PROXY_CIDRS` 里的代理时**才看。
   取值不是最左也不是最右，而是**从右往左跳过可信代理**后第一个非可信地址
   （`shared/kernel/proxy_trust.forwarded_chain_client`）：最左可被客户端自带伪造，
   最右是最近一层代理（前层代理追加时所有用户共用它）。审计与认证限流共用这一函数，
   不再分「最左/最右」两套口径。
2. 否则 `request.client.host`（真实 TCP 对端）；全链可信或没有 XFF 也回退这里。
3. 都没有 → `None`。

UA 截断到 `UA_MAX_CHARS`：UA 是客户端可控的自由文本，不截断等于让审计表被塞爆。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass

from starlette.requests import Request

from app.core.config import settings
from app.shared.kernel.proxy_trust import forwarded_client_ip

UA_MAX_CHARS = 512


@dataclass(frozen=True, slots=True)
class ClientMeta:
    """一次请求的客户端指纹；两个字段都可能缺（内部任务没有请求）。"""

    ip: str | None = None
    user_agent: str | None = None


# 默认 None 而不是 ClientMeta()：dataclass 是可变数据结构，当 ContextVar 默认值会被
# 全进程共享一份（ruff B039）；`current_client_meta()` 兜底成空 ClientMeta。
_current: ContextVar[ClientMeta | None] = ContextVar("audit_client", default=None)


def clip_user_agent(value: str | None) -> str | None:
    """空串归一成 `None`，超长截断到 `UA_MAX_CHARS`。"""
    if not value:
        return None
    return value[:UA_MAX_CHARS]


def client_ip(
    request: Request,
    *,
    trust_proxy_headers: bool,
    trusted_cidrs: str | None = None,
) -> str | None:
    """按「可信代理 CIDR」取客户端 IP（审计用）。"""
    if not trust_proxy_headers:
        client = request.client
        return client.host if client is not None else None
    peer = request.client.host if request.client is not None else None
    return forwarded_client_ip(
        request.headers.getlist("x-forwarded-for"),
        peer=peer,
        trusted_cidrs=settings.trusted_proxy_cidrs
        if trusted_cidrs is None
        else trusted_cidrs,
    )


def rate_limit_client_ip(
    request: Request,
    *,
    trust_proxy_headers: bool,
    trusted_cidrs: str | None = None,
) -> str | None:
    """认证限流用的来源 IP：与审计共用「右→左跳过可信代理」的同一函数。

    历史上这里取 XFF 最右值（最近一层代理追加）：前层代理追加时最右是前层代理
    地址，所有用户会共用一个限流桶；而最左又可被客户端伪造。现在两者都按
    `forwarded_chain_client`：跳过可信 hops 后第一个非可信地址，链条全可信或没有
    XFF 时回退 TCP 对端。

    **必须合并所有同名头的所有值再解析**：Starlette 的 `headers.get` 只看第一条
    重复头，而 HTTP 允许客户端发多行 `X-Forwarded-For`——攻击者把伪造 IP 放第一行、
    代理把真实对端追加到第二行，`get` 只会读到伪造值，旋转第一行就能绕过限流。
    审计与限流共用同一个解析函数（含合并全部同名头）。
    """
    return client_ip(
        request,
        trust_proxy_headers=trust_proxy_headers,
        trusted_cidrs=trusted_cidrs,
    )


def client_meta_from_request(
    request: Request, *, trust_proxy_headers: bool
) -> ClientMeta:
    return ClientMeta(
        ip=client_ip(request, trust_proxy_headers=trust_proxy_headers),
        user_agent=clip_user_agent(request.headers.get("user-agent")),
    )


def set_client_meta(*, ip: str | None, user_agent: str | None) -> Token[ClientMeta | None]:
    """写入当前上下文的客户端信息，返回供 `reset` 的 token。"""
    return _current.set(ClientMeta(ip=ip, user_agent=clip_user_agent(user_agent)))


def current_client_meta() -> ClientMeta:
    """当前上下文的客户端信息；没有请求上下文时是空值，**不抛异常**。"""
    return _current.get() or ClientMeta()


def reset_client_meta(token: Token[ClientMeta | None]) -> None:
    _current.reset(token)
