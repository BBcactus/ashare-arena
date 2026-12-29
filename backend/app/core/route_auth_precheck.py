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
- **副作用在响应阶段才落库（item 158 P2-B / item 161 R2/R3）**：预检与真实依赖
  求解阶段只登记（apikey `last_used_at`、管理员会话滑动续期）。本层包装 `send`，看到
  `http.response.start` 且状态为 2xx/3xx 时，**先把响应头交出去、再 flush**——FastAPI
  的 body **字段**校验发生在依赖求解之后，`{}`（合法 JSON、缺必填字段）的 422 由此
  不再记一次凭证使用；401/403/422/其它 4xx/5xx、以及根本没走到响应的请求都不写。
  flush 失败**降级**为 `auth_side_effects.flush_failed` warning（含 trace_id），不把
  已经确定的 2xx 覆盖成 500：响应状态在 flush 之前就已提交，handler 的业务写也已
  完成，flush 只影响「凭证使用时间戳 / 会话滑动」这一项。待执行项先整体摘下，
  不会重复执行。流式响应（SSE）在 `response.start` 时 flush 一次，之后各
  `response.body` 不再触发。

不改变公开端点：分析选股只读两个 POST、登录、配对码兑换等没有鉴权依赖的
body 路由不入索引，行为不变；`POST /admin/auth/login`（CSRF 依赖）与
`POST /auth/register`（关闭注册时要求 owner）的守卫依赖被标记，也在读 body 前执行。
只处理 `http` scope；`OPTIONS` 预检由外层 `CORSMiddleware` 直接应答；WebSocket /
SSE / 流式响应 / 长下载没有 body 读取阶段，不受影响。MCP 挂载（`/mcp`、
`/mcp/account`）不在 APIRoute 索引内，其 `McpAuthMiddleware` 本身就在 ASGI 层
先于 body 读取鉴权；它的 apikey touch 延后由同一个 `wrap_send_with_auth_flush`
实现（两个面共享「2xx/3xx 才落副作用」这一条判据）。

放在 CORS 内层（401 也带 CORS 头）、RequestBodyLimit 外层（匿名超限请求先 401，
不出现 413/422）；安全响应头由最外层 `SecurityHeadersMiddleware` 照常下发。
"""
from __future__ import annotations

import json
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
    AuthRequestState,
    auth_result_cache,
    flush_auth_side_effects,
    is_auth_dependency,
)

logger = logging.getLogger(__name__)

#: `path` 的客户端可控长度上限（同 `request_body_limit._PATH_MAX_CHARS`）。
_LOG_PATH_MAX_CHARS = 200


def _should_flush_side_effects(status: int) -> bool:
    """请求是否被受理到值得记一次「凭证使用」：响应 2xx/3xx 才 flush。

    独立成函数便于变异测试（改成恒 True = 旧的「依赖求解即写」，`{}` 的 422 也会
    touch）。401/403/422 是校验/鉴权拒绝；413 是 body 上限；其它 4xx/5xx 也不是
    「被受理的请求」。
    """
    return 200 <= status < 400


async def _forbidden_receive() -> Message:
    """预检阶段任何对 body 的读取都是实现错误（必须保持零读取）。"""
    raise RuntimeError("route_auth_precheck: 鉴权预检不得读取请求体")


async def _flush_side_effects_after_start(
    state: Any, *, trace_id: str, status: int, method: Any, path: Any
) -> None:
    """响应头已经交给外层之后才执行鉴权副作用（item 161 R3 / P2-D）。

    独立成函数是为了变异测试：去掉这里的 try/except（恢复「flush 异常沿响应链
    上抛」的旧行为）→ flush 失败会把已经确定的 2xx 覆盖成 500。
    """
    try:
        await flush_auth_side_effects(state)
    except Exception:
        # `path` 是客户端可控的原始路径（`%0a` 会被 uvicorn 解码成真换行）：用
        # `json.dumps` 转义控制字符并截断，避免伪造日志行（CWE-117，同
        # `request_body_limit._log_rejection`）。`method` 同样转义。
        path = str(path)[:_LOG_PATH_MAX_CHARS]
        logger.warning(
            "auth_side_effects.flush_failed trace_id=%s status=%s method=%s path=%s",
            trace_id,
            status,
            json.dumps(str(method), ensure_ascii=True),
            json.dumps(path, ensure_ascii=True),
            exc_info=True,
        )


def wrap_send_with_auth_flush(
    send: Send, state: AuthRequestState, *, trace_id: str, method: Any, path: Any
) -> Send:
    """包一层 `send`：首个 2xx/3xx `http.response.start` 之后 flush 鉴权副作用，只 flush 一次。

    预检中间件与 `/mcp` 的 `McpAuthMiddleware` 共用这一个实现（REST 面与 MCP ASGI
    面同一条不变量：副作用只在请求被受理后落地），判据不再两处各写一份。
    401/403/422/其它 4xx/5xx 与「没走到响应」的请求都不执行；flush 失败按
    :func:`_flush_side_effects_after_start` 降级为 warning。
    """
    flush_state = {"attempted": False}

    async def send_with_side_effects(message: Message) -> None:
        if message["type"] != "http.response.start" or flush_state["attempted"]:
            await send(message)
            return
        flush_state["attempted"] = True
        status = int(message.get("status", 500))
        await send(message)
        if not _should_flush_side_effects(status):
            return
        await _flush_side_effects_after_start(
            state,
            trace_id=trace_id,
            status=status,
            method=method,
            path=path,
        )

    return send_with_side_effects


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
        trace_id = trace_id_for_headers(scope.get("headers", []))
        with auth_result_cache() as state:
            rejection = await self._precheck(scope, entry, child_scope)
            if rejection is not None:
                await rejection(scope, receive, send)
                return
            # flush 挪到响应阶段：只有请求被受理（2xx/3xx）才执行，且发生在
            # `http.response.start` 之后、写失败降级为 warning（判据见
            # `wrap_send_with_auth_flush`，与 `/mcp` 的 `McpAuthMiddleware` 共用）。
            wrapped_send = wrap_send_with_auth_flush(
                send,
                state,
                trace_id=trace_id,
                method=scope.get("method"),
                path=scope.get("path"),
            )
            await self.app(scope, receive, wrapped_send)
