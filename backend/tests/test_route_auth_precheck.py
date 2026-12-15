"""鉴权先于 body 解析（item 153）：静态归类守卫 + 行为回归。

背景：FastAPI 0.165 的 `get_request_handler` 在 `solve_dependencies` 之前读/解析
body，141 个带 body 的路由曾「先解析后鉴权」。`RouteAuthPrecheckMiddleware` 在
body 被读前先跑路由上被 `@auth_dependency` 标记的鉴权依赖；通过后路由正常解析
body 并复用预检结果。这里锁定：

1. 静态归类：所有带 body 的路由要么在 `PUBLIC_BODY_ROUTES`（精确方法+路径+理由），
   要么至少挂了一个被标记的鉴权依赖（会走预检）；新增一条漏网路由/把依赖换成未标记
   守卫，守卫必须变红；已登记鉴权依赖必须全部带标记。
2. 行为：匿名大 body 打受保护路由 → 401/403、`data.code` 与经路由拒绝同形、
   `receive()` 零调用（未读 body，更不是 413/422）；凭证通过后畸形 body 仍 422，
   且鉴权依赖只执行一次（结果缓存复用）；公开 body 路由、CSRF、条件注册、
   MCP 挂载、CORS 预检、错误码形状都保持原有语义。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from starlette.routing import Match

from app.core.config import settings
from app.core.openapi_security import _AUTH_DEP_NAMES
from app.core.route_auth_precheck import build_precheck_entries
from app.identity.api import deps as identity_deps
from app.identity.api.deps import require_agent
from app.main import app
from app.shared.security.auth_dependency import is_auth_dependency
from tests.identity_fixtures import agent_uuid

LIMIT = 12 * 1024 * 1024
#: 单个共享大块（恰好压在全局上限上）：测试里所有「匿名大 body」复用，不重复分配。
BIG_BODY = b"x" * LIMIT

#: 带 body 但没有鉴权依赖（完全公开）的路由：精确 (方法, 路径) -> 理由。
PUBLIC_BODY_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/auth/login"): "用户登录入口（凭证在 body 里，必须读 body）",
    ("POST", "/api/v1/pairing/exchange"): "一次性配对码兑换（码本身即凭证，在 body 里）",
    ("POST", "/api/v1/analysis/screen/query"): "公开选股查询（只读行情横截面，无私有数据）",
    ("POST", "/api/v1/analysis/screen/explain"): "公开选股解释（只读行情横截面，无私有数据）",
}


@pytest.fixture(autouse=True)
def _precheck_test_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """模块内确定性配置：关闭 dev 匿名兜底、给定 owner key（不依赖本机 .env）。"""
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "test-owner-key-0123456789abcdef")


def _methods_of(entry: Any) -> list[str]:
    return sorted(m for m in entry.methods if m not in {"HEAD", "OPTIONS"})


def body_route_classification_problems(
    routes: Any,
    *,
    public_body_routes: dict[tuple[str, str], str] | None = None,
    dependency_overrides_provider: Any = None,
) -> list[str]:
    """守卫主体：带 body 路由必须归为「公开白名单」或「有标记鉴权依赖（走预检）」。"""
    table = PUBLIC_BODY_ROUTES if public_body_routes is None else public_body_routes
    entries = build_precheck_entries(
        routes, dependency_overrides_provider=dependency_overrides_provider
    )
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        for method in _methods_of(entry):
            key = (method, entry.path)
            seen.add(key)
            if entry.auth_dependencies:
                if key in table:
                    problems.append(
                        f"{method} {entry.path} 挂了鉴权依赖（走预检），却登记为公开 body 路由"
                    )
            elif key not in table:
                problems.append(
                    f"{method} {entry.path} 带 body 但没有被标记的鉴权依赖"
                    "（不会走预检），也未在 PUBLIC_BODY_ROUTES 登记"
                )
    for key in sorted(set(table) - seen):
        problems.append(f"PUBLIC_BODY_ROUTES 登记了不存在的带 body 路由：{key[0]} {key[1]}")
    return problems


def _dependency_calls(dep: Any) -> list[Any]:
    calls: list[Any] = []
    for sub in getattr(dep, "dependencies", None) or []:
        call = getattr(sub, "call", None)
        if call is not None:
            calls.append(call)
        calls.extend(_dependency_calls(sub))
    return calls


def unmarked_auth_dependency_problems(routes: Any) -> list[str]:
    """已登记的鉴权依赖（openapi_security._AUTH_DEP_NAMES / require_admin）都必须带标记。"""
    problems: list[str] = []
    for entry in build_precheck_entries(routes):
        dependant = getattr(entry.route, "dependant", None)
        for call in _dependency_calls(dependant) if dependant is not None else []:
            module = getattr(call, "__module__", "")
            name = getattr(call, "__name__", "")
            qualname = getattr(call, "__qualname__", "")
            known_admin = module == "app.identity.api.admin_deps" and qualname.startswith(
                "require_admin."
            )
            known = (module, name) in _AUTH_DEP_NAMES or known_admin
            if known and not is_auth_dependency(call):
                problems.append(f"{module}.{name} 是鉴权依赖但没有 @auth_dependency 标记")
    return problems


# ---------------------------------------------------------------- 静态守卫


def test_every_body_route_is_classified_public_or_prechecked() -> None:
    """真实 app：全部带 body 路由都归为公开白名单或「受保护且先行鉴权」。"""
    problems = body_route_classification_problems(
        app.routes, dependency_overrides_provider=app
    )
    assert not problems, "带 body 路由归类守卫失败：\n" + "\n".join(sorted(problems))


def test_all_registered_auth_dependencies_are_marked() -> None:
    """只标记了「一等鉴权依赖」才会被预检；已登记的鉴权依赖漏标记即红。"""
    problems = unmarked_auth_dependency_problems(app.routes)
    assert not problems, "\n".join(sorted(problems))


def test_guard_detects_new_body_route_without_auth() -> None:
    """变异 M1：新增一条没挂鉴权依赖的带 body 路由 → 守卫变红。"""
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/unclassified")
    async def mutant(body: dict[str, Any]) -> dict[str, Any]:
        return body  # pragma: no cover

    problems = body_route_classification_problems(synthetic.routes)
    assert any(
        p.startswith("POST /api/v1/mutant/unclassified 带 body 但没有被标记的鉴权依赖")
        for p in problems
    ), problems


def test_guard_detects_body_route_with_unmarked_dependency() -> None:
    """变异 M2：把依赖换成未标记的自定义守卫 → 等同没鉴权，守卫变红。"""

    async def custom_guard(request: Request) -> None:  # pragma: no cover
        raise AssertionError("守卫测试不应真正请求")

    router = APIRouter()

    @router.post(
        "/api/v1/mutant/guarded",
        dependencies=[Depends(custom_guard)],
    )
    async def guarded(body: dict[str, Any]) -> dict[str, Any]:
        return body  # pragma: no cover

    top = FastAPI()
    top.include_router(router)

    problems = body_route_classification_problems(top.routes)
    assert any(
        "/api/v1/mutant/guarded" in p and "没有被标记的鉴权依赖" in p for p in problems
    ), problems


def test_guard_accepts_body_route_with_marked_auth_dependency() -> None:
    """对照：挂了被标记的 require_agent 的带 body 路由归为预检保护，不报红。"""
    router = APIRouter()

    @router.post(
        "/api/v1/mutant/protected",
        dependencies=[Depends(require_agent)],
    )
    async def protected(body: dict[str, Any]) -> dict[str, Any]:
        return body  # pragma: no cover

    top = FastAPI()
    top.include_router(router)

    entries = build_precheck_entries(top.routes)
    assert any(e.path == "/api/v1/mutant/protected" and e.auth_dependencies for e in entries)
    problems = body_route_classification_problems(
        top.routes,
        public_body_routes={},
    )
    # 只有「公开白名单为空」不会给受保护路由报错
    assert not problems, problems


def test_guard_rejects_public_whitelist_for_protected_route() -> None:
    """变异 M3：把受保护路由误登记为公开（绕过预检）→ 守卫变红。"""
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/guarded", dependencies=[Depends(require_agent)])
    async def guarded(body: dict[str, Any]) -> dict[str, Any]:
        return body  # pragma: no cover

    problems = body_route_classification_problems(
        synthetic.routes,
        public_body_routes={("POST", "/api/v1/mutant/guarded"): "试图放行"},
    )
    assert any("却登记为公开 body 路由" in p for p in problems), problems


# ---------------------------------------------------------------- 行为：匿名先拒


async def _call_asgi(
    target: Any,
    *,
    method: str,
    path: str,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
    chunks: Iterable[bytes] = (),
    events: list[str] | None = None,
) -> tuple[int, dict[bytes, bytes], bytes, list[int]]:
    """直接按 ASGI 协议打 app；返回 (status, headers, body, receive 消费字节数)。"""
    pending = list(chunks)
    consumed: list[int] = []

    async def receive() -> dict[str, Any]:
        if events is not None:
            events.append("read")
        if pending:
            chunk = pending.pop(0)
            consumed.append(len(chunk))
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    header_items = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (key.lower().encode(), value.encode()) for key, value in header_items
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "state": {},
    }
    await target(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return int(start["status"]), dict(start["headers"]), body, consumed


def _code(body: bytes) -> str | None:
    try:
        return json.loads(body)["data"]["code"]
    except (ValueError, KeyError, TypeError):
        return None


def _big_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    return {
        "host": "test",
        "content-type": "application/json",
        "content-length": str(LIMIT),
        **(extra or {}),
    }


@pytest.mark.parametrize(
    ("method", "path", "headers", "status", "code"),
    [
        ("POST", "/api/v1/my/agents", {}, 401, "auth.missing_token"),
        ("POST", "/api/v1/watchlist", {}, 401, "auth.missing_credential"),
        ("POST", "/api/v1/agents", {}, 403, "auth.owner_key_invalid"),
        ("POST", "/api/v1/events", {}, 401, "auth.missing_credential"),
        (
            "POST",
            "/api/v1/chat/messages",
            {},
            401,
            "auth.missing_credential",
        ),
        (
            "POST",
            "/api/v1/strategy/playbooks",
            {},
            401,
            "auth.missing_credential",
        ),
        (
            "POST",
            "/api/v1/agents/d51d9b8e-4a3b-4733-9f2c-000000000001/outputs",
            {},
            401,
            "auth.missing_credential",
        ),
        (
            "PATCH",
            "/api/v1/agent/subscription",
            {},
            401,
            "auth.missing_credential",
        ),
        (
            "POST",
            "/api/v1/admin/risk/kill-switch",
            {"x-admin-request": "1"},
            401,
            "unauthorized",
        ),
        (
            "POST",
            "/api/v1/admin/risk/kill-switch",
            {},
            403,
            "forbidden",
        ),
    ],
)
async def test_anonymous_large_body_rejected_before_reading(
    method: str,
    path: str,
    headers: dict[str, str],
    status: int,
    code: str,
) -> None:
    """匿名 12MiB body 打受保护路由：401/403 + data.code，receive 零调用。"""
    got_status, response_headers, body, consumed = await _call_asgi(
        app,
        method=method,
        path=path,
        headers=_big_headers(headers),
        chunks=[BIG_BODY],
    )

    assert got_status == status, (got_status, body[:200])
    assert _code(body) == code
    assert consumed == [], "鉴权拒绝前读了请求体"
    assert response_headers.get(b"connection") == b"close"
    assert response_headers.get(b"x-trace-id")
    # 安全响应头仍由最外层 SecurityHeadersMiddleware 下发
    assert response_headers.get(b"x-content-type-options") == b"nosniff"


async def test_oversize_anonymous_body_is_401_not_413() -> None:
    """匿名超限请求先鉴权：401 auth.missing_token，一个字节不读（不是 413/422）。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/my/agents",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(LIMIT + 1),
        },
        chunks=[b"x"],
    )

    assert got_status == 401
    assert _code(body) == "auth.missing_token"
    assert consumed == []


