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
3. 守卫覆盖：
   - 已登记鉴权依赖（含只有 GET 路由使用的 `require_wakes_reader` 等）全部遍历；
   - handler 内手工 `request.body()/json()/form()/stream()`（或 `read_single_upload`）
     的独立扫描：新增此类路由必须挂已标记前置依赖或在 `MANUAL_BODY_READ_ROUTES`
     明确登记（飞书回调是唯一公开手工读 body 路由）；
   - 标记鉴权依赖若读 body → 预检桩 500 envelope 且 `receive` 零调用（`security.md`
     写明：标记依赖不得声明 body 参数、不得为 async generator）。
4. `app.dependency_overrides` 覆写被标记鉴权依赖时，预检与路由会各执行一次覆写后的
   可调用对象（缓存键是装饰器包装自身，绕过它的 override 不命中缓存）——测试里的
   override 必须幂等（`security.md` §十同口径）。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Iterable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi import routing as fastapi_routing
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.routing import Match

from app.core.config import settings
from app.core.openapi_security import _AUTH_DEP_NAMES
from app.core.route_auth_precheck import (
    RouteAuthPrecheckMiddleware,
    build_precheck_entries,
)
from app.identity.api import deps as identity_deps
from app.identity.api.deps import require_agent
from app.main import app
from app.shared.security.auth_dependency import (
    auth_dependency,
    is_auth_dependency,
)
from tests.identity_fixtures import agent_uuid

LIMIT = 12 * 1024 * 1024
#: 单个共享大块（恰好压在全局上限上）：测试里所有「匿名大 body」复用，不重复分配。
BIG_BODY = b"x" * LIMIT


class _RequiredNameBody(BaseModel):
    """合成预检用例的 body 模型（模块级：FastAPI 按模块 globals 解析注解）。"""

    name: str


#: 带 body 但没有鉴权依赖（完全公开）的路由：精确 (方法, 路径) -> 理由。
PUBLIC_BODY_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/auth/login"): "用户登录入口（凭证在 body 里，必须读 body）",
    ("POST", "/api/v1/auth/logout"): "登出（item 224）：凭证是 HttpOnly refresh Cookie / Bearer，body 仅 {all}；Cookie 凭证无法挂 JWT 鉴权依赖，handler 内两条支路校验，缺凭证 401",
    ("POST", "/api/v1/pairing/exchange"): "一次性配对码兑换（码本身即凭证，在 body 里）",
    ("POST", "/api/v1/analysis/screen/query"): "公开选股查询（只读行情横截面，无私有数据）",
    ("POST", "/api/v1/analysis/screen/explain"): "公开选股解释（只读行情横截面，无私有数据）",
    ("POST", "/api/v1/analysis/screen/backtest"): "公开选股回测（只读历史行情与涨跌停池，无私有数据）",
    ("POST", "/api/v1/analysis/intraday-replay"): "公开盘中回放（只读历史 tick/五档与日线，内存模拟不写表不交易）",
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


def _iter_all_route_contexts(routes: Any) -> Iterable[Any]:
    iterator = getattr(fastapi_routing, "iter_route_contexts", None)
    if iterator is not None:
        yield from iterator(routes)
        return
    yield from routes


def unmarked_auth_dependency_problems(routes: Any) -> list[str]:
    """全部路由（含 GET-only 依赖）上已登记的鉴权依赖都必须带标记。

    经 `build_precheck_entries` 只能看到带 body 路由；这里直接遍历全部路由上下文
    （含 `require_wakes_reader` 这类只在 GET 上出现的依赖），漏标记即红。
    """
    problems: set[str] = set()
    for ctx in _iter_all_route_contexts(routes):
        dependant = getattr(ctx, "dependant", None)
        if dependant is None:
            continue
        for call in _dependency_calls(dependant):
            module = getattr(call, "__module__", "")
            name = getattr(call, "__name__", "")
            qualname = getattr(call, "__qualname__", "")
            known_admin = module == "app.identity.api.admin_deps" and qualname.startswith(
                "require_admin."
            )
            known = (module, name) in _AUTH_DEP_NAMES or known_admin
            if known and not is_auth_dependency(call):
                problems.add(
                    f"{module}.{qualname or name} 是鉴权依赖但没有 @auth_dependency 标记"
                )
    return sorted(problems)


