"""受保护路由的「先鉴权、后读 body」预检（ASGI 中间件，item 153）。

背景：FastAPI 0.165 的 `get_request_handler` 先读/解析 body（`request.form()` /
`request.body()`）再 `solve_dependencies`。所以带 body 字段的路由（当前 141 条）
在鉴权依赖执行前就整包缓冲并做 JSON/multipart 解析：匿名请求打 12MiB body
即可触发放大（#348 评审实测 10 并发 +366MB）。两个 multipart 上传端点已在 #348
改成「先鉴权再手动读 form」，其余路由由本层收口。

做法：
- 启动后按请求惰性构建路由索引（`fastapi.routing.iter_route_contexts` 展开
  `_IncludedRouter`，取**生效依赖图**）：凡 `body_field`/`body_params` 非空、且
  顶层挂有被 `@auth_dependency` 标记的一等鉴权依赖的路由，入索引；
- 请求进来时按与路由相同的路径/方法匹配找到该路由，用 FastAPI 自己的
  `solve_dependencies` 对**仅鉴权依赖子树**求解（`path_params` 已按路由 convertor
  转好；`request.receive` 被替换成禁止读取的桩，证明一个字节都不读 body）；
- 鉴权失败立即返回与经路由依赖拒绝**同形**的响应（`DomainError` 走同一 envelope，
  401/403 + `data.code`；依赖参数校验失败走 FastAPI 的 422 处理器），并带
  `Connection: close`（客户端可能还在发 body，不复用连接）；
- 鉴权通过后进入原应用（`RequestBodyLimitMiddleware` → 路由 → FastAPI 正常解析
  body 并再次求解依赖）。被标记的鉴权依赖通过 `shared.security.auth_dependency`
  的请求级缓存复用预检结果，**不会重复查库 / 重复 touch**；其余依赖（如
  `reject_unknown_query_params`）与 body 校验仍在原位置、原顺序执行。

不改变公开端点：分析选股只读两个 POST、登录、配对码兑换等没有鉴权依赖的
body 路由不入索引，行为不变；`POST /admin/auth/login`（CSRF 依赖）与
`POST /auth/register`（关闭注册时要求 owner）的守卫依赖被标记，也在读 body 前执行。
只处理 `http` scope；`OPTIONS` 预检由外层 `CORSMiddleware` 直接应答；WebSocket /
SSE / 流式响应 / 长下载没有 body 读取阶段，不受影响。MCP 挂载（`/mcp`、
`/mcp/account`）不在 APIRoute 索引内，其 `McpAuthMiddleware` 本身就在 ASGI 层
先于 body 读取鉴权。

放在 CORS 内层（401 也带 CORS 头）、RequestBodyLimit 外层（匿名超限请求先 401，
不出现 413/422）；安全响应头由最外层 `SecurityHeadersMiddleware` 照常下发。
"""
from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi import routing as fastapi_routing
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import solve_dependencies
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.error_responses import domain_error_response, unhandled_error_response
from app.shared.kernel.errors import DomainError
from app.shared.kernel.trace import trace_id_for_headers
from app.shared.security.auth_dependency import (
    auth_result_cache,
    is_auth_dependency,
)

logger = logging.getLogger(__name__)


async def _forbidden_receive() -> Message:
    """预检阶段任何对 body 的读取都是实现错误（必须保持零读取）。"""
    raise RuntimeError("route_auth_precheck: 鉴权预检不得读取请求体")


@dataclass(frozen=True)
class _PrecheckEntry:
    """一条「带 body 且有标记鉴权依赖」的路由。"""

    route: Any  # FastAPI RouteContext（支持 .matches / .dependant 等属性）
    path: str
    methods: frozenset[str]
    auth_dependencies: tuple[Dependant, ...]
    dependency_overrides_provider: Any


def _iter_route_contexts(routes: Sequence[Any]) -> Iterator[Any]:
    iterator = getattr(fastapi_routing, "iter_route_contexts", None)
    if iterator is not None:
        yield from iterator(routes)
        return
    # 旧版 FastAPI：include_router 直接把 APIRoute 摊进 app.routes。
    yield from routes


def _route_matches_body(ctx: Any) -> bool:
    dependant = getattr(ctx, "dependant", None)
    if not isinstance(dependant, Dependant):
        return False
    if getattr(ctx, "body_field", None) is not None:
        return True
    return bool(getattr(dependant, "body_params", None))


