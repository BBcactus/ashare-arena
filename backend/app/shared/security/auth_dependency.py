"""一等鉴权依赖的标记与「同请求结果复用」（item 153 / item 158 P2-B）。

为什么需要：当前 FastAPI（0.165.x，`fastapi/routing.py::get_request_handler`）在
`solve_dependencies` **之前**就读取/解析 body（`await request.form()` /
`await request.body()`）。结果是 141 个带 body 的路由「先解析后鉴权」：匿名请求
带 12MiB body 会在鉴权拒绝前就被完整缓冲并做 JSON/multipart 解析。

`app.core.route_auth_precheck.RouteAuthPrecheckMiddleware` 在 body 被读之前，先用
`fastapi.dependencies.utils.solve_dependencies` 跑一遍路由上被本装饰器标记的
一等鉴权依赖；成功结果写入本请求的 ContextVar 缓存。随后 FastAPI 正常解析 body、
再次求解依赖时，被标记的依赖直接命中缓存返回同一个结果——不会重复查库。

**副作用延后（item 158 P2-B）**：预检只做**只读**身份校验。凭证有效时鉴权依赖
本来会写副作用（apikey `last_used_at`、管理员会话滑动续期）。若预检阶段就写，
「凭证有效 + 畸形 body」的请求会在 422 之前留下副作用——等于说「凭证被用过」
发生过一次请求根本没被受理。现在这些写操作通过 :func:`run_auth_side_effect`
登记为「本请求待执行副作用」：预检阶段只登记（`deferring=True`），真实依赖在
body 校验通过后求解时（缓存命中或未命中都会先 flush）才执行。body 解析失败
（422）时依赖不再求解，副作用随请求丢弃。没有预检缓存的请求（GET/公开路由/
直接调用依赖函数/测试里绕过中间件）`_AUTH_REQUEST_STATE` 未激活，
:func:`run_auth_side_effect` 立即执行，行为与原来完全一致。

`functools.wraps` 保留 `__module__/__name__/__qualname__` 与 `__wrapped__`
（FastAPI 解析依赖签名与 `core/openapi_security.py` 的映射都依赖它们）。
"""
from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, cast

#: 鉴权依赖标记属性名：路由守卫、预检中间件与静态测试共用这一个判据。
AUTH_DEPENDENCY_MARKER = "__arena_auth_dependency__"


@dataclass
class AuthRequestState:
    """一次请求内的鉴权缓存状态（由预检中间件持有）。

    - `cache`：`id(wrapper) -> 已验证结果`；
    - `pending_effects`：预检阶段登记的写副作用（提交待执行）；
    - `deferring`：True = 预检阶段（只读校验、副作用只登记）；预检通过后置 False，
      真实依赖求解时 flush。
    """

    cache: dict[int, Any] = field(default_factory=dict)
    pending_effects: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    deferring: bool = True


#: 当前请求的鉴权缓存状态；`None` = 请求不经过预检（或已离开作用域）。
_AUTH_REQUEST_STATE: ContextVar[AuthRequestState | None] = ContextVar(
    "arena_auth_request_state", default=None
)


def is_auth_dependency(call: object) -> bool:
    """该可调用对象是否被标记为一等鉴权依赖。"""
    return bool(getattr(call, AUTH_DEPENDENCY_MARKER, False))


def auth_side_effects_managed() -> bool:
    """当前请求是否由预检缓存管理鉴权副作用（True 时应把写操作交给
    :func:`run_auth_side_effect` 延后，而不是在只读校验里直接写库）。"""
    return _AUTH_REQUEST_STATE.get() is not None


async def run_auth_side_effect(effect: Callable[[], Awaitable[None]]) -> None:
    """执行鉴权副作用：预检阶段只登记，真实依赖求解时执行；无预检缓存立即执行。

    `effect` 是零参协程工厂（不捕获已关闭的 DB 会话——延后执行时要自己开新会话）。
    """
    state = _AUTH_REQUEST_STATE.get()
    if state is not None and state.deferring:
        state.pending_effects.append(effect)
        return
    await effect()


async def _flush_side_effects(state: AuthRequestState) -> None:
    """把预检阶段登记的副作用按登记顺序执行（只执行一次；异常向上抛）。"""
    if state.deferring:
        return
    while state.pending_effects:
        effect = state.pending_effects.pop(0)
        await effect()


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
            state = _AUTH_REQUEST_STATE.get()
            if state is None:
                return await func(*args, **kwargs)
            # 真实求解阶段（预检已通过）先 flush 预检登记的副作用，再取结果。
            await _flush_side_effects(state)
            key = id(async_wrapper)
            hit, value = _lookup(state.cache, key)
            if hit:
                return value
            result = await func(*args, **kwargs)
            state.cache[key] = result
            return result

        wrapper: Any = async_wrapper
    else:

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            state = _AUTH_REQUEST_STATE.get()
            if state is None:
                return func(*args, **kwargs)
            key = id(sync_wrapper)
            hit, value = _lookup(state.cache, key)
            if hit:
                return value
            result = func(*args, **kwargs)
            state.cache[key] = result
            return result

        wrapper = sync_wrapper

    setattr(wrapper, AUTH_DEPENDENCY_MARKER, True)
    return cast(F, wrapper)


@contextmanager
def auth_result_cache() -> Iterator[AuthRequestState]:
    """为当前请求开启鉴权结果缓存作用域（预检中间件持有）。

    初始 `deferring=True`（预检阶段）；预检通过后由中间件置 False，让真实依赖
    求解时执行预检登记的副作用。
    """
    state = AuthRequestState()
    context_handle = _AUTH_REQUEST_STATE.set(state)
    try:
        yield state
    finally:
        _AUTH_REQUEST_STATE.reset(context_handle)