#: handler 内手工读 body 的路由（不进 FastAPI `body_field` 索引，主守卫看不到它们）。
#: 新增此类路由必须挂已标记的前置依赖（FastAPI 先求解依赖再进 handler）或在此明确登记。
MANUAL_BODY_READ_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/agent/heartbeat"): (
        "listener 心跳：顶层已挂 @auth_dependency 标记的 AgentIdentityDep，"
        "依赖先跑完后 handler 才读可选 body"
    ),
    ("POST", "/api/v1/chat/attachments"): (
        "单聊附件：顶层标记鉴权依赖先跑完，handler 内 read_single_upload(request) 才读 form"
    ),
    ("POST", "/api/v1/rooms/{room_id}/attachments"): (
        "房间附件：顶层 UserDep（标记）先跑完、房间归属校验后才读 form"
    ),
    ("POST", "/api/v1/channels/feishu/events"): (
        "公开飞书回调（PUBLIC_ROUTES）：用原始 body 验签，验签失败即拒，不读用户私有数据"
    ),
}

#: 其中没有任何鉴权依赖的公开路由（唯一例外，必须显式列出）。
MANUAL_BODY_READ_PUBLIC: frozenset[tuple[str, str]] = frozenset(
    {("POST", "/api/v1/channels/feishu/events")}
)

_MANUAL_BODY_READ_PATTERN = re.compile(
    r"request\.(?:body|json|form|stream)\s*\(|\bread_single_upload\s*\("
)


def manual_body_read_problems(
    routes: Any,
    *,
    registry: dict[tuple[str, str], str] | None = None,
    public_registry: frozenset[tuple[str, str]] | None = None,
) -> list[str]:
    """独立扫描 handler 源码里的手工读 body：必须登记且要么公开、要么挂标记依赖。"""
    table = MANUAL_BODY_READ_ROUTES if registry is None else registry
    public = MANUAL_BODY_READ_PUBLIC if public_registry is None else public_registry
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for ctx in _iter_all_route_contexts(routes):
        endpoint = getattr(ctx, "endpoint", None)
        if endpoint is None:
            continue
        try:
            source = inspect.getsource(inspect.unwrap(endpoint))
        except (OSError, TypeError):
            continue
        if not _MANUAL_BODY_READ_PATTERN.search(source):
            continue
        methods = sorted(
            str(method).upper()
            for method in (getattr(ctx, "methods", None) or ())
            if str(method).upper() not in {"HEAD", "OPTIONS"}
        )
        dependant = getattr(ctx, "dependant", None)
        marked = any(
            is_auth_dependency(getattr(sub, "call", None))
            for sub in (getattr(dependant, "dependencies", None) or ())
        )
        for method in methods:
            key = (method, str(getattr(ctx, "path", "")))
            seen.add(key)
            if key not in table:
                problems.append(
                    f"{method} {key[1]} handler 手工读取 body 但未在 "
                    "MANUAL_BODY_READ_ROUTES 登记（需挂 @auth_dependency 标记前置依赖"
                    "或显式登记为公开）"
                )
                continue
            if key in public and marked:
                problems.append(
                    f"{method} {key[1]} 登记为公开手工读 body 路由，却挂了 "
                    "@auth_dependency 标记依赖"
                )
            elif key not in public and not marked:
                problems.append(
                    f"{method} {key[1]} 手工读取 body 却没有 @auth_dependency 标记的"
                    "前置依赖"
                )
    for key in sorted(set(table) - seen):
        problems.append(
            f"MANUAL_BODY_READ_ROUTES 登记了不存在手工读 body 的路由：{key[0]} {key[1]}"
        )
    for key in sorted(set(public) - set(table)):
        problems.append(
            f"MANUAL_BODY_READ_PUBLIC 登记了不在 MANUAL_BODY_READ_ROUTES 的路由："
            f"{key[0]} {key[1]}"
        )
    return problems


# ---------------------------------------------------------------- 静态守卫


