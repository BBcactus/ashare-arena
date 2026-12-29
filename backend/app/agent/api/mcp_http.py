"""远程 MCP（Streamable HTTP）：`POST/GET /mcp`，apikey 走 `Authorization: Bearer`。

这样接入方**不需要克隆仓库、不需要本地 Python 包**：只要一个能访问后端的
URL + apikey 即可。stdio 模式（`python -m app.agent.api.mcp_server`）保留给
本机 listener 与开发调试。

鉴权：每个 HTTP 请求独立校验 apikey → agent；校验通过后把 apikey 绑到
contextvar，MCP 工具仍按原链路 HTTP 调后端 REST（权限仍收敛在后端一处）。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from app.agent.api import account_mcp
from app.agent.api.mcp_server import bind_request, server
from app.core.config import settings
from app.core.route_auth_precheck import wrap_send_with_auth_flush
from app.identity.api.deps import authenticate_key, user_from_token
from app.shared.kernel.errors import DomainError
from app.shared.kernel.trace import trace_id_for_headers
from app.shared.security.auth_dependency import auth_result_cache

#: 后端自己访问自己的地址（远程 MCP 工具转发 REST 用）。
#: 显式环境变量优先，其次 PUBLIC_BASE_URL，最后本机回环。
INTERNAL_BASE_URL = (
    os.environ.get("ARENA_INTERNAL_BASE_URL")
    or settings.public_base_url
    or "http://127.0.0.1:8700"
).rstrip("/")

#: DNS-rebinding 防护永远放行的本机回环地址（不限端口）。
LOCAL_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]")


def _split_host_entries(raw: str) -> list[str]:
    """逗号（容忍分号与空白）拆 Host 白名单；空项直接丢掉。"""
    return [part.strip() for part in raw.replace(";", ",").split(",") if part.strip()]


def _has_port(entry: str) -> bool:
    """`host:port` / `[::1]:port` / 已带 `: *` 通配的都算带端口。"""
    if entry.endswith(":*"):
        return True
    return ":" in entry.rsplit("]", 1)[-1]


def _expand_host(entry: str) -> list[str]:
    """裸 host 同时放行「无端口」与「任意端口」两种 Host 头形式。

    SDK 的匹配规则是精确字符串或 `host:*` 前缀，所以 `example.com` 不会
    自动匹配 `example.com:8000`；部署端口不固定时要两种都给。
    """
    entry = entry.strip()
    if not entry:
        return []
    if _has_port(entry):
        return [entry]
    return [entry, f"{entry}:*"]


def _hosts_from_base_url(base_url: str) -> list[str]:
    """从 `INTERNAL_BASE_URL` 推出 Host 白名单项（带端口就精确，不带就两种形式）。

    nginx `proxy_set_header Host $host` 会把端口剥掉，`$http_host` 才保留；
    所以裸主机名与任意端口形式都要放行，不能只写 `host:port`。
    """
    raw = base_url.strip()
    if not raw:
        return []
    parsed = urlsplit(raw if "://" in raw else f"//{raw}")
    if not parsed.hostname:
        return []
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    if parsed.port is not None:
        return [f"{host}:{parsed.port}"]
    return _expand_host(host)


def allowed_host_entries(allowed_hosts: str, internal_base_url: str) -> list[str]:
    """最终 Host 白名单：SDK 回环默认 + `INTERNAL_BASE_URL` + `ARENA_MCP_ALLOWED_HOSTS`。

    三处**合并**（不是替换）：`ARENA_MCP_ALLOWED_HOSTS` 只做增量，删不掉回环项。
    """
    entries = [item for host in LOCAL_ALLOWED_HOSTS for item in _expand_host(host)]
    entries.extend(_hosts_from_base_url(internal_base_url))
    for entry in _split_host_entries(allowed_hosts):
        entries.extend(_expand_host(entry))
    return list(dict.fromkeys(entries))


def allowed_origin_entries(hosts: list[str]) -> list[str]:
    """由 Host 白名单推出允许的 Origin（浏览器直连 MCP 时才会带 Origin）。"""
    origins: list[str] = []
    for host in hosts:
        base = host.removesuffix(":*")
        origins.append(f"http://{base}")
        origins.append(f"https://{base}")
        if host.endswith(":*"):
            origins.append(f"http://{base}:*")
            origins.append(f"https://{base}:*")
    return list(dict.fromkeys(origins))


def build_transport_security(
    *, allowed_hosts: str | None = None, internal_base_url: str | None = None
) -> TransportSecuritySettings:
    """构造 MCP 传输层防护配置；防护本身保持开启（不提供关掉的口子）。

    参数为 None 时读当前 settings / `INTERNAL_BASE_URL`，便于测试注入。
    """
    hosts_text = settings.mcp_allowed_hosts if allowed_hosts is None else allowed_hosts
    base = INTERNAL_BASE_URL if internal_base_url is None else internal_base_url
    hosts = allowed_host_entries(hosts_text, base)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=allowed_origin_entries(hosts),
    )


#: `/mcp` 与 `/mcp/account` 显式共用这一份配置（两个入口必须同口径）。
TRANSPORT_SECURITY = build_transport_security()


def build_streamable_app(
    mcp_server_obj: Any, *, transport_security: TransportSecuritySettings | None = None
) -> Starlette:
    """挂一个 Streamable HTTP MCP 应用，传输层默认用统一的 `TRANSPORT_SECURITY`。"""
    return mcp_server_obj.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=transport_security or TRANSPORT_SECURITY,
    )


mcp_asgi: ASGIApp = build_streamable_app(server)
account_asgi = build_streamable_app(account_mcp.server)


def _header(scope: Scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1").strip()
    return ""


async def _deny(
    send: Send, status: int, message: str, *, code: str | None = None
) -> None:
    # 与 REST 的错误 envelope 同形：领域错误码在 `data.code`（REST 是
    # `api_error().data.code`），`error` 仍是给人看的文案。不要把 code 放顶层——
    # 两条认证通道同一个字段位置，agent 才不用按通道分支解析。
    payload: dict[str, Any] = {
        "error": message,
        "data": {"code": code} if code is not None else None,
    }
    body = json.dumps(payload, ensure_ascii=False).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class McpAuthMiddleware:
    """每请求校验 apikey；MCP 不接受匿名访问（避免误开公网裸奔）。

    鉴权副作用（apikey `last_used_at`）与 REST 预检面同一不变量（item 158 P2-B /
    item 161 R2）：认证阶段只读校验（`auth_result_cache` 内 `authenticate_key`
    自动走延后分支），touch 由共用的 `wrap_send_with_auth_flush` 在首个 2xx/3xx
    `http.response.start` 之后落库一次。有效 apikey 发畸形/被拒请求（400/401/4xx/5xx）
    不再留下「凭证被使用」的痕迹——`/mcp` 不在 RouteAuthPrecheck 的 APIRoute 索引里，
    必须在这一层自己把闸装上。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        auth = _header(scope, b"authorization")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        key = key or _header(scope, b"x-api-key")
        if not key:
            await _deny(send, 401, "缺少 apikey（Authorization: Bearer <key>）")
            return
        with auth_result_cache() as state:
            try:
                identity = await authenticate_key(key)
            except DomainError as exc:
                # 身份已判定但不可用：终态 agent（停用/删除）与口令重置轮换过的 apikey
                # 都在这里原样透传错误码与文案（含「请重新签发」）；`/mcp` 每请求独立
                # 鉴权，没有长连接要断，工具调用一次都不执行。登记的副作用随拒绝丢弃。
                await _deny(send, exc.http_status, exc.message, code=exc.code)
                return
            except Exception:  # noqa: BLE001 — 数据库不可达等一律按未授权，不外泄内部异常
                identity = None
            if identity is None:
                await _deny(send, 401, "apikey 无效或已过期")
                return
            session_id = _header(scope, b"x-arena-session")
            wrapped_send = wrap_send_with_auth_flush(
                send,
                state,
                trace_id=trace_id_for_headers(scope.get("headers", [])),
                method=scope.get("method"),
                path=scope.get("path"),
            )
            with bind_request(api_key=key, session_id=session_id, base_url=INTERNAL_BASE_URL):
                await self.app(scope, receive, wrapped_send)


