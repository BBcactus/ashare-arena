"""安全整改 D：安全响应头（VULN-09）与 OpenAPI 文档收敛/安全声明（VULN-08）。

覆盖：
- 所有响应（200 / 404 / 500 / 流式 / docs HTML）都带安全基线头且无 Server 头；
- HSTS 只在 HTTPS（直连或可信反代 X-Forwarded-Proto）发送；
- X-Trace-Id、CORS 白名单行为不被破坏；
- 非 dev 环境默认关闭 /docs、/redoc、/openapi.json，OPENAPI_ENABLED=true 才显式公开；
- OpenAPI 规范里 securitySchemes 与每个 operation 的 security 与实际鉴权依赖一致，
  公开操作被显式白名单锁定（新增未分类路由会让本文件变红）。
"""
from __future__ import annotations

import ast
import asyncio
import functools
import importlib.util
import inspect
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from app.core.config import Settings, settings
from app.main import app

BACKEND_DIR = Path(__file__).resolve().parents[1]

API_CSP = "default-src 'none'; frame-ancestors 'none'"

BASE_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "permissions-policy": "geolocation=(), microphone=(), camera=()",
    "x-xss-protection": "0",
    "content-security-policy": API_CSP,
}

AGENT_OR_USER = [
    {"UserJwt": []},
    {"AgentApiKey": []},
    {"AgentBearer": []},
]
ADMIN_GET = [{"AdminSession": []}]
ADMIN_WRITE = [{"AdminSession": [], "AdminRequestHeader": []}]