def test_every_body_route_is_classified_public_or_prechecked() -> None:
    """真实 app：全部带 body 路由都归为公开白名单或「受保护且先行鉴权」。"""
    problems = body_route_classification_problems(
        app.routes, dependency_overrides_provider=app
    )
    assert not problems, "带 body 路由归类守卫失败：\n" + "\n".join(sorted(problems))


def test_all_registered_auth_dependencies_are_marked() -> None:
    """只标记了「一等鉴权依赖」才会被预检；已登记的鉴权依赖漏标记即红。

    遍历全部路由（含 GET-only 的 `require_wakes_reader` 等）：去掉任何标记都必须变红。
    """
    problems = unmarked_auth_dependency_problems(app.routes)
    assert not problems, "\n".join(sorted(problems))


def test_every_manual_body_read_route_is_registered_and_safe() -> None:
    """handler 内手工读 body 的路由（不入 FastAPI body_field 索引）必须有标记依赖或登记。"""
    problems = manual_body_read_problems(app.routes)
    assert not problems, "手工读 body 路由守卫失败：\n" + "\n".join(sorted(problems))


def test_guard_detects_new_manual_body_read_route_without_auth() -> None:
    """新形态路由：handler 内手工 `await request.body()` 且无标记依赖 → 扫描变红。"""
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/manual-body")
    async def manual(request: Request) -> dict[str, Any]:
        raw = await request.body()
        return {"len": len(raw)}  # pragma: no cover

    problems = manual_body_read_problems(synthetic.routes)
    assert any(
        "POST /api/v1/mutant/manual-body" in p
        and "未在 MANUAL_BODY_READ_ROUTES 登记" in p
        for p in problems
    ), problems


def test_guard_detects_registered_manual_body_route_without_marked_dependency() -> None:
    """登记了但前置依赖没打标（或没挂）→ 仍然红。"""
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/manual-open")
    async def manual(request: Request) -> dict[str, Any]:
        raw = await request.body()
        return {"len": len(raw)}  # pragma: no cover

    problems = manual_body_read_problems(
        synthetic.routes,
        registry={("POST", "/api/v1/mutant/manual-open"): "测试登记"},
        public_registry=frozenset(),
    )
    assert any("却没有 @auth_dependency 标记的前置依赖" in p for p in problems), problems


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
        "/api/v1/analysis/screen/backtest",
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


# ---------------------------------------------------------------- 预检约束与缓存隔离


@pytest.mark.parametrize("reader", ["body", "form"])
async def test_marked_auth_dependency_reading_body_fails_500_with_zero_receive(
    reader: str,
) -> None:
    """标记依赖若读 body（`await request.body()/form()`）→ 预检桩抛错转 500 envelope，
    且外层 receive 零调用（一个字节都没读）。"""

    async def _reads_body(request: Request) -> None:
        if reader == "body":
            await request.body()
        else:
            await request.form()

    dep = auth_dependency(_reads_body)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/leaky", dependencies=[Depends(dep)])
    async def leaky(body: dict[str, Any]) -> dict[str, Any]:
        return body  # pragma: no cover

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    content_type = (
        "application/x-www-form-urlencoded" if reader == "form" else "application/json"
    )
    got_status, headers, body, consumed = await _call_asgi(
        middleware,
        method="POST",
        path="/api/v1/mutant/leaky",
        headers={
            "host": "test",
            "content-type": content_type,
            "content-length": "3",
        },
        chunks=[b"a=b"],
    )

    assert got_status == 500, (got_status, body[:200])
    payload = json.loads(body)
    assert payload["code"] == 500
    assert payload["data"] is None
    assert "RuntimeError" in payload["message"]
    assert headers.get(b"connection") == b"close"
    assert headers.get(b"x-trace-id")
    assert consumed == [], "标记鉴权依赖读 body 前外层 receive 不应被调用"


