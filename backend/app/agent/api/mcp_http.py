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

from starlette.types import ASGIApp, Receive, Scope, Send

from app.agent.api import account_mcp
from app.agent.api.mcp_server import bind_request, server
from app.core.config import settings
from app.identity.api.deps import authenticate_key, user_from_token
from app.shared.kernel.errors import DomainError

#: 后端自己访问自己的地址（远程 MCP 工具转发 REST 用）。
#: 显式环境变量优先，其次 PUBLIC_BASE_URL，最后本机回环。
INTERNAL_BASE_URL = (
    os.environ.get("ARENA_INTERNAL_BASE_URL")
    or settings.public_base_url
    or "http://127.0.0.1:8700"
).rstrip("/")

mcp_asgi: ASGIApp = server.streamable_http_app(
    streamable_http_path="/",
    stateless_http=True,
    json_response=True,
)
account_asgi = account_mcp.server.streamable_http_app(
    streamable_http_path="/", stateless_http=True, json_response=True,
)


def _header(scope: Scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1").strip()
    return ""


async def _deny(send: Send, status: int, message: str) -> None:
    body = json.dumps({"error": message, "data": None}, ensure_ascii=False).encode()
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
    """每请求校验 apikey；MCP 不接受匿名访问（避免误开公网裸奔）。"""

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
        try:
            identity = await authenticate_key(key)
        except Exception:  # noqa: BLE001 — 数据库不可达等一律按未授权，不外泄内部异常
            identity = None
        if identity is None:
            await _deny(send, 401, "apikey 无效或已过期")
            return
        session_id = _header(scope, b"x-arena-session")
        with bind_request(api_key=key, session_id=session_id, base_url=INTERNAL_BASE_URL):
            await self.app(scope, receive, send)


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


__all__ = ["McpPathMiddleware", "account_app", "app", "lifespan", "mcp_asgi"]