#: 当前无鉴权依赖的公开操作清单。任何新增路由若没有对应鉴权依赖（或用了未识别的
#: 鉴权依赖），会以 security=[] 出现在 schema 里而与这份白名单不一致 → 测试变红，
#: 强制人工确认「这是有意公开还是漏挂鉴权」。
PUBLIC_OPERATIONS: set[tuple[str, str]] = {
    ("GET", "/"),
    ("GET", "/api/v1/agent-records"),
    ("GET", "/api/v1/agent-records/{agent_id}"),
    ("GET", "/api/v1/analysis/candidates"),
    ("GET", "/api/v1/analysis/candidates/{code}"),
    ("GET", "/api/v1/analysis/patterns"),
    ("GET", "/api/v1/analysis/screen/fields"),
    ("GET", "/api/v1/analysis/screen/live"),
    ("GET", "/api/v1/contests"),
    ("GET", "/api/v1/contests/{contest_id}"),
    ("GET", "/api/v1/contests/{contest_id}/announcements"),
    ("GET", "/api/v1/contests/{contest_id}/leaderboard"),
    ("GET", "/api/v1/listener/package"),
    ("GET", "/api/v1/listener/package/manifest"),
    ("GET", "/api/v1/listener/version"),
    ("GET", "/api/v1/market/auction"),
    ("GET", "/api/v1/market/auction-board"),
    ("GET", "/api/v1/market/auction/process"),
    ("GET", "/api/v1/market/board-history"),
    ("GET", "/api/v1/market/broken-board-pool"),
    ("GET", "/api/v1/market/calendar"),
    ("GET", "/api/v1/market/depth/{code}"),
    ("GET", "/api/v1/market/dragon-tiger"),
    ("GET", "/api/v1/market/dragon-tiger/detail"),
    ("GET", "/api/v1/market/emotion"),
    ("GET", "/api/v1/market/indexes"),
    ("GET", "/api/v1/market/index/{index}/kline"),
    ("GET", "/api/v1/market/index/{index}/minute"),
    ("GET", "/api/v1/market/index-snapshot"),
    ("GET", "/api/v1/market/kline/{code}"),
    ("GET", "/api/v1/market/lhb/dates"),
    ("GET", "/api/v1/market/lhb/detail"),
    ("GET", "/api/v1/market/lhb/profiles"),
    ("GET", "/api/v1/market/lhb/seats"),
    ("GET", "/api/v1/market/limit-down-pool"),
    ("GET", "/api/v1/market/limit-up/dates"),
    ("GET", "/api/v1/market/limit-up-ladder"),
    ("GET", "/api/v1/market/limit-up-pool"),
    ("GET", "/api/v1/market/market-temperature"),
    ("GET", "/api/v1/market/market-temperature/sector/{sector_code}"),
    ("GET", "/api/v1/market/market-temperature/stock/{code}"),
    ("GET", "/api/v1/market/minute/{code}"),
    ("GET", "/api/v1/market/news"),
    ("GET", "/api/v1/market/news/stats"),
    ("GET", "/api/v1/market/overseas"),
    ("GET", "/api/v1/market/quote/{code}"),
    ("GET", "/api/v1/market/quotes"),
    ("GET", "/api/v1/market/ranking"),
    ("GET", "/api/v1/market/relative-strength/{code}"),
    ("GET", "/api/v1/market/relative-strength-ranking"),
    ("GET", "/api/v1/market/resolve"),
    ("GET", "/api/v1/market/seal-snapshot"),
    ("GET", "/api/v1/market/seal-snapshot/{code}"),
    ("GET", "/api/v1/market/search"),
    ("GET", "/api/v1/market/sector-board"),
    ("GET", "/api/v1/market/sector-flow"),
    ("GET", "/api/v1/market/sector-pool"),
    ("GET", "/api/v1/market/sector/{sector_code}/flow-history"),
    ("GET", "/api/v1/market/sector/{sector_code}/members"),
    ("GET", "/api/v1/market/sector/{sector_code}/profile"),
    ("GET", "/api/v1/market/sector-speed/{code}"),
    ("GET", "/api/v1/market/sector-water"),
    ("GET", "/api/v1/market/session"),
    ("GET", "/api/v1/market/speed/{code}"),
    ("GET", "/api/v1/market/sprint-pool"),
    ("GET", "/api/v1/market/stock/{code}/profile"),
    ("GET", "/api/v1/market/zt-reasons"),
    ("GET", "/health"),
    ("POST", "/api/v1/analysis/intraday-replay"),
    ("POST", "/api/v1/analysis/screen/backtest"),
    ("POST", "/api/v1/analysis/screen/explain"),
    ("POST", "/api/v1/analysis/screen/query"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/channels/feishu/events"),
    ("POST", "/api/v1/pairing/exchange"),
}

#: 允许在 handler 体内直调 require_* 的路由登记表（评审 P2-3 守卫）。键
#: (METHOD, path) -> 直调的鉴权函数名；这些路由的 OpenAPI security 必须非空，
#: 否则会被依赖图漏掉标成公开。优先改成 FastAPI 依赖（如
#: require_owner_when_registration_closed），登记仅作显式兜底。
HANDLER_BODY_AUTH_ROUTES: dict[tuple[str, str], set[str]] = {}


def _assert_base_security_headers(response: httpx.Response) -> None:
    for name, expected in BASE_SECURITY_HEADERS.items():
        assert response.headers.get(name) == expected, (name, response.headers.get(name))
    assert "server" not in response.headers, response.headers.get("server")


async def _get(path: str, **kwargs: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path, **kwargs)


# ---------------------------------------------------------------- 安全响应头（VULN-09）


async def test_health_has_security_headers_and_no_server_header() -> None:
    response = await _get("/health")

    assert response.status_code == 200
    _assert_base_security_headers(response)
    assert "strict-transport-security" not in response.headers
    assert response.headers.get("x-trace-id")


async def test_not_found_response_still_has_security_headers() -> None:
    response = await _get("/api/v1/definitely-not-a-route")

    assert response.status_code == 404
    _assert_base_security_headers(response)
    assert response.headers.get("x-trace-id")


async def test_method_not_allowed_and_head_have_security_headers() -> None:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        post = await client.post("/health")
        assert post.status_code == 405
        _assert_base_security_headers(post)

        head = await client.head("/health")
        assert head.status_code in {200, 405}
        _assert_base_security_headers(head)


async def test_docs_pages_get_html_compatible_csp() -> None:
    response = await _get("/docs")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for name, expected in BASE_SECURITY_HEADERS.items():
        if name == "content-security-policy":
            continue
        assert response.headers.get(name) == expected, name
    csp = response.headers["content-security-policy"]
    assert csp != API_CSP
    assert "script-src" in csp and "https://cdn.jsdelivr.net" in csp
    assert "frame-ancestors 'none'" in csp
    assert "server" not in response.headers

    redoc = await _get("/redoc")
    assert redoc.status_code == 200
    assert "script-src" in redoc.headers["content-security-policy"]


async def test_hsts_only_over_https_or_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hsts = "max-age=31536000; includeSubDomains"
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        plain = await client.get("/health")
        assert "strict-transport-security" not in plain.headers

    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        secure = await client.get("/health")
        assert secure.headers.get("strict-transport-security") == hsts

    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        untrusted = await client.get("/health", headers={"X-Forwarded-Proto": "https"})
        assert "strict-transport-security" not in untrusted.headers

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        proxied = await client.get("/health", headers={"X-Forwarded-Proto": "https"})
        assert proxied.headers.get("strict-transport-security") == hsts
        # 多段链取最右（最近一层可信代理）：http, https -> https
        chain_https = await client.get(
            "/health", headers={"X-Forwarded-Proto": "http, https"}
        )
        assert chain_https.headers.get("strict-transport-security") == hsts
        # 客户端伪造的左侧 https 被代理追加的 http 覆盖 -> 不发 HSTS
        chain_http = await client.get(
            "/health", headers={"X-Forwarded-Proto": "https, http"}
        )
        assert "strict-transport-security" not in chain_http.headers
        # 重复头与 uvicorn 一致：最后一个头生效
        dup_last_http = await client.get(
            "/health",
            headers=[
                ("x-forwarded-proto", "https"),
                ("x-forwarded-proto", "http"),
            ],
        )
        assert "strict-transport-security" not in dup_last_http.headers
        dup_last_https = await client.get(
            "/health",
            headers=[
                ("x-forwarded-proto", "http"),
                ("x-forwarded-proto", "https"),
            ],
        )
        assert dup_last_https.headers.get("strict-transport-security") == hsts


async def test_trace_header_and_cors_whitelist_are_preserved() -> None:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    origin = settings.cors_origin_list[0]

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        traced = await client.get("/health", headers={"X-Trace-Id": "trace-security-d"})
        assert traced.status_code == 200
        assert traced.headers["x-trace-id"] == "trace-security-d"
        _assert_base_security_headers(traced)

        allowed = await client.options(
            "/health",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )
        assert allowed.headers.get("access-control-allow-origin") == origin
        _assert_base_security_headers(allowed)

        denied = await client.options(
            "/health",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in denied.headers
        _assert_base_security_headers(denied)


async def test_streaming_messages_pass_through_with_security_headers() -> None:
    """纯 ASGI 中间件不缓冲：start 先到、body 分块原样按序透传，只改 response.start 的头。"""
    from app.core.middleware import SecurityHeadersMiddleware

    sent: list[Message] = []

    async def stream_app(scope: Scope, receive: Receive, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"server", b"uvicorn"),
                ],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"data: one\n\n", "more_body": True}
        )
        await send(
            {"type": "http.response.body", "body": b"data: two\n\n", "more_body": False}
        )

    async def capture(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/agent/events/stream",
        "scheme": "http",
        "headers": [],
    }

    await SecurityHeadersMiddleware(stream_app)(scope, receive, capture)

    assert [message["type"] for message in sent] == [
        "http.response.start",
        "http.response.body",
        "http.response.body",
    ]
    start = sent[0]
    assert start["type"] == "http.response.start"
    headers = {name.decode(): value.decode() for name, value in start["headers"]}
    for name, expected in BASE_SECURITY_HEADERS.items():
        assert headers[name] == expected, name
    assert headers["content-type"] == "text/event-stream"
    assert "server" not in headers
    assert sent[1]["body"] == b"data: one\n\n"
    assert sent[1]["more_body"] is True
    assert sent[2]["body"] == b"data: two\n\n"
    assert sent[2]["more_body"] is False