async def test_two_marked_auth_dependencies_cache_does_not_collide() -> None:
    """同请求挂两个不同标记鉴权依赖：缓存按包装函数对象区分，不串号、各只执行一次。"""
    calls = {"a": 0, "b": 0}

    async def _dep_a(request: Request) -> str:
        calls["a"] += 1
        return "A"

    async def _dep_b(request: Request) -> str:
        calls["b"] += 1
        return "B"

    dep_a = auth_dependency(_dep_a)
    dep_b = auth_dependency(_dep_b)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/two-deps")
    async def two(
        body: dict[str, Any],
        a: str = Depends(dep_a),
        b: str = Depends(dep_b),
    ) -> dict[str, Any]:
        return {"a": a, "b": b, "body": body}

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    got_status, _headers, body, consumed = await _call_asgi(
        middleware,
        method="POST",
        path="/api/v1/mutant/two-deps",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": "2",
        },
        chunks=[b"{}"],
    )

    assert got_status == 200, (got_status, body[:300])
    assert json.loads(body) == {"a": "A", "b": "B", "body": {}}
    assert calls == {"a": 1, "b": 1}
    assert consumed == [2]


async def test_duplicate_trace_header_uses_first_valid_value_everywhere() -> None:
    """重复 X-Trace-Id：跳过非法值取首个合法值（预检拒绝层与 TraceMiddleware 同口径）。"""
    got_status, headers, _body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/my/agents",
        headers=[
            ("host", "test"),
            ("content-type", "application/json"),
            ("content-length", str(LIMIT)),
            ("x-trace-id", "bad trace!"),
            ("x-trace-id", "trace-second-valid"),
        ],
        chunks=[BIG_BODY],
    )
    assert got_status == 401
    assert consumed == []
    assert headers.get(b"x-trace-id") == b"trace-second-valid"

    status, response_headers, _body, _consumed = await _call_asgi(
        app,
        method="GET",
        path="/health",
        headers=[
            ("host", "test"),
            ("x-trace-id", "bad trace!"),
            ("x-trace-id", "trace-valid-second"),
        ],
    )
    assert status == 200
    assert response_headers.get(b"x-trace-id") == b"trace-valid-second"


# ---------------------------------------------------------------- P2-B：副作用延后到响应阶段（2xx/3xx）

#: 修复目标：凭证有效 + body 畸形（422）时，预检只做只读身份校验；apikey
#: `last_used_at` 与管理员会话滑动续期必须等请求通过校验、响应为 2xx/3xx 时才写
#: （依赖求解阶段只登记；FastAPI 先求解依赖、后校验 body 字段，item 161 R2）。


def _install_fake_apikey_auth(
    monkeypatch: pytest.MonkeyPatch,
    events: list[Any],
    touches: list[Any],
) -> None:
    """用假 Authenticate 记录「校验发生在哪一步」，避免测试依赖真库。"""

    @asynccontextmanager
    async def fake_session_scope() -> Any:
        yield None

    class FakeAuthenticate:
        def __init__(self, repo: Any, touch: bool = True) -> None:
            self.touch = touch

        async def execute(self, key: str, now: Any = None) -> Any:
            events.append(("verify", self.touch))
            return SimpleNamespace(
                agent=SimpleNamespace(id=agent_uuid(9)), api_key_id=4242
            )

    async def fake_touch(key_id: int, at: Any) -> None:
        events.append("touch")
        touches.append(key_id)

    monkeypatch.setattr(identity_deps, "session_scope", fake_session_scope)
    monkeypatch.setattr(identity_deps, "Authenticate", FakeAuthenticate)
    monkeypatch.setattr(identity_deps, "_touch_api_key_used", fake_touch)


def _apikey_headers(length: str) -> dict[str, str]:
    return {
        "host": "test",
        "content-type": "application/json",
        "authorization": "Bearer zt_fake_key",
        "content-length": length,
    }


