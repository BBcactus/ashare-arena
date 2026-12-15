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

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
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
    ("GET", "/api/v1/risk/kill-switch"),
    ("GET", "/api/v1/risk/protection"),
    ("GET", "/api/v1/system/schedule"),
    ("GET", "/health"),
    ("POST", "/api/v1/admin/auth/login"),
    ("POST", "/api/v1/admin/auth/logout"),
    ("POST", "/api/v1/analysis/screen/explain"),
    ("POST", "/api/v1/analysis/screen/query"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/channels/feishu/events"),
    ("POST", "/api/v1/pairing/exchange"),
    ("POST", "/api/v1/system/expire-plans"),
    ("POST", "/api/v1/system/pulse"),
    ("POST", "/api/v1/system/schedule/run"),
    ("POST", "/api/v1/trading/roll-t1"),
}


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
        chain = await client.get("/health", headers={"X-Forwarded-Proto": "https, http"})
        assert chain.headers.get("strict-transport-security") == hsts
        wrong_order = await client.get(
            "/health", headers={"X-Forwarded-Proto": "http, https"}
        )
        assert "strict-transport-security" not in wrong_order.headers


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


def test_run_launcher_disables_uvicorn_server_header() -> None:
    import run as run_launcher

    assert "--no-server-header" in run_launcher.CMD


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

    for env in ("dev", "test", "local", "DEV"):
        assert openapi_paths(Settings(app_env=env, openapi_enabled=None)) == enabled
    for env in ("prod", "staging", "", "production"):
        assert openapi_paths(Settings(app_env=env, openapi_enabled=None)) == closed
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
            assert isinstance(requirement, dict) and requirement, (method, path)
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
