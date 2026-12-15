"""trace_id 贯穿（docs/observability.md）。

一次业务链路（采集 → 分析 → 下单 → 审计）共用一个 trace_id，
跨异步任务/请求通过 `contextvars` 传递，不依赖函数签名层层透传。
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_trace_id: ContextVar[str | None] = ContextVar("trace_id", default=None)

#: 入站 `X-Trace-Id` 允许的形状：1-64 个 `[A-Za-z0-9._-]`。不合法的值不采纳
#: （避免把任意头内容回显进响应/日志，也防头部注入）。
TRACE_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def normalize_trace_id(value: str | None) -> str | None:
    """合法入站 trace id 原样返回（去首尾空白），否则返回 None。"""
    if not value:
        return None
    candidate = value.strip()
    return candidate if TRACE_ID_RE.fullmatch(candidate) else None


def new_trace_id() -> str:
    """生成新的 trace_id（32 位十六进制）。"""
    return uuid.uuid4().hex


def get_trace_id() -> str | None:
    """取当前上下文的 trace_id。"""
    return _trace_id.get()


def trace_id_from_headers(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    """取**第一个合法**的入站 `X-Trace-Id`（重复头时跳过非法值继续找）。"""
    for name, value in headers:
        if name.lower() == b"x-trace-id":
            candidate = normalize_trace_id(value.decode("latin-1"))
            if candidate:
                return candidate
    return None


def trace_id_for_headers(headers: Iterable[tuple[bytes, bytes]]) -> str:
    """取请求的 trace_id：上下文已有就用，否则采纳合法入站头，都没有就新生成。

    供 body 上限层 / 鉴权预检层这类在 TraceMiddleware 之外的中间件复用，保证
    拒绝响应头里的 `X-Trace-Id` 与它们自己的 warning 用同一个值。重复头与
    `TraceMiddleware` 同口径：**取首个合法值**（非法值跳过，不是只看首值）。
    """
    current = get_trace_id()
    if current:
        return current
    return trace_id_from_headers(headers) or new_trace_id()


def ensure_trace_id() -> str:
    """取当前 trace_id，没有就生成一个并写入上下文。"""
    current = _trace_id.get()
    if current is None:
        current = new_trace_id()
        _trace_id.set(current)
    return current


def set_trace_id(trace_id: str) -> Token[str | None]:
    """写入 trace_id，返回可用于 reset 的 token。"""
    return _trace_id.set(trace_id)


def reset_trace_id(token: Token[str | None]) -> None:
    _trace_id.reset(token)


@contextmanager
def trace_scope(trace_id: str | None = None) -> Iterator[str]:
    """在 with 块内绑定 trace_id，退出时恢复原值。"""
    tid = trace_id or new_trace_id()
    token = set_trace_id(tid)
    try:
        yield tid
    finally:
        reset_trace_id(token)
