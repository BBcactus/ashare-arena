"""一等鉴权依赖的标记与「同请求结果复用」（item 153 / item 158 P2-B）。

为什么需要：当前 FastAPI（0.165.x，`fastapi/routing.py::get_request_handler`）在
`solve_dependencies` **之前**就读取/解析 body（`await request.form()` /
`await request.body()`）。结果是 141 个带 body 的路由「先解析后鉴权」：匿名请求
带 12MiB body 会在鉴权拒绝前就被完整缓冲并做 JSON/multipart 解析。

`app.core.route_auth_precheck.RouteAuthPrecheckMiddleware` 在 body 被读之前，先用
`fastapi.dependencies.utils.solve_dependencies` 跑一遍路由上被本装饰器标记的
一等鉴权依赖；成功结果写入本请求的 ContextVar 缓存。随后 FastAPI 正常解析 body、
再次求解依赖时，被标记的依赖直接命中缓存返回同一个结果——不会重复查库。

**副作用延后（item 158 P2-B / item 161 R2）**：预检只做**只读**身份校验。凭证有效时
鉴权依赖本来会写副作用（apikey `last_used_at`、管理员会话滑动续期）。若预检阶段就写，
「凭证有效 + 畸形 body」的请求会在 422 之前留下副作用——等于说「凭证被用过」
发生过一次请求根本没被受理。现在这些写操作通过 :func:`run_auth_side_effect`
登记为「本请求待执行副作用」：预检阶段登记（当时只有只读校验），真实依赖求解时
也只登记（**不在依赖求解时执行**——FastAPI 在 `solve_dependencies` 里先跑依赖、
后校验 body 字段，若在依赖里 flush，`{}` 这类「合法 JSON 但缺必填字段」的 422
仍会 touch）。真正的 flush 由 `RouteAuthPrecheckMiddleware` 在响应阶段做：只有
响应状态 2xx/3xx（请求通过校验、被正常受理）才执行；401/403/422 与其它 4xx/5xx
都不执行。flush 在 `http.response.start` **之后**发生，写失败降级成
`auth_side_effects.flush_failed` warning，不把已确定的响应改成 500。没有预检缓存的
请求（GET/公开路由/直接调用依赖函数/测试里绕过中间件）
`_AUTH_REQUEST_STATE` 未激活，:func:`run_auth_side_effect` 立即执行，行为与原来
完全一致。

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
    - `pending_effects`：预检/依赖求解阶段登记的写副作用（提交待执行）；真正的
      flush 在**响应阶段**（`RouteAuthPrecheckMiddleware` 看到 2xx/3xx
      `http.response.start`）才执行，见 :func:`flush_auth_side_effects`。
    """

    cache: dict[int, Any] = field(default_factory=dict)
    pending_effects: list[Callable[[], Awaitable[None]]] = field(default_factory=list)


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
    """登记鉴权副作用；无预检缓存（状态未激活）时立即执行。

    `effect` 是零参协程工厂（不捕获已关闭的 DB 会话——延后执行时要自己开新会话）。
    有预检缓存时**只登记**：执行时机由请求受理结果决定（响应 2xx/3xx 才 flush），
    见 :func:`flush_auth_side_effects`。
    """
    state = _AUTH_REQUEST_STATE.get()
    if state is not None:
        state.pending_effects.append(effect)
        return
    await effect()


async def flush_auth_side_effects(state: AuthRequestState) -> None:
    """执行本请求登记的副作用（由预检中间件在响应阶段调用；只执行一次）。

    先把待执行项整体摘下再逐个 await：中途异常不会留下半份列表被二次 flush。
    本函数把异常原样抛出，由调用方（预检中间件，此时响应已开始）降级为 warning。
    """
    effects = state.pending_effects
    state.pending_effects = []
    for effect in effects:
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
            # 只读校验/缓存复用；副作用已在函数内通过 run_auth_side_effect 登记，
            # 由响应阶段统一 flush（不在依赖求解时执行——FastAPI 的 body 字段
            # 校验发生在依赖求解之后，见模块 docstring item 161 R2）。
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

    作用域只负责结果缓存与待执行副作用登记；副作用由中间件在响应阶段调用
    :func:`flush_auth_side_effects` 执行（预检拒绝时随作用域丢弃）。
    """
    state = AuthRequestState()
    context_handle = _AUTH_REQUEST_STATE.set(state)
    try:
        yield state
    finally:
        _AUTH_REQUEST_STATE.reset(context_handle)