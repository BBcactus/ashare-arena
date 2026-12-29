"""HTTP 中间件：trace_id 贯穿 + 响应头回填 + 安全响应头（docs/security.md）。"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.shared.kernel.proxy_trust import (
    forwarded_proto_for_client,
    scope_trusts_forwarded_headers,
)
from app.shared.kernel.trace import (
    new_trace_id,
    reset_trace_id,
    set_trace_id,
    trace_id_from_headers,
)

TRACE_HEADER = "X-Trace-Id"


class TraceMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # 入站头只采纳合法形状（1-64 位 `[A-Za-z0-9._-]`），与请求体上限层同口径；
        # 重复同名头取**首个合法值**（非法值跳过继续找），与 trace_id_for_headers 一致，
        # 否则任何客户端都能把任意文本（含换行/超长）回显进响应与日志。
        trace_id = trace_id_from_headers(request.headers.raw) or new_trace_id()
        token = set_trace_id(trace_id)
        try:
            response = await call_next(request)
        finally:
            reset_trace_id(token)
        response.headers[TRACE_HEADER] = trace_id
        return response


# ---------------------------------------------------------------- 安全响应头（VULN-09）

#: 所有经 ASGI 的响应都带的安全基线头（协议层/uvicorn 解析阶段直接拒绝的 400 不走
#: 应用中间件，不带）。`X-XSS-Protection: 0` 是现代推荐值：旧版浏览器的 XSS 过滤器
#: 反而会被利用来发起反射型内容泄露，现代浏览器已移除该过滤器；保留该头是为了满足
#: 扫描基线并明确「关闭旧过滤器」。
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

#: `includeSubDomains` 会覆盖所有子域：上线前确认所有子域都支持 HTTPS。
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


def forwarded_proto(
    scope: Scope,
    *,
    trusted_cidrs: str | None = None,
) -> str | None:
    """取 `X-Forwarded-Proto`：与 XFF 同一「从右往左跳过可信代理」的规则。

    `shared/kernel/proxy_trust.forwarded_proto_for_client` 用 XFF 定位客户端在链里的
    下标（跳过可信 hops 后第一个非可信地址），取同一跳记录的协议；链内找不到客户端
    （全可信/无 XFF）时退回最右值。单层反代就是最右值，行为不变；多层链不会再被
    前层代理的 `http`（内网 hop）覆盖客户端真实 https。
    """
    forwarded_for: list[str] = []
    forwarded_proto: list[str] = []
    for name, value in scope.get("headers") or []:
        lowered = name.lower()
        if lowered == b"x-forwarded-for":
            forwarded_for.append(value.decode("latin-1"))
        elif lowered == b"x-forwarded-proto":
            forwarded_proto.append(value.decode("latin-1"))
    if not forwarded_proto:
        return None
    cidrs = settings.trusted_proxy_cidrs if trusted_cidrs is None else trusted_cidrs
    client = scope.get("client")
    proto = forwarded_proto_for_client(
        forwarded_for,
        forwarded_proto,
        peer=client[0] if client else None,
        trusted_cidrs=cidrs,
    )
    return proto if proto in {"http", "https"} else None


def request_is_https(
    scope: Scope,
    *,
    trust_proxy_headers: bool,
    trusted_cidrs: str | None = None,
) -> bool:
    """是否 HTTPS 请求：直连看 ASGI `scope["scheme"]`；只有显式信任反代时才看
    `X-Forwarded-Proto`（按「右→左跳过可信代理」的规则，见 `forwarded_proto`）。

    注意 `scope["scheme"]` 可能被 uvicorn 的 `ProxyHeadersMiddleware` 提前改写
    （默认 `proxy_headers=True` 且信任 127.0.0.1/::1）：`run.py` 与 systemd 单元都
    **无条件**传 `--no-proxy-headers` 关掉 uvicorn 这层——转发头的信任只由应用层
    `shared/kernel/proxy_trust.py` 按 `TRUSTED_PROXY_CIDRS` 决定（uvicorn 改写
    `scope["client"]` 会让 CIDR 校验拿到伪造值）。因此这里的 `trust_proxy_headers`
    参数应当来自 `scope_trusts_forwarded_headers(scope)`，而不是裸配置项。
    """
    if scope.get("scheme") == "https":
        return True
    if not trust_proxy_headers:
        return False
    return forwarded_proto(scope, trusted_cidrs=trusted_cidrs) == "https"


def _is_docs_path(scope: Scope) -> bool:
    """判断是否 FastAPI 文档 HTML 路径；兼容 `root_path` 前缀与尾斜杠。"""
    path = scope.get("path") or "/"
    root_path = (scope.get("root_path") or "").rstrip("/")
    candidates = {path}
    if root_path and path.startswith(root_path):
        candidates.add(path[len(root_path):] or "/")
    for candidate in candidates:
        normalized = candidate.rstrip("/") or "/"
        if normalized in DOCS_PATHS:
            return True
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
    也会在本地开发/内网 HTTP 部署里制造误导。`docs_enabled=False` 时即使请求
    `/docs` 等路径（会 404）也不下发文档页的宽松 CSP，避免 404 响应带
    `unsafe-inline`/CDN 来源。
    """

    def __init__(self, app: ASGIApp, *, docs_enabled: bool = True) -> None:
        self.app = app
        self.docs_enabled = docs_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        csp = (
            CSP_DOCS
            if self.docs_enabled and _is_docs_path(scope)
            else CSP_API
        )
        extra: list[tuple[bytes, bytes]] = [
            *SECURITY_HEADERS,
            (b"content-security-policy", csp.encode("latin-1")),
        ]
        if request_is_https(
            scope,
            trust_proxy_headers=scope_trusts_forwarded_headers(scope),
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