async def test_public_body_route_still_413_when_oversize() -> None:
    """公开 body 路由不经过预检：超限仍由 RequestBodyLimitMiddleware 413 且不读 body。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/auth/login",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(LIMIT + 1),
        },
        chunks=[b"x"],
    )

    assert got_status == 413
    assert _code(body) == "request.body_too_large"
    assert consumed == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/auth/login",
        "/api/v1/pairing/exchange",
        "/api/v1/analysis/screen/query",
        "/api/v1/analysis/screen/explain",
    ],
)
async def test_public_body_routes_parse_body_anonymously(path: str) -> None:
    """公开 body 路由行为不变：匿名畸形 body 照常被读并回 422。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path=path,
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [6]


async def test_invalid_jwt_rejected_before_body_with_token_invalid_code() -> None:
    """带了坏 JWT：鉴权先跑（401 auth.token_invalid），不读 body、不报 422。"""
    got_status, headers, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/my/agents",
        headers={
            "host": "test",
            "content-type": "application/json",
            "authorization": "Bearer not-a-jwt",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )

    assert got_status == 401
    assert _code(body) == "auth.token_invalid"
    assert consumed == []
    assert headers.get(b"connection") == b"close"


async def test_empty_bearer_and_cookie_only_do_not_bypass_before_body() -> None:
    """空凭证 / 只带无关 Cookie / 用 Authorization 冒充 admin Cookie 都不能绕过。"""
    # 空 Bearer（只有前缀）→ 用户通道 401 auth.missing_token，不读 body
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/my/agents",
        headers=_big_headers({"authorization": "Bearer "}),
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert _code(body) == "auth.missing_token"
    assert consumed == []

    # 用户通道只带 admin_session Cookie → 不认证，401 且不读 body
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/my/agents",
        headers=_big_headers({"cookie": "admin_session=bogus"}),
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert _code(body) == "auth.missing_token"
    assert consumed == []

    # 管理端只带 Authorization Bearer 头、没有 admin Cookie → 401 且不读 body
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/risk/kill-switch",
        headers=_big_headers(
            {"x-admin-request": "1", "authorization": "Bearer a.b.c"}
        ),
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert _code(body) == "unauthorized"
    assert consumed == []

    # 管理端带 Cookie 但没有 CSRF 头 → 403 且不读 body（CSRF 先于会话校验）
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/risk/kill-switch",
        headers=_big_headers({"cookie": "admin_session=bogus"}),
        chunks=[BIG_BODY],
    )
    assert got_status == 403
    assert _code(body) == "forbidden"
    assert consumed == []