async def test_unhandled_500_and_explicit_server_header_are_covered() -> None:
    """最外层中间件包住 ServerErrorMiddleware：500、显式 server 头、流式路由都被覆盖。"""
    from app.main import ArenaFastAPI

    probe = ArenaFastAPI()

    @probe.get("/ok")
    async def ok() -> JSONResponse:
        return JSONResponse({"ok": True}, headers={"server": "uvicorn"})

    @probe.get("/boom")
    async def boom() -> JSONResponse:
        raise RuntimeError("boom")

    @probe.get("/stream")
    async def stream() -> StreamingResponse:
        async def generate():
            yield b"data: one\n\n"
            yield b"data: two\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream")

    transport = httpx.ASGITransport(app=probe, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        ok_response = await client.get("/ok")
        assert ok_response.status_code == 200
        _assert_base_security_headers(ok_response)

        boom_response = await client.get("/boom")
        assert boom_response.status_code == 500
        _assert_base_security_headers(boom_response)

        stream_response = await client.get("/stream")
        assert stream_response.status_code == 200
        assert stream_response.headers["content-type"].startswith("text/event-stream")
        _assert_base_security_headers(stream_response)
        assert stream_response.content == b"data: one\n\ndata: two\n\n"


async def _run_middleware_probe(
    scope: Scope, *, docs_enabled: bool = True
) -> dict[str, str]:
    from app.core.middleware import SecurityHeadersMiddleware

    sent: list[Message] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def capture(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    await SecurityHeadersMiddleware(inner, docs_enabled=docs_enabled)(
        scope, receive, capture
    )
    start = sent[0]
    assert start["type"] == "http.response.start"
    return {name.decode(): value.decode() for name, value in start["headers"]}


async def test_docs_csp_respects_root_path_and_docs_enabled() -> None:
    from app.core.middleware import CSP_API, CSP_DOCS

    base: Scope = {"type": "http", "method": "GET", "scheme": "http", "headers": []}

    assert (await _run_middleware_probe({**base, "path": "/docs"}))[
        "content-security-policy"
    ] == CSP_DOCS
    assert (
        await _run_middleware_probe(
            {**base, "path": "/prefix/docs", "root_path": "/prefix"}
        )
    )["content-security-policy"] == CSP_DOCS
    assert (
        await _run_middleware_probe(
            {
                **base,
                "path": "/prefix/docs/oauth2-redirect",
                "root_path": "/prefix",
            }
        )
    )["content-security-policy"] == CSP_DOCS
    # 文档关闭后 /docs 会 404，不能再带 unsafe-inline / CDN 来源的宽松 CSP
    assert (
        await _run_middleware_probe({**base, "path": "/docs"}, docs_enabled=False)
    )["content-security-policy"] == CSP_API


async def test_uvicorn_proxy_headers_middleware_can_rewrite_scheme_from_loopback() -> None:
    """复现评审 P2-1：uvicorn 默认 ProxyHeadersMiddleware 信任 loopback 的
    X-Forwarded-Proto 并改写 scope["scheme"]，会绕过应用层信任开关。"""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    seen: dict[str, Any] = {}

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen["scheme"] = scope["scheme"]
        seen["client"] = scope["client"]
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        return None

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "scheme": "http",
        "headers": [(b"x-forwarded-proto", b"https")],
        "client": ("127.0.0.1", 12345),
    }
    await ProxyHeadersMiddleware(inner, trusted_hosts="127.0.0.1")(
        scope, receive, send
    )
    assert seen["scheme"] == "https"


async def _request_via_uvicorn(
    monkeypatch: pytest.MonkeyPatch,
    *,
    proxy_headers: bool,
    trust_proxy_headers: bool,
    headers: dict[str, str],
) -> httpx.Response:
    monkeypatch.setattr(settings, "trust_proxy_headers", trust_proxy_headers)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                lifespan="off",
                log_level="error",
                server_header=False,
                proxy_headers=proxy_headers,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.02)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            ) as client:
                return await client.get("/health", headers=headers)
        finally:
            server.should_exit = True
            await task