async def test_valid_apikey_malformed_body_does_not_touch_last_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有效 apikey + 畸形 JSON → 422，且 `last_used_at` 不被提前写（P2-B 修复点）。

    修复前 `Authenticate(touch=True)` 在预检里就 touch（明文凭证有效即写使用痕迹），
    修复后预检只做只读校验，副作用在 body 校验通过后由真实依赖求解时执行。
    """
    events: list[Any] = []
    touches: list[Any] = []
    _install_fake_apikey_auth(monkeypatch, events, touches)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/watchlist",
        headers=_apikey_headers("6"),
        chunks=[b"{bad j"],
        events=events,
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [6]
    # 只读校验（touch=False），且发生在读 body 之前；没有任何 touch 副作用
    assert events == [("verify", False), "read"]
    assert touches == []


async def test_valid_apikey_schema_invalid_body_does_not_touch_last_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有效 apikey + 合法 JSON 但缺必填字段（`{}`）→ 422，且 `last_used_at` 不写（R2）。

    FastAPI 在 `solve_dependencies` 里先求解依赖、后校验 body 字段：若在依赖里
    flush，`{}` 的 422 仍会 touch。现在 flush 挪到响应阶段（2xx/3xx 才执行），
    422 不写；畸形 JSON（解析失败）与字段非法两条路径语义一致。
    """
    events: list[Any] = []
    touches: list[Any] = []
    _install_fake_apikey_auth(monkeypatch, events, touches)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/watchlist",
        headers=_apikey_headers("2"),
        chunks=[b"{}"],
        events=events,
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [2]
    assert events == [("verify", False), "read"]
    assert touches == []


@pytest.mark.parametrize(
    ("payload", "expected_status", "expected_effects"),
    [
        pytest.param(b"{}", 422, [], id="schema-422"),
        pytest.param(b'{"name":"x"}', 200, ["flush"], id="accepted-200"),
    ],
)
async def test_side_effects_flush_only_on_accepted_response(
    payload: bytes, expected_status: int, expected_effects: list[str]
) -> None:
    """响应阶段才 flush：schema 422 不执行，2xx 恰好执行一次（item 161 R2）。"""
    from app.shared.security.auth_dependency import run_auth_side_effect

    effects: list[str] = []

    async def _dep(request: Request) -> None:
        async def _effect() -> None:
            effects.append("flush")

        await run_auth_side_effect(_effect)

    dep = auth_dependency(_dep)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/flush")
    async def flush_endpoint(
        body: _RequiredNameBody, _dep_value: str = Depends(dep)
    ) -> dict[str, str]:
        return {"name": body.name}

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    got_status, _headers, body, consumed = await _call_asgi(
        middleware,
        method="POST",
        path="/api/v1/mutant/flush",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(len(payload)),
        },
        chunks=[payload],
    )

    assert got_status == expected_status, (got_status, body[:200])
    assert consumed == [len(payload)]
    assert effects == expected_effects