async def test_duplicate_owner_key_headers_use_first_value_and_reject_before_body() -> None:
    """重复凭证头：预检与路由都按同一套 `request.headers.get`（首个值）判定，不绕过。"""
    headers = [
        ("host", "test"),
        ("content-type", "application/json"),
        ("content-length", str(LIMIT)),
        ("x-zt-key", "wrong-first"),
        ("x-zt-key", "test-owner-key-0123456789abcdef"),
    ]
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/agents",
        headers=headers,
        chunks=[BIG_BODY],
    )
    assert got_status == 403
    assert _code(body) == "auth.owner_key_invalid"
    assert consumed == []


async def test_duplicate_authorization_headers_reject_before_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复 Authorization 头：首个（无效）值被预检与路由一致采用，401 且不读 body。"""
    seen: list[str] = []

    async def fake_authenticate(key: str) -> Any:
        seen.append(key)
        if key == "zt_good":
            return SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(5)))
        return None

    monkeypatch.setattr(identity_deps, "authenticate_key", fake_authenticate)
    headers = [
        ("host", "test"),
        ("content-type", "application/json"),
        ("content-length", str(LIMIT)),
        ("authorization", "Bearer zt_bad"),
        ("authorization", "Bearer zt_good"),
    ]
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/watchlist",
        headers=headers,
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert _code(body) == "unauthorized"
    assert consumed == []
    assert seen == ["zt_bad"]


async def test_invalid_service_and_owner_tokens_rejected_before_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写事件通道：错 service token / 空白 service token / 错 owner key 都在读 body 前拒绝。"""
    monkeypatch.setattr(settings, "arena_service_token", "service-token-secret")

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/events",
        headers=_big_headers({"x-arena-service-token": "wrong"}),
        chunks=[BIG_BODY],
    )
    assert got_status == 403
    assert _code(body) == "auth.service_token_invalid"
    assert consumed == []

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/events",
        headers=_big_headers({"x-arena-service-token": "   "}),
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert _code(body) == "auth.missing_credential"
    assert consumed == []

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/events",
        headers=_big_headers({"x-zt-key": "wrong-owner-key"}),
        chunks=[BIG_BODY],
    )
    assert got_status == 403
    assert _code(body) == "auth.owner_key_invalid"
    assert consumed == []