def build_precheck_entries(
    routes: Sequence[Any], *, dependency_overrides_provider: Any = None
) -> list[_PrecheckEntry]:
    """从路由树提取需要「先鉴权」的带 body 路由（公开/无标记依赖的路由不在内）。

    导出为模块级纯函数供守卫测试枚举「全部带 body 路由的归类」。
    """
    entries: list[_PrecheckEntry] = []
    for ctx in _iter_route_contexts(routes):
        original = getattr(ctx, "original_route", None)
        if original is not None and not isinstance(original, APIRoute):
            continue
        if not _route_matches_body(ctx):
            continue
        dependant = ctx.dependant
        auth_dependencies = tuple(
            sub
            for sub in getattr(dependant, "dependencies", None) or ()
            if is_auth_dependency(getattr(sub, "call", None))
        )
        methods = frozenset(
            str(method).upper() for method in (getattr(ctx, "methods", None) or ())
        )
        if not methods:
            continue
        provider = getattr(ctx, "dependency_overrides_provider", None)
        if provider is None:
            provider = dependency_overrides_provider
        entries.append(
            _PrecheckEntry(
                route=ctx,
                path=str(getattr(ctx, "path", "") or ""),
                methods=methods,
                auth_dependencies=auth_dependencies,
                dependency_overrides_provider=provider,
            )
        )
    return entries


def _stamp_rejection(response: Response, trace_id: str) -> Response:
    """拒绝响应带 trace 与 Connection: close（body 未读，连接不能复用）。"""
    if "x-trace-id" not in response.headers:
        response.headers["x-trace-id"] = trace_id
    response.headers["connection"] = "close"
    return response


class RouteAuthPrecheckMiddleware:
    """对带 body 的受保护路由先跑鉴权依赖，通过后才放行进路由读 body。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes_provider: Any = None,
        dependency_overrides_provider: Any = None,
    ) -> None:
        self.app = app
        self._routes_provider = routes_provider
        self._dependency_overrides_provider = dependency_overrides_provider
        self._entries: list[_PrecheckEntry] | None = None
        self._entries_routes_len: int | None = None

    def _route_list(self) -> Sequence[Any]:
        provider = self._routes_provider
        if provider is not None:
            return provider() if callable(provider) else provider
        routes = getattr(self._dependency_overrides_provider, "routes", None)
        return routes or ()

    def _get_entries(self) -> list[_PrecheckEntry]:
        routes = self._route_list()
        count = len(routes)
        if self._entries is None or count != self._entries_routes_len:
            self._entries = [
                entry
                for entry in build_precheck_entries(
                    routes,
                    dependency_overrides_provider=self._dependency_overrides_provider,
                )
                if entry.auth_dependencies
            ]
            self._entries_routes_len = count
        return self._entries

    def _match(self, scope: Scope) -> tuple[_PrecheckEntry, dict[str, Any]] | None:
        method = str(scope.get("method", "")).upper()
        if method in ("OPTIONS", "HEAD"):
            # CORS 预检在外层处理；HEAD 不匹配任何带 body 路由（POST/PUT/PATCH/DELETE）。
            return None
        for entry in self._get_entries():
            if method not in entry.methods:
                continue
            match, child_scope = entry.route.matches(scope)
            if match == Match.FULL:
                return entry, child_scope
        return None

    async def _precheck(
        self, scope: Scope, entry: _PrecheckEntry, child_scope: dict[str, Any]
    ) -> Response | None:
        trace_id = trace_id_for_headers(scope.get("headers", []))
        path_params = child_scope.get("path_params")
        solve_scope = dict(scope)
        if path_params:
            solve_scope["path_params"] = path_params
        request = Request(solve_scope, receive=_forbidden_receive)
        root = Dependant(
            call=None,
            dependencies=list(entry.auth_dependencies),
            path=entry.path,
        )
        try:
            async with AsyncExitStack() as request_stack:
                solve_scope["fastapi_inner_astack"] = request_stack
                async with AsyncExitStack() as function_stack:
                    solve_scope["fastapi_function_astack"] = function_stack
                    solved = await solve_dependencies(
                        request=request,
                        dependant=root,
                        dependency_overrides_provider=entry.dependency_overrides_provider,
                        async_exit_stack=request_stack,
                        embed_body_fields=False,
                    )
        except DomainError as exc:
            logger.warning("domain error %s: %s", exc.code, exc.message)
            return domain_error_response(
                exc,
                extra_headers={"X-Trace-Id": trace_id, "Connection": "close"},
            )
        except StarletteHTTPException as exc:
            response = await http_exception_handler(request, exc)
            return _stamp_rejection(response, trace_id)
        except Exception as exc:  # 与 main.unhandled_error_handler 同形
            logger.exception(
                "unhandled error on %s %s", scope.get("method"), scope.get("path")
            )
            return unhandled_error_response(
                exc,
                extra_headers={"X-Trace-Id": trace_id, "Connection": "close"},
            )
        if solved.errors:
            validation_error = RequestValidationError(solved.errors)
            response = await request_validation_exception_handler(
                request, validation_error
            )
            return _stamp_rejection(response, trace_id)
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        matched = self._match(scope)
        if matched is None:
            await self.app(scope, receive, send)
            return
        entry, child_scope = matched
        with auth_result_cache() as state:
            rejection = await self._precheck(scope, entry, child_scope)
            if rejection is not None:
                await rejection(scope, receive, send)
                return
            # 预检通过：读取 body、真实依赖求解时执行预检登记的鉴权副作用
            # （apikey touch / 管理员会话滑动，见 item 158 P2-B）。
            state.deferring = False
            await self.app(scope, receive, send)