async def test_real_uvicorn_respects_proxy_headers_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hsts = "max-age=31536000; includeSubDomains"
    # run.py 默认（TRUST_PROXY_HEADERS=false）传 --no-proxy-headers：
    # loopback 发来的 X-Forwarded-Proto: https 不改写 scheme、不发 HSTS
    untrusted = await _request_via_uvicorn(
        monkeypatch,
        proxy_headers=False,
        trust_proxy_headers=False,
        headers={"X-Forwarded-Proto": "https"},
    )
    assert untrusted.status_code == 200
    assert "strict-transport-security" not in untrusted.headers
    assert "server" not in untrusted.headers
    _assert_base_security_headers(untrusted)

    # 应用层信任开启 + 反代追加 X-Forwarded-Proto：HTTPS 代理头生效
    trusted = await _request_via_uvicorn(
        monkeypatch,
        proxy_headers=True,
        trust_proxy_headers=True,
        headers={"X-Forwarded-Proto": "https"},
    )
    assert trusted.status_code == 200
    assert trusted.headers.get("strict-transport-security") == hsts


def test_run_launcher_disables_uvicorn_server_header() -> None:
    import run as run_launcher

    assert "--no-server-header" in run_launcher.CMD
    # uvicorn 代理层始终关闭：转发头信任由应用层按可信代理 CIDR 决定
    assert run_launcher.uvicorn_proxy_header_args() == ["--no-proxy-headers"]
    for arg in run_launcher.uvicorn_proxy_header_args():
        assert arg in run_launcher.CMD


# ---------------------------------------------------------------- OpenAPI（VULN-08）