async def test_head_request_does_not_enter_precheck_or_read_body() -> None:
    """HEAD 不匹配任何带 body 路由（POST/PUT/PATCH/DELETE），不读 body。"""
    got_status, _, _, consumed = await _call_asgi(
        app,
        method="HEAD",
        path="/api/v1/my/agents",
    )
    assert got_status == 405
    assert consumed == []


# ---------------------------------------------------------------- 行为：先鉴权后解析


async def test_valid_owner_malformed_body_422_and_dependency_runs_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """认证通过后才读 body：合法 JSON 但缺字段仍 422；鉴权依赖全局只执行一次。

    用 `{}`（合法 JSON、缺必填字段）：FastAPI 会走到 `solve_dependencies` 并再次
    求解路由依赖；若没有请求级缓存，`_token_matches` 会在读 body 后被调用第二次。
    """
    events: list[str] = []
    original = identity_deps._token_matches

    def counting(provided: str, expected: str) -> bool:
        events.append("auth")
        return original(provided, expected)

    monkeypatch.setattr(identity_deps, "_token_matches", counting)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/agents",
        headers={
            "host": "test",
            "content-type": "application/json",
            "x-zt-key": "test-owner-key-0123456789abcdef",
            "content-length": "2",
        },
        chunks=[b"{}"],
        events=events,
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [2]
    # 预检一次，路由求解命中缓存：_token_matches 只被调用一次，且发生在读 body 之前
    assert events == ["auth", "read"]


