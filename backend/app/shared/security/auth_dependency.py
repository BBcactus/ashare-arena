"""一等鉴权依赖的标记与「同请求结果复用」（item 153）。

为什么需要：当前 FastAPI（0.165.x，`fastapi/routing.py::get_request_handler`）在
`solve_dependencies` **之前**就读取/解析 body（`await request.form()` /
`await request.body()`）。结果是 141 个带 body 的路由「先解析后鉴权」：匿名请求
带 12MiB body 会在鉴权拒绝前就被完整缓冲并做 JSON/multipart 解析。

`app.core.route_auth_precheck.RouteAuthPrecheckMiddleware` 在 body 被读之前，先用
`fastapi.dependencies.utils.solve_dependencies` 跑一遍路由上被本装饰器标记的
一等鉴权依赖；成功结果写入本请求的 ContextVar 缓存。随后 FastAPI 正常解析 body、
再次求解依赖时，被标记的依赖直接命中缓存返回同一个结果——不会重复查库，也不会
重复产生副作用（如 `Authenticate` 的 apikey `touch`、管理员会话的滑动续期）。

未经过预检的请求（GET/公开路由/直接调用依赖函数/测试里绕过中间件）缓存未激活，
行为与原来完全一致。`functools.wraps` 保留 `__module__/__name__/__qualname__` 与
`__wrapped__`（FastAPI 解析依赖签名与 `core/openapi_security.py` 的映射都依赖它们）。
"""
from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, cast

#: 鉴权依赖标记属性名：路由守卫、预检中间件与静态测试共用这一个判据。
AUTH_DEPENDENCY_MARKER = "__arena_auth_dependency__"

#: 当前请求的鉴权结果缓存（`id(wrapper) -> 结果`）；`None` = 未启用预检。
_AUTH_RESULT_CACHE: ContextVar[dict[int, Any] | None] = ContextVar(
    "arena_auth_result_cache", default=None
)


def is_auth_dependency(call: object) -> bool:
    """该可调用对象是否被标记为一等鉴权依赖。"""
    return bool(getattr(call, AUTH_DEPENDENCY_MARKER, False))


def _lookup(cache: dict[int, Any], key: int) -> tuple[bool, Any]:
    if key in cache:
        return True, cache[key]
    return False, None


def auth_dependency[F: Callable[..., Any]](func: F) -> F:
    """标记一等鉴权依赖，并让成功结果在同请求内只计算一次。

    缓存只在 `auth_result_cache()` 上下文内生效（由预检中间件开启）；缓存键是
    包装函数对象自身（每个 `require_admin(...)` 闭包各有独立包装，互不串用）。
    异常不缓存：预检阶段抛出的 401/403 直接成为响应，不会走到路由依赖。
    """
    if is_auth_dependency(func):
        return func

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            cache = _AUTH_RESULT_CACHE.get()
            if cache is None:
                return await func(*args, **kwargs)
            key = id(async_wrapper)
            hit, value = _lookup(cache, key)
            if hit:
                return value
            result = await func(*args, **kwargs)
            cache[key] = result
            return result

        wrapper: Any = async_wrapper
    else:

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            cache = _AUTH_RESULT_CACHE.get()
            if cache is None:
                return func(*args, **kwargs)
            key = id(sync_wrapper)
            hit, value = _lookup(cache, key)
            if hit:
                return value
            result = func(*args, **kwargs)
            cache[key] = result
            return result

        wrapper = sync_wrapper

    setattr(wrapper, AUTH_DEPENDENCY_MARKER, True)
    return cast(F, wrapper)


@contextmanager
def auth_result_cache() -> Iterator[dict[int, Any]]:
    """为当前请求开启鉴权结果缓存作用域（预检中间件持有）。"""
    cache: dict[int, Any] = {}
    context_handle = _AUTH_RESULT_CACHE.set(cache)
    try:
        yield cache
    finally:
        _AUTH_RESULT_CACHE.reset(context_handle)