async def test_mutation_flush_on_any_status_touches_on_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：flush 不看响应状态（恢复旧的「依赖求解即写」口径）→ `{}` 的 422 也 touch。"""
    from app.core import route_auth_precheck
    from app.shared.security.auth_dependency import run_auth_side_effect

    monkeypatch.setattr(
        route_auth_precheck, "_should_flush_side_effects", lambda status: True
    )

    effects: list[str] = []

    async def _dep(request: Request) -> None:
        async def _effect() -> None:
            effects.append("flush")

        await run_auth_side_effect(_effect)

    dep = auth_dependency(_dep)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/flush-any-status")
    async def flush_endpoint(
        body: _RequiredNameBody, _dep_value: str = Depends(dep)
    ) -> dict[str, str]:
        return {"name": body.name}

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    payload = b"{}"
    got_status, _headers, _body, _consumed = await _call_asgi(
        middleware,
        method="POST",
        path="/api/v1/mutant/flush-any-status",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(len(payload)),
        },
        chunks=[payload],
    )

    assert got_status == 422
    assert effects == ["flush"], "变异应当复现「422 也写」的旧行为"


def _flush_effect_app() -> tuple[FastAPI, list[str]]:
    """一条标记鉴权依赖 + 一组按状态码区分的路由（副作用只登记、响应阶段 flush）。"""
    from app.shared.security.auth_dependency import run_auth_side_effect

    effects: list[str] = []

    async def _dep(request: Request) -> None:
        async def _effect() -> None:
            effects.append("flush")

        await run_auth_side_effect(_effect)

    dep = auth_dependency(_dep)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/status/200", dependencies=[Depends(dep)])
    async def ok200(body: _RequiredNameBody) -> dict[str, str]:
        return {"name": body.name}

    @synthetic.post("/api/v1/mutant/status/201", dependencies=[Depends(dep)])
    async def ok201(body: _RequiredNameBody) -> Response:
        return Response(
            status_code=201, content=b'{"name":"x"}', media_type="application/json"
        )

    @synthetic.post("/api/v1/mutant/status/204", dependencies=[Depends(dep)])
    async def ok204(body: _RequiredNameBody) -> Response:
        return Response(status_code=204)

    @synthetic.post("/api/v1/mutant/status/307", dependencies=[Depends(dep)])
    async def ok307(body: _RequiredNameBody) -> Response:
        return RedirectResponse(url="/other", status_code=307)

    @synthetic.post("/api/v1/mutant/status/sse", dependencies=[Depends(dep)])
    async def ok_sse(body: _RequiredNameBody) -> StreamingResponse:
        async def events() -> Iterable[bytes]:
            yield b"data: one\n\n"
            yield b"data: two\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    for code in (401, 403, 404, 409, 422, 500):

        def _make_endpoint(status: int) -> Any:
            async def endpoint(body: _RequiredNameBody) -> dict[str, str]:
                raise HTTPException(status_code=status, detail="nope")

            return endpoint

        synthetic.add_api_route(
            f"/api/v1/mutant/status/{code}",
            _make_endpoint(code),
            methods=["POST"],
            dependencies=[Depends(dep)],
        )

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    return middleware, effects


async def _call_asgi_streaming(
    target: Any, *, method: str, path: str, payload: bytes, timeout: float = 10.0
) -> list[dict[str, Any]]:
    """打流式响应：body 读完后 `receive` 挂起（真实连接不立刻断开）。

    普通 `_call_asgi` 的 receive 每次立即返回 `http.request`——`StreamingResponse`
    的断开监听会拿它空转（不 yield），CPU 打满、用例挂死；这里 body 之后改为
    永不完成的 `Event.wait()`，由流结束时任务组取消。
    """
    pending = [payload]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if pending:
            chunk = pending.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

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
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "state": {},
    }
    await asyncio.wait_for(target(scope, receive, send), timeout)
    return sent


async def _post_status(target: Any, path: str) -> tuple[int, bytes, list[int]]:
    payload = b'{"name":"x"}'
    status, _headers, body, consumed = await _call_asgi(
        target,
        method="POST",
        path=path,
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(len(payload)),
        },
        chunks=[payload],
    )
    return status, body, consumed


@pytest.mark.parametrize(
    ("path", "expected_status"),
    [
        ("/api/v1/mutant/status/200", 200),
        ("/api/v1/mutant/status/201", 201),
        ("/api/v1/mutant/status/204", 204),
        ("/api/v1/mutant/status/307", 307),
        ("/api/v1/mutant/status/sse", 200),
    ],
)
async def test_side_effects_flush_exactly_once_for_accepted_responses(
    path: str, expected_status: int
) -> None:
    """P2-D：2xx/3xx/流式响应在 `http.response.start` 时 flush **恰好一次**。"""
    middleware, effects = _flush_effect_app()
    if path.endswith("/sse"):
        sent = await _call_asgi_streaming(
            middleware, method="POST", path=path, payload=b'{"name":"x"}'
        )
        start = next(m for m in sent if m["type"] == "http.response.start")
        assert int(start["status"]) == expected_status
        body = b"".join(
            m.get("body", b"") for m in sent if m["type"] == "http.response.body"
        )
        assert b"data: one" in body and b"data: two" in body
    else:
        got_status, _body, _consumed = await _post_status(middleware, path)
        assert got_status == expected_status
    assert effects == ["flush"]


@pytest.mark.parametrize("code", [401, 403, 404, 409, 422, 500])
async def test_side_effects_not_flushed_for_rejected_responses(code: int) -> None:
    """P2-D：401/403/404/409/422/500 一律不 flush（语义收窄到「被受理的请求」）。"""
    middleware, effects = _flush_effect_app()
    got_status, _body, _consumed = await _post_status(
        middleware, f"/api/v1/mutant/status/{code}"
    )
    assert got_status == code
    assert effects == []


async def test_flush_failure_keeps_2xx_and_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P2-D：flush 抛错 → 已确定的 2xx 不被覆盖成 500，只记 warning、业务写不回滚。"""
    from app.shared.security.auth_dependency import run_auth_side_effect

    business: list[str] = []
    attempts: list[str] = []

    async def _dep(request: Request) -> None:
        async def _effect() -> None:
            attempts.append("flush")
            raise RuntimeError("db down")

        await run_auth_side_effect(_effect)

    dep = auth_dependency(_dep)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/flush-fail", dependencies=[Depends(dep)])
    async def endpoint(body: _RequiredNameBody) -> dict[str, str]:
        business.append("written")  # handler 业务写（已提交，不回滚）
        return {"name": body.name}

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    caplog.set_level(logging.WARNING, logger="app.core.route_auth_precheck")
    got_status, _body, _consumed = await _post_status(
        middleware, "/api/v1/mutant/flush-fail"
    )
    assert got_status == 200
    assert business == ["written"]
    assert attempts == ["flush"]
    messages = [record.getMessage() for record in caplog.records]
    assert any("auth_side_effects.flush_failed" in message for message in messages), (
        messages
    )


