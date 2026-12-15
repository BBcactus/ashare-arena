"""HTTP 中间件：trace_id 贯穿 + 响应头回填 + 安全响应头（docs/security.md）。"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.shared.kernel.trace import new_trace_id, reset_trace_id, set_trace_id

TRACE_HEADER = "X-Trace-Id"


class TraceMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        trace_id = request.headers.get(TRACE_HEADER) or new_trace_id()
        token = set_trace_id(trace_id)
        try:
            response = await call_next(request)
        finally:
            reset_trace_id(token)
        response.headers[TRACE_HEADER] = trace_id
        return response


# ---------------------------------------------------------------- 安全响应头（VULN-09）

#: 所有 HTTP 响应都带的安全基线头。`X-XSS-Protection: 0` 是现代推荐值：旧版浏览器
#: 的 XSS 过滤器反而会被利用来发起反射型内容泄露，现代浏览器已移除该过滤器；保留
#: 该头是为了满足扫描基线并明确「关闭旧过滤器」。
SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"geolocation=(), microphone=(), camera=()"),
    (b"x-xss-protection", b"0"),
)

#: JSON API 响应的严格 CSP：不加载任何资源、不允许被任何页面嵌 iframe。
CSP_API = "default-src 'none'; frame-ancestors 'none'"

#: Swagger UI（/docs、/docs/oauth2-redirect）与 ReDoc（/redoc）是 HTML 页面，需要
#: 内联初始化脚本和 jsdelivr CDN 上的 UI 资源；仅 docs 页面使用，API 响应不走这里。
CSP_DOCS = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "img-src 'self' data: blob: https://cdn.jsdelivr.net https://fastapi.tiangolo.com; "
    "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)

HSTS_HEADER = "max-age=31536000; includeSubDomains"

#: FastAPI 默认文档路径（docs_url/redoc_url 未自定义，见 app/main.py）。
DOCS_PATHS: frozenset[str] = frozenset({"/docs", "/redoc", "/docs/oauth2-redirect"})

_OVERRIDDEN_HEADERS: frozenset[bytes] = frozenset(
    {
        b"server",
        b"x-content-type-options",
        b"x-frame-options",
        b"referrer-policy",
        b"permissions-policy",
        b"x-xss-protection",
        b"content-security-policy",
        b"strict-transport-security",
    }
)


def request_is_https(scope: Scope, *, trust_proxy_headers: bool) -> bool:
    """是否 HTTPS 请求：直连看 ASGI scheme；只有显式信任反代时才看 X-Forwarded-Proto
    的第一段（与 audit client_ip 的信任边界同一条规则）。"""
    if scope.get("scheme") == "https":
        return True
    if not trust_proxy_headers:
        return False
    for name, value in scope.get("headers") or []:
        if name.lower() == b"x-forwarded-proto":
            first = value.decode("latin-1").split(",", 1)[0].strip().lower()
            return first == "https"
    return False


class SecurityHeadersMiddleware:
    """纯 ASGI 中间件：给所有 HTTP 响应注入安全响应头并去掉 `Server` 头。

    为什么不用 `BaseHTTPMiddleware`：它会缓冲响应/包一层 anyio 任务，SSE 与流式
    响应（`/api/v1/agent/events/stream`、对话流）可能被延迟或破坏；这里只改写
    `http.response.start` 的 headers，body 消息原样透传。

    为什么要挂在 Starlette `ServerErrorMiddleware` 之外（见 `main.py` 的
    `ArenaFastAPI.build_middleware_stack`）：未捕获异常的 500 由最外层的
    `ServerErrorMiddleware` 直接生成，普通 `add_middleware` 看不到那条响应。

    HSTS 只在 HTTPS 请求上发送：HTTP 明文响应带 HSTS 没有意义（浏览器会忽略），
    也会在本地开发/内网 HTTP 部署里制造误导。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        csp = CSP_DOCS if path in DOCS_PATHS else CSP_API
        extra: list[tuple[bytes, bytes]] = [
            *SECURITY_HEADERS,
            (b"content-security-policy", csp.encode("latin-1")),
        ]
        if request_is_https(
            scope, trust_proxy_headers=settings.trust_proxy_headers
        ):
            extra.append((b"strict-transport-security", HSTS_HEADER.encode("latin-1")))

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in _OVERRIDDEN_HEADERS
                ]
                headers.extend(extra)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