class AccountMcpAuthMiddleware:
    """账户管理入口只接受已有 owner 登录 JWT，工具参数不能覆盖凭证。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        auth = _header(scope, b"authorization")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token or token.count(".") != 2:
            await _deny(send, 401, "账户配置需要用户登录凭证")
            return
        try:
            await user_from_token(token)
        except DomainError as exc:
            await _deny(send, exc.http_status, exc.message)
            return
        with bind_request(api_key=token, base_url=INTERNAL_BASE_URL):
            await self.app(scope, receive, send)


class _NormalizePath:
    """`app.mount("/mcp", sub)` 只匹配 `/mcp/`；客户端配的通常是 `/mcp`，改写掉这次 307。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in ("", "/mcp", "/mcp/", "/mcp/account", "/mcp/account/"):
            scope = {**scope, "path": "/", "raw_path": b"/"}
        await self.app(scope, receive, send)


class McpPathMiddleware:
    """把 `/mcp` 改写成 `/mcp/`，避免 Starlette Mount 在路由层发 307
    （MCP 客户端通常不会为重定向重发 POST body）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in ("/mcp", "/mcp/account"):
            path = scope["path"] + "/"
            scope = {**scope, "path": path, "raw_path": path.encode("ascii")}
        await self.app(scope, receive, send)


app: ASGIApp = McpAuthMiddleware(_NormalizePath(mcp_asgi))
account_app: ASGIApp = AccountMcpAuthMiddleware(_NormalizePath(account_asgi))


@asynccontextmanager
async def lifespan(app: Any):
    """把 MCP StreamableHTTP session manager 的 lifespan 交给 FastAPI 主 lifespan。"""
    async with mcp_asgi.router.lifespan_context(app), account_asgi.router.lifespan_context(app):
        yield


__all__ = [
    "TRANSPORT_SECURITY",
    "McpPathMiddleware",
    "account_app",
    "allowed_host_entries",
    "allowed_origin_entries",
    "app",
    "build_streamable_app",
    "build_transport_security",
    "lifespan",
    "mcp_asgi",
]