async def test_mutation_uncaught_flush_failure_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：去掉 flush 的降级 try/except（恢复旧「异常沿响应链上抛」）→ 2xx 作废。"""
    from app.core import route_auth_precheck
    from app.shared.security.auth_dependency import (
        flush_auth_side_effects,
        run_auth_side_effect,
    )

    async def legacy_flush(state: Any, **_kwargs: Any) -> None:
        await flush_auth_side_effects(state)

    monkeypatch.setattr(
        route_auth_precheck, "_flush_side_effects_after_start", legacy_flush
    )

    async def _dep(request: Request) -> None:
        async def _effect() -> None:
            raise RuntimeError("db down")

        await run_auth_side_effect(_effect)

    dep = auth_dependency(_dep)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/flush-fail-legacy", dependencies=[Depends(dep)])
    async def endpoint(body: _RequiredNameBody) -> dict[str, str]:
        return {"name": body.name}

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    with pytest.raises(RuntimeError):
        await _post_status(middleware, "/api/v1/mutant/flush-fail-legacy")


async def test_mutation_touch_inside_precheck_updates_before_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：让预检恢复「校验即 touch」（旧口径）→ 畸形 body 也会在读 body 前写。"""
    events: list[Any] = []
    touches: list[Any] = []
    _install_fake_apikey_auth(monkeypatch, events, touches)
    monkeypatch.setattr(identity_deps, "auth_side_effects_managed", lambda: False)

    got_status, _, _body, _consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/watchlist",
        headers=_apikey_headers("6"),
        chunks=[b"{bad j"],
        events=events,
    )

    assert got_status == 422
    assert ("verify", True) in events
    assert events.index(("verify", True)) < events.index("read")


def _fake_admin_principal() -> Any:
    from app.identity.domain.admin import (
        AdminPrincipal,
        AdminRole,
        AdminStatus,
        AdminUser,
    )

    return AdminPrincipal(
        user=AdminUser(
            id="admin-1",
            username="ops",
            display_name=None,
            role="super_admin",
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
        ),
        role=AdminRole(name="super_admin", description=None, permissions=("*",)),
        session_id="session-1",
        permissions=("*",),
    )


def _install_fake_admin_auth(
    monkeypatch: pytest.MonkeyPatch,
    events: list[Any],
    slides: list[Any],
) -> None:
    class FakeAdminSessionAuth:
        def __init__(self, repo: Any) -> None:
            pass

        async def execute(
            self,
            token: str,
            *,
            policy: Any,
            now: Any = None,
            slide: Any = None,
        ) -> Any:
            events.append(("admin-verify", slide is not None))
            if slide is None:
                slides.append("inline")
            else:
                from app.shared.kernel.time import now_utc

                await slide("session-1", now_utc())
            return _fake_admin_principal()

    async def fake_persist(session_id: str, idle_expires_at: Any) -> None:
        slides.append(("deferred", session_id))

    from app.identity.api import admin_deps as identity_admin_deps

    monkeypatch.setattr(
        identity_admin_deps, "AuthenticateAdminSession", FakeAdminSessionAuth
    )
    monkeypatch.setattr(
        identity_admin_deps, "_persist_admin_session_slide", fake_persist
    )