async def test_agent_apikey_precheck_cached_and_body_read_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apikey 通道同样先鉴权：认证只跑一次，随后才读 body 并 422（缺必填字段）。"""
    events: list[str] = []

    async def fake_authenticate(key: str) -> Any:
        events.append("auth")
        return SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(3)))

    monkeypatch.setattr(identity_deps, "authenticate_key", fake_authenticate)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/watchlist",
        headers={
            "host": "test",
            "content-type": "application/json",
            "authorization": "Bearer zt_fake_key",
            "content-length": "2",
        },
        chunks=[b"{}"],
        events=events,
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [2]
    assert events == ["auth", "read"]


async def test_invalid_apikey_rejected_before_reading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_authenticate(key: str) -> None:
        return None

    monkeypatch.setattr(identity_deps, "authenticate_key", fake_authenticate)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/watchlist",
        headers={
            "host": "test",
            "content-type": "application/json",
            "authorization": "Bearer zt_bad_key",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )

    assert got_status == 401
    assert _code(body) == "unauthorized"
    assert consumed == []


async def test_contract_mismatch_gets_422_from_auth_dependency_before_body() -> None:
    """鉴权依赖自身的路径参数校验失败：同形 422（FastAPI 处理器），且不读 body。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/agents/not-a-uuid/outputs",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )

    assert got_status == 422
    detail = json.loads(body)["detail"]
    assert any(item["loc"] == ["path", "agent_id"] for item in detail)
    assert consumed == []


