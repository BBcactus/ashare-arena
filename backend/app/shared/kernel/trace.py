"""trace_id 贯穿（docs/observability.md）。

一次业务链路（采集 → 分析 → 下单 → 审计）共用一个 trace_id，
跨异步任务/请求通过 `contextvars` 传递，不依赖函数签名层层透传。
"""
from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_trace_id: ContextVar[str | None] = ContextVar("trace_id", default=None)


def new_trace_id() -> str:
    """生成新的 trace_id（32 位十六进制）。"""
    return uuid.uuid4().hex


def get_trace_id() -> str | None:
    """取当前上下文的 trace_id。"""
    return _trace_id.get()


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