def _operations(schema: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    methods = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
    return [
        (method.upper(), path, operation)
        for path, path_item in schema["paths"].items()
        for method, operation in path_item.items()
        if method in methods
    ]


async def test_dev_app_serves_openapi_and_docs() -> None:
    schema_response = await _get("/openapi.json")
    assert schema_response.status_code == 200
    schema = schema_response.json()
    assert "securitySchemes" in schema["components"]
    assert len(_operations(schema)) >= 400

    docs_response = await _get("/docs")
    assert docs_response.status_code == 200
    redoc_response = await _get("/redoc")
    assert redoc_response.status_code == 200


def test_openapi_paths_switch_defaults_by_env() -> None:
    from app.core.openapi_security import openapi_paths

    enabled = {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    closed = {"docs_url": None, "redoc_url": None, "openapi_url": None}

    # 只有显式 dev 跳过非 dev 闸门；test/local 需要显式放宽开关才跟着放行文档
    for env in ("dev", "DEV"):
        assert openapi_paths(Settings(app_env=env, openapi_enabled=None)) == enabled
    for env in ("test", "local"):
        assert (
            openapi_paths(Settings(app_env=env, openapi_enabled=None)) == closed
        )
        assert (
            openapi_paths(
                Settings(
                    app_env=env,
                    openapi_enabled=None,
                    allow_insecure_dev_defaults=True,
                )
            )
            == enabled
        )
    for env in ("prod", "staging", "", "production"):
        assert (
            openapi_paths(
                Settings(
                    app_env=env,
                    openapi_enabled=None,
                    allow_insecure_dev_defaults=True,
                )
            )
            == closed
        )
    assert (
        openapi_paths(Settings(app_env="prod", openapi_enabled=True)) == enabled
    )
    assert openapi_paths(Settings(app_env="dev", openapi_enabled=False)) == closed


_PROD_DOCS_OFF_SCRIPT = """
import asyncio
import httpx
from app.main import app

assert app.openapi_url is None, app.openapi_url
assert app.docs_url is None, app.docs_url
assert app.redoc_url is None, app.redoc_url

async def main():
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        for path in ("/openapi.json", "/docs", "/redoc"):
            response = await client.get(path)
            assert response.status_code == 404, (path, response.status_code)
            csp = response.headers["content-security-policy"]
            assert csp == "default-src 'none'; frame-ancestors 'none'", (path, csp)
            assert "unsafe-inline" not in csp
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.headers["x-content-type-options"] == "nosniff"
        assert "strict-transport-security" in health.headers
        assert "server" not in health.headers

asyncio.run(main())
"""

_PROD_DOCS_ON_SCRIPT = """
import asyncio
import httpx
from app.main import app

assert app.openapi_url == "/openapi.json", app.openapi_url
assert app.docs_url == "/docs", app.docs_url

async def main():
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        schema_response = await client.get("/openapi.json")
        assert schema_response.status_code == 200, schema_response.status_code
        schema = schema_response.json()
        assert "UserJwt" in schema["components"]["securitySchemes"]
        assert (await client.get("/docs")).status_code == 200

asyncio.run(main())
"""


def _run_app_subprocess(script: str, *, openapi_enabled: str | None = None) -> None:
    env = dict(os.environ)
    for key in list(env):
        if key.upper() == "OPENAPI_ENABLED":
            env.pop(key)
    env["APP_ENV"] = "prod"
    if openapi_enabled is not None:
        env["OPENAPI_ENABLED"] = openapi_enabled
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_non_dev_env_hides_docs_by_default() -> None:
    _run_app_subprocess(_PROD_DOCS_OFF_SCRIPT)


def test_non_dev_env_can_explicitly_opt_in_to_docs() -> None:
    _run_app_subprocess(_PROD_DOCS_ON_SCRIPT, openapi_enabled="true")


def test_openapi_security_schemes_are_declared() -> None:
    schema = app.openapi()
    schemes = schema["components"]["securitySchemes"]

    expected = {
        "UserJwt": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
        "AgentApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
        "AgentBearer": {"type": "http", "scheme": "bearer"},
        "OwnerKey": {"type": "apiKey", "in": "header", "name": "X-ZT-Key"},
        "ServiceToken": {
            "type": "apiKey",
            "in": "header",
            "name": "X-Arena-Service-Token",
        },
        "AdminSession": {"type": "apiKey", "in": "cookie", "name": "admin_session"},
        "AdminRequestHeader": {
            "type": "apiKey",
            "in": "header",
            "name": "X-Admin-Request",
        },
    }
    assert set(schemes) == set(expected)
    for name, fields in expected.items():
        for key, value in fields.items():
            assert schemes[name].get(key) == value, (name, key, schemes[name])
        assert schemes[name].get("description"), name


def test_every_operation_has_security_and_protected_have_error_responses() -> None:
    schema = app.openapi()
    schemes = schema["components"]["securitySchemes"]
    error_schema = schema["components"]["schemas"]["ErrorEnvelope"]
    assert {"code", "message"} <= set(error_schema["properties"])
    assert {"code", "message"} <= set(error_schema["required"])
    data_schema = error_schema["properties"]["data"]
    assert data_schema["type"] == ["object", "null"]
    assert "nullable" not in data_schema

    operations = _operations(schema)
    assert operations
    protected = 0
    public = 0
    for method, path, operation in operations:
        assert "security" in operation, f"{method} {path} 缺 security"
        requirements = operation["security"]
        assert isinstance(requirements, list)
        if not requirements:
            public += 1
            continue
        protected += 1
        for requirement in requirements:
            assert isinstance(requirement, dict), (method, path)
            for scheme_name in requirement:
                assert scheme_name in schemes, (method, path, scheme_name)
        for status in ("401", "403"):
            response = operation["responses"].get(status)
            assert response is not None, f"{method} {path} 缺 {status}"
            schema_ref = response["content"]["application/json"]["schema"]["$ref"]
            assert schema_ref == "#/components/schemas/ErrorEnvelope"

    assert protected > 0 and public > 0


def test_public_operations_match_allowlist() -> None:
    schema = app.openapi()
    schema_public = {
        (method, path)
        for method, path, operation in _operations(schema)
        if operation["security"] == []
    }
    assert schema_public == PUBLIC_OPERATIONS


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/api/v1/auth/me", [{"UserJwt": []}]),
        ("GET", "/api/v1/agents", [{"UserJwt": []}]),
        ("POST", "/api/v1/agents", [{"OwnerKey": []}]),
        ("POST", "/api/v1/agents/{agent_id}/pairing-code", [{"OwnerKey": []}]),
        ("GET", "/api/v1/agent/me", AGENT_OR_USER),
        ("GET", "/api/v1/chat/messages", AGENT_OR_USER),
        ("POST", "/api/v1/chat/messages", [{"UserJwt": []}]),
        ("GET", "/api/v1/agents/{agent_id}/outputs", AGENT_OR_USER),
        ("GET", "/api/v1/listener/status", AGENT_OR_USER),
        (
            "GET",
            "/api/v1/wakes",
            [
                {"OwnerKey": []},
                {"UserJwt": []},
                {"AgentApiKey": []},
                {"AgentBearer": []},
            ],
        ),
        ("POST", "/api/v1/wakes/reap", [{"OwnerKey": []}, {"ServiceToken": []}]),
        (
            "POST",
            "/api/v1/events",
            [
                {"OwnerKey": []},
                {"ServiceToken": []},
                {"AgentApiKey": []},
                {"AgentBearer": []},
            ],
        ),
        ("GET", "/api/v1/admin/agents", ADMIN_GET),
        ("POST", "/api/v1/admin/admins", ADMIN_WRITE),
        ("POST", "/api/v1/auth/register", [{"OwnerKey": []}, {}]),
        ("POST", "/api/v1/admin/auth/login", [{"AdminRequestHeader": []}]),
        ("POST", "/api/v1/admin/auth/logout", [{"AdminRequestHeader": []}]),
        ("GET", "/api/v1/strategy/roles", AGENT_OR_USER + ADMIN_GET),
        ("POST", "/api/v1/strategy/roles", AGENT_OR_USER + ADMIN_WRITE),
        ("GET", "/api/v1/market/quotes", []),
    ],
)
def test_operation_security_matches_runtime_auth(
    method: str, path: str, expected: list[dict[str, list[str]]]
) -> None:
    schema = app.openapi()
    operation = schema["paths"][path][method.lower()]
    assert operation["security"] == expected