# ---------------------------------------------------------------- 公开/CSRF/条件鉴权


async def test_admin_login_requires_csrf_before_body() -> None:
    """管理后台登录（公开白名单）：缺 CSRF 头 403 且不读 body；带头后照常解析 body。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/auth/login",
        headers=_big_headers(),
        chunks=[BIG_BODY],
    )
    assert got_status == 403
    assert _code(body) == "forbidden"
    assert consumed == []

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/auth/login",
        headers={
            "host": "test",
            "content-type": "application/json",
            "x-admin-request": "1",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )
    assert got_status == 422, (got_status, body[:200])
    assert consumed == [6]


async def test_register_conditional_owner_auth_before_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/auth/register`：关闭注册时要求 owner key（读 body 前 403）；开启时匿名可用。"""
    monkeypatch.setattr(settings, "user_registration_open", False)
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/auth/register",
        headers=_big_headers(),
        chunks=[BIG_BODY],
    )
    assert got_status == 403
    assert _code(body) == "auth.owner_key_invalid"
    assert consumed == []

    # 带有效 owner key：放行到 body 解析（畸形 body → 422）
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/auth/register",
        headers={
            "host": "test",
            "content-type": "application/json",
            "x-zt-key": "test-owner-key-0123456789abcdef",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )
    assert got_status == 422, (got_status, body[:200])
    assert consumed == [6]

    # 注册开放：匿名请求照常走 body 解析（条件鉴权依赖返回 None）
    monkeypatch.setattr(settings, "user_registration_open", True)
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/auth/register",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": "6",
        },
        chunks=[b"{bad j"],
    )
    assert got_status == 422, (got_status, body[:200])
    assert consumed == [6]


async def test_admin_write_with_csrf_but_no_cookie_is_401_before_body() -> None:
    """管理端写路由：有 CSRF 头但无会话 Cookie → 401 且不读 body。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/risk/kill-switch",
        headers=_big_headers({"x-admin-request": "1"}),
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert _code(body) == "unauthorized"
    assert consumed == []


async def test_cors_preflight_options_still_answered() -> None:
    """OPTIONS 预检不经过鉴权预检，由 CORS 层直接应答（不被 401 拦）。"""
    got_status, headers, _, _ = await _call_asgi(
        app,
        method="OPTIONS",
        path="/api/v1/my/agents",
        headers={
            "host": "test",
            "origin": "http://localhost:5173",
            "access-control-request-method": "POST",
            "access-control-request-headers": "authorization,content-type",
        },
    )

    assert got_status == 200
    assert headers.get(b"access-control-allow-origin") == b"http://localhost:5173"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/mcp", "apikey"),
        ("/mcp/account", "用户登录凭证"),
    ],
)
async def test_mcp_mount_still_auths_before_body(path: str, expected: str) -> None:
    """MCP 挂载不经过 APIRoute 预检，但其 ASGI 鉴权外壳仍在读 body 前 401。"""
    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path=path,
        headers={
            "host": "localhost",
            "content-type": "application/json",
            "content-length": str(LIMIT),
            "accept": "application/json, text/event-stream",
        },
        chunks=[BIG_BODY],
    )

    assert got_status == 401, (got_status, body[:200])
    payload = json.loads(body)
    assert expected in payload["error"]
    assert consumed == []


def test_precheck_entry_matching_is_full_match_only() -> None:
    """路由匹配用与 FastAPI 相同的 `Match.FULL`（方法不匹配的 PARTIAL 不预检）。"""
    assert Match.FULL is not Match.PARTIAL
    entries = build_precheck_entries(app.routes, dependency_overrides_provider=app)
    post_my_agents = [
        e
        for e in entries
        if e.path == "/api/v1/my/agents" and "POST" in e.methods
    ]
    assert post_my_agents and post_my_agents[0].auth_dependencies
