"""写入来源标记（P3）：把「这行数据从哪个源来」带到仓储层。

设计稿 §6.1.1 的决策 D2：

- 默认靠 `ContextVar`：`SourceRouter` 在调用适配器前 `source_scope(name)`，
  采集用例在 fetch 结束后 `last_source()` 仍能读到刚成功的是哪个源。
- 批量跨源拼装（一次写里混了多个源）**禁止**依赖 contextvar，必须显式传
  `source=` —— 一行只能有一个真实来源。
- 关闭 `MARKETDATA_PROVENANCE_ENABLED` 时仓储忽略 source（迁移列仍在）。

真正的 ContextVar 定义在 `domain/source_health.py`（P2 已建），这里只做
配置开关 + 「调用后仍可读」的语义，避免出现两套来源上下文。
"""
from __future__ import annotations

import functools
import inspect
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from app.core.config import settings
from app.marketdata.domain.source_health import (
    current_source,
    failure_kind,
    note_source,
    source_scope,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable

__all__ = [
    "HealthTaggedPort",
    "current_source",
    "last_source",
    "note_source",
    "resolve_source",
    "source_scope",
    "tagged",
]


def last_source() -> str | None:
    """最近一次成功调用命中的源名（同一 task/context 内）。

    与 `current_source()` 的区别：`source_scope` 退出后会 reset，而采集用例是在
    fetch **之后**才写库，所以路由成功时要先 `note_source` 留下痕迹。
    """
    return current_source()


def resolve_source(explicit: str | None = None) -> str | None:
    """仓储写的最终来源：显式值优先，其次最近一次源调用；关闭开关时一律 None。"""
    if not settings.marketdata_provenance_enabled:
        return None
    return explicit or current_source()


@contextmanager
def tagged(name: str | None) -> Iterator[None]:
    """给一段直连适配器调用打源标；退出后仍可通过 `last_source()` 读到。"""
    with source_scope(name):
        yield
    note_source(name)


class SourceTaggedPort:
    """给 legacy 直连适配器套一层「成功即记源」的代理。

    只在 `SOURCE_ROUTING_MODE=legacy` 的固定源上使用（东财主源、新浪备源、腾讯五档）。
    routed 模式由 `SourceRouter` 自己 `note_source`，不需要这层。
    """

    def __init__(self, name: str, port: Any) -> None:
        self._name = name
        self._port = port

    def __getattr__(self, item: str) -> Any:
        attr = getattr(self._port, item)
        if not inspect.iscoroutinefunction(attr):
            return attr

        @functools.wraps(attr)
        async def _call(*args: Any, **kwargs: Any) -> Any:
            result = await attr(*args, **kwargs)
            note_source(self._name)
            return result

        return _call

    def __repr__(self) -> str:
        return f"SourceTaggedPort({self._name!r}, {self._port!r})"


class HealthTaggedPort:
    """直连端口 + 源健康记账（P5.5）：给「无等价备源」的批量任务用。

    这些任务必须继续直连东财，但失败要能被交互路径的路由器看到，否则东财刚被
    封过、路由器还在往它身上试。与 `SourceTaggedPort` 的区别只有一条：成功/失败
    都写 `InMemorySourceHealthStore`。

    **不要在这里 flush**：健康存储是内存权威 + 每 `SOURCE_HEALTH_FLUSH_SECONDS`
    （15s）批量落库；逐请求 flush 会把 3 秒轮询放大成写热点（设计稿 §7 风险 5）。
    """

    def __init__(
        self,
        name: str,
        port: Any,
        capability: DataCapability,
        health: Any,
        *,
        clock: Any = None,
    ) -> None:
        self._name = name
        self._port = port
        self._capability = capability
        self._health = health
        self._clock = clock or time.monotonic

    def __getattr__(self, item: str) -> Any:
        attr = getattr(self._port, item)
        if not inspect.iscoroutinefunction(attr):
            return attr

        @functools.wraps(attr)
        async def _call(*args: Any, **kwargs: Any) -> Any:
            started = self._clock()
            try:
                result = await attr(*args, **kwargs)
            except DataUnavailable as exc:
                # 与路由器同口径：只有「源不可用」记失败；参数错误/不适用不算源的问题。
                self._health.record_failure(
                    self._name, self._capability, failure_kind(exc)
                )
                raise
            self._health.record_success(
                self._name,
                self._capability,
                int((self._clock() - started) * 1000),
            )
            note_source(self._name)
            return result

        return _call

    def __repr__(self) -> str:
        return f"HealthTaggedPort({self._name!r}, {self._capability.value!r}, {self._port!r})"