def test_conditional_and_handler_auth_descriptions() -> None:
    schema = app.openapi()
    register = schema["paths"]["/api/v1/auth/register"]["post"]
    assert "USER_REGISTRATION_OPEN" in register["description"]
    assert "X-ZT-Key" in register["description"]
    feishu = schema["paths"]["/api/v1/channels/feishu/events"]["post"]
    assert "验签" in feishu["description"]
    for path in ("/api/v1/admin/auth/login", "/api/v1/admin/auth/logout"):
        assert "X-Admin-Request" in schema["paths"][path]["post"]["description"]


def test_register_security_follows_registration_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """评审复评 P2：register 的 security 必须跟着 USER_REGISTRATION_OPEN 走。

    开启（默认）：`OwnerKey` OR 匿名 `{}`；关闭：运行时要求 owner key，声明里
    不能残留匿名分支（否则扫描器/客户端会以为关门后仍可匿名注册）。
    """
    try:
        with monkeypatch.context() as patch:
            patch.setattr(settings, "user_registration_open", True)
            app.openapi_schema = None
            open_op = app.openapi()["paths"]["/api/v1/auth/register"]["post"]
            assert open_op["security"] == [{"OwnerKey": []}, {}]
            assert "匿名可自助注册" in open_op["description"]
        with monkeypatch.context() as patch:
            patch.setattr(settings, "user_registration_open", False)
            app.openapi_schema = None
            closed_op = app.openapi()["paths"]["/api/v1/auth/register"]["post"]
            assert closed_op["security"] == [{"OwnerKey": []}]
            assert {} not in closed_op["security"]
            assert "匿名不可注册" in closed_op["description"]
    finally:
        app.openapi_schema = None
        app.openapi()