_ADMIN_HEADERS = {
    "host": "test",
    "content-type": "application/json",
    "cookie": "admin_session=cookie-value",
    "x-admin-request": "1",
}


async def test_valid_admin_cookie_malformed_body_does_not_slide_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理员 Cookie 有效 + 畸形 body → 422，会话滑动续期不发生（P2-B）。"""
    events: list[Any] = []
    slides: list[Any] = []
    _install_fake_admin_auth(monkeypatch, events, slides)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/risk/kill-switch",
        headers={**_ADMIN_HEADERS, "content-length": "6"},
        chunks=[b"{bad j"],
        events=events,
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [6]
    assert events == [("admin-verify", True), "read"]
    assert slides == []


async def test_valid_admin_cookie_schema_invalid_body_does_not_slide_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理员 Cookie 有效 + 合法 JSON 缺必填字段（`{}`）→ 422，不续期（item 161 R2）。

    FastAPI 先求解依赖、后校验 body 字段；flush 在响应阶段才发生，422 不写。
    """
    events: list[Any] = []
    slides: list[Any] = []
    _install_fake_admin_auth(monkeypatch, events, slides)

    got_status, _, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/risk/kill-switch",
        headers={**_ADMIN_HEADERS, "content-length": "2"},
        chunks=[b"{}"],
        events=events,
    )

    assert got_status == 422, (got_status, body[:200])
    assert consumed == [2]
    assert events == [("admin-verify", True), "read"]
    assert slides == []


async def test_mutation_admin_inline_slide_updates_before_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：管理员依赖恢复同事务内滑动（旧口径）→ 畸形 body 也会提前续期。"""
    events: list[Any] = []
    slides: list[Any] = []
    _install_fake_admin_auth(monkeypatch, events, slides)

    from app.identity.api import admin_deps as identity_admin_deps

    monkeypatch.setattr(
        identity_admin_deps, "admin_session_slide_callback", lambda: None
    )

    got_status, _, _body, _consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/admin/risk/kill-switch",
        headers={**_ADMIN_HEADERS, "content-length": "6"},
        chunks=[b"{bad j"],
        events=events,
    )

    assert got_status == 422
    assert slides == ["inline"]
    assert events.index(("admin-verify", False)) < events.index("read")


async def test_flush_runs_after_response_start_sent() -> None:
    """P3：flush 顺序——`http.response.start` 先交给外层，之后才 flush 副作用。"""
    from app.shared.security.auth_dependency import auth_dependency, run_auth_side_effect

    order: list[str] = []

    async def _dep(request: Request) -> None:
        async def _effect() -> None:
            order.append("flush")

        await run_auth_side_effect(_effect)

    dep = auth_dependency(_dep)
    synthetic = FastAPI()

    @synthetic.post("/api/v1/mutant/order", dependencies=[Depends(dep)])
    async def endpoint(body: _RequiredNameBody) -> dict[str, str]:
        return {"name": body.name}

    middleware = RouteAuthPrecheckMiddleware(
        synthetic, dependency_overrides_provider=synthetic
    )
    payload = b'{"name":"x"}'

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            order.append("send-start")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/mutant/order",
        "raw_path": b"/api/v1/mutant/order",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "state": {},
    }
    await middleware(scope, receive, send)
    assert order == ["send-start", "flush"], order


async def test_flush_failed_log_escapes_path_and_method(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P3：flush 失败 warning 的 path/method 用 `json.dumps` 转义，防日志注入。"""
    from app.core import route_auth_precheck as rap

    async def boom(state: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(rap, "flush_auth_side_effects", boom)
    caplog.set_level(logging.WARNING, logger="app.core.route_auth_precheck")
    await rap._flush_side_effects_after_start(
        object(),
        trace_id="t-order",
        status=200,
        method="GET\nFAKE-METHOD",
        path="/x\nFAKE-LOG-LINE " + "p" * 300,
    )
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "auth_side_effects.flush_failed" in message
    assert "GET\\nFAKE-METHOD" in message
    assert "/x\\nFAKE-LOG-LINE" in message
    assert "\nFAKE" not in message
    # path 截断到 200 字符后再转义。
    assert '"' + "/x" in message.split("path=", 1)[1]
    assert len(message.split("path=", 1)[1]) < 260
