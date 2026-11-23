"""asyncio 事件循环异常过滤：只降级 Windows Proactor 的远端断连。

Windows 上 `ProactorEventLoop` 在 keep-alive 连接被对端 reset 时，会把
`_ProactorBasePipeTransport._call_connection_lost` 的 `ConnectionResetError
[WinError 10054]` 交给事件循环的默认异常处理器，打出带完整栈的 ERROR
（`Exception in callback ...`）。这是上游/连接池正常关连接的一部分，不是业务错误，
但会把日志刷满。

这里只拦**同时满足**两条的异常：

1. 异常类型是 `ConnectionResetError`；
2. 回调是 `_ProactorBasePipeTransport._call_connection_lost`。

其余上下文（包括同样是 `ConnectionResetError` 但出现在别的回调里的）原样交给
安装前的 handler；没有旧 handler 时交回 `loop.default_exception_handler`。
不碰 httpx / 连接池行为，也不改其他日志级别。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _callback_name(context: dict[str, Any]) -> str:
    """取当前回调的 `__qualname__`；`Handle` 的 `_callback` 可能是绑定方法/partial。"""
    handle = context.get("handle")
    callback = getattr(handle, "_callback", None)
    if callback is None:
        return ""
    # functools.partial 之类没有 __qualname__，看它包着的 func
    target = getattr(callback, "__func__", callback)
    name = getattr(target, "__qualname__", "")
    if not name:
        inner = getattr(callback, "func", None)
        name = getattr(inner, "__qualname__", "")
    return name


def is_proactor_reset(context: dict[str, Any]) -> bool:
    """这个事件循环异常是否是「Proactor transport 远端 reset」。"""
    exc = context.get("exception")
    if not isinstance(exc, ConnectionResetError):
        return False
    return _callback_name(context).endswith(
        "_ProactorBasePipeTransport._call_connection_lost"
    )


def install_loop_exception_handler(loop: Any) -> None:
    """给事件循环装过滤器；重复调用会保留最外层已安装的 handler 链。"""
    previous = loop.get_exception_handler()

    def _handler(loop_: Any, context: dict[str, Any]) -> None:
        if is_proactor_reset(context):
            logger.debug(
                "忽略 Proactor 远端断连（ConnectionResetError）：%s",
                _callback_name(context),
            )
            return
        if previous is not None:
            previous(loop_, context)
        else:
            loop_.default_exception_handler(context)

    loop.set_exception_handler(_handler)