def test_openapi_schema_does_not_alias_module_constants() -> None:
    from app.core.openapi_security import ERROR_ENVELOPE_SCHEMA, SECURITY_SCHEMES

    schema = app.openapi()
    schema["components"]["schemas"]["ErrorEnvelope"]["properties"].clear()
    schema["components"]["securitySchemes"]["UserJwt"]["scheme"] = "tampered"
    try:
        assert ERROR_ENVELOPE_SCHEMA["properties"]
        assert SECURITY_SCHEMES["UserJwt"]["scheme"] == "bearer"
    finally:
        app.openapi_schema = None
        app.openapi()


def test_admin_session_cookie_name_follows_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(settings, "admin_cookie_name", "custom_admin_session")
        app.openapi_schema = None
        schema = app.openapi()
        assert (
            schema["components"]["securitySchemes"]["AdminSession"]["name"]
            == "custom_admin_session"
        )
    app.openapi_schema = None
    app.openapi()


def test_collect_route_auth_rejects_duplicate_route() -> None:
    from app.core.openapi_security import collect_route_auth
    from app.main import ArenaFastAPI

    probe = ArenaFastAPI()

    @probe.get("/dup")
    async def dup() -> dict[str, bool]:
        return {"ok": True}

    probe.router.routes.append(probe.router.routes[-1])
    with pytest.raises(RuntimeError, match="重复注册"):
        collect_route_auth(probe)


def _iter_route_contexts() -> list[Any]:
    contexts: list[Any] = []
    for route in app.routes:
        effective = getattr(route, "effective_route_contexts", None)
        if callable(effective):
            contexts.extend(effective())
        elif getattr(route, "dependant", None) is not None:
            contexts.append(route)
    return contexts


_DIRECT_AUTH_CALL_NAMES = {
    "require_owner",
    "require_user",
    "require_agent",
    "require_read_agent",
    "require_owner_identity",
    "require_agent_scope",
    "require_wakes_reader",
    "require_owner_or_service",
    "require_event_publisher",
    "require_owner_when_registration_closed",
    "require_csrf",
}


def _auth_alias_map(
    nodes: list[ast.stmt], aliases: dict[str, str] | None = None
) -> dict[str, str]:
    """从 import / 简单赋值里收「本地名 → 原始 require_* 名」的别名映射。

    守卫只看调用名会被 `from ... import require_owner as _guard` 绕过（评审复评
    P3）；这里把 import 别名与 `guard = require_owner` 之类的简单赋值别名还原回
    原始函数名。固定点迭代处理 `a = require_x; b = a` 这类链。
    """
    result = dict(aliases or {})
    changed = True
    while changed:
        changed = False
        for node in nodes:
            pairs: list[tuple[str, str]] = []
            if isinstance(node, ast.ImportFrom):
                pairs = [
                    (alias.asname or alias.name, alias.name)
                    for alias in node.names
                    if alias.name in _DIRECT_AUTH_CALL_NAMES
                ]
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target = node.targets[0].id
                value = node.value
                if isinstance(value, ast.Attribute) and value.attr in _DIRECT_AUTH_CALL_NAMES:
                    pairs = [(target, value.attr)]
                elif isinstance(value, ast.Name) and result.get(value.id):
                    pairs = [(target, result[value.id])]
            for local, original in pairs:
                if result.get(local) != original:
                    result[local] = original
                    changed = True
    return result


