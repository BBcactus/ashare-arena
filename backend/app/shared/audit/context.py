"""当前请求的客户端信息（IP / UA）。

`record()` 被几十处调用（下单、风控、后台写操作、事件重放……）且都没有 `Request`，
所以用 contextvar 由中间件灌进去。没有请求上下文时（定时任务、事件重放、测试）
返回 `(None, None)`——**不报错**：那些审计本来就没有「客户端」可言。

IP 取法（顺序不能反）：
1. `X-Forwarded-For` 最左一段——**只在 `TRUST_PROXY_HEADERS` 为真时**才信。
   否则任何客户端都能自带这个头伪造 IP，审计就失去了追责价值。
2. 否则 `request.client.host`（真实 TCP 对端）。
3. 都没有 → `None`。

UA 截断到 `UA_MAX_CHARS`：UA 是客户端可控的自由文本，不截断等于让审计表被塞爆。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass

from starlette.requests import Request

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


def client_ip(request: Request, *, trust_proxy_headers: bool) -> str | None:
    """按「可信代理 → 直连对端」的顺序取客户端 IP。"""
    if trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    client = request.client
    return client.host if client is not None else None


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