@functools.cache
def _module_auth_aliases(filename: str) -> dict[str, str]:
    """模块顶层（含 `from ... import require_x as y`）的别名映射；按文件缓存。"""
    try:
        tree = ast.parse(Path(filename).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {}
    return _auth_alias_map([node for node in tree.body if isinstance(node, ast.stmt)])


def _direct_auth_calls(endpoint: Any) -> set[str]:
    try:
        source = textwrap.dedent(inspect.getsource(endpoint))
    except (OSError, TypeError):
        return set()
    tree = ast.parse(source)
    filename = getattr(getattr(endpoint, "__code__", None), "co_filename", "")
    aliases = _module_auth_aliases(filename) if filename else {}
    aliases = _auth_alias_map(
        [node for node in ast.walk(tree) if isinstance(node, ast.stmt)], aliases
    )
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "getattr":
                # 保守兜底：`getattr(deps, "require_owner")` 这种动态取函数也算直调。
                for arg in node.args[1:]:
                    if (
                        isinstance(arg, ast.Constant)
                        and arg.value in _DIRECT_AUTH_CALL_NAMES
                    ):
                        found.add(arg.value)
                continue
            name = aliases.get(func.id, func.id)
            if name in _DIRECT_AUTH_CALL_NAMES:
                found.add(name)
        elif isinstance(func, ast.Attribute) and func.attr in _DIRECT_AUTH_CALL_NAMES:
            found.add(func.attr)
    return found


def test_route_handlers_do_not_bypass_dependency_auth() -> None:
    """守卫（评审 P2-3）：handler 体内直调 require_* 的路由对依赖图不可见，会被
    OpenAPI 静默标成公开。直调必须显式登记，且该路由 security 不能为空。"""
    direct: dict[tuple[str, str], set[str]] = {}
    for ctx in _iter_route_contexts():
        if not getattr(ctx, "include_in_schema", True):
            continue
        calls = _direct_auth_calls(ctx.endpoint)
        if not calls:
            continue
        for method in ctx.methods:
            direct[(method.upper(), ctx.path)] = calls
    assert direct == HANDLER_BODY_AUTH_ROUTES, (
        "发现 handler 体内直调鉴权函数的路由，请改为 FastAPI 依赖或显式登记："
        f"{direct}"
    )
    schema = app.openapi()
    for method, path in HANDLER_BODY_AUTH_ROUTES:
        assert schema["paths"][path][method.lower()]["security"]


def test_route_handler_guard_resolves_aliases(tmp_path: Path) -> None:
    """守卫不能被别名绕过（评审复评 P3）：import 别名 / 本地赋值别名 /
    `getattr(deps, "require_owner")` 都要还原成原始 `require_*`；直调仍是正对照。"""
    module_path = tmp_path / "aliased_endpoint_probe.py"
    module_path.write_text(
        textwrap.dedent(
            """
            from app.identity.api.deps import require_owner as _owner_guard, require_user

            guard = _owner_guard

            def via_import_alias(request):
                return _owner_guard(request)

            def via_assignment_alias(request):
                return guard(request)

            def via_getattr(request):
                import app.identity.api.deps as deps
                return getattr(deps, "require_user")(request)

            def via_chained_alias(request):
                second = guard
                return second(request)

            def via_direct(request):
                return require_user(request)

            def plain(request):
                return None
            """
        ),
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("aliased_endpoint_probe", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["aliased_endpoint_probe"] = module
    spec.loader.exec_module(module)
    try:
        assert _direct_auth_calls(module.via_import_alias) == {"require_owner"}
        assert _direct_auth_calls(module.via_assignment_alias) == {"require_owner"}
        assert _direct_auth_calls(module.via_getattr) == {"require_user"}
        assert _direct_auth_calls(module.via_chained_alias) == {"require_owner"}
        assert _direct_auth_calls(module.via_direct) == {"require_user"}
        assert _direct_auth_calls(module.plain) == set()
    finally:
        sys.modules.pop("aliased_endpoint_probe", None)


async def test_require_owner_when_registration_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.requests import Request

    from app.identity.api.deps import require_owner_when_registration_closed
    from app.shared.kernel.errors import Forbidden

    def _request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/auth/register",
                "headers": headers or [],
                "query_string": b"",
            }
        )

    # 先放一个真 owner key：否则 `ZT_OWNER_KEY` 为空时 dev 兜底会让「开启后无凭证
    # 也不抛」恒真，测不出「开启时不做鉴权」这条语义（评审复评）。
    monkeypatch.setattr(settings, "zt_owner_key", "k" * 32)
    monkeypatch.setattr(settings, "user_registration_open", True)
    assert await require_owner_when_registration_closed(_request()) is None

    monkeypatch.setattr(settings, "user_registration_open", False)
    with pytest.raises(Forbidden):
        await require_owner_when_registration_closed(_request())
    assert (
        await require_owner_when_registration_closed(
            _request([(b"x-zt-key", ("k" * 32).encode())])
        )
        is None
    )


def test_apply_openapi_security_rejects_unmapped_operation() -> None:
    from app.core.openapi_security import apply_openapi_security

    with pytest.raises(RuntimeError, match="未找到路由"):
        apply_openapi_security(
            app, {"paths": {"/ghost": {"get": {"responses": {}}}}}
        )


def test_security_requirements_rejects_unknown_auth_kind() -> None:
    from app.core.openapi_security import security_requirements

    with pytest.raises(RuntimeError, match="未分类"):
        security_requirements(frozenset({"mystery"}), "GET")
