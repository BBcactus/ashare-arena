"""盘中快照的「谁值得采」组合器。

跨域读取（持仓在 trading、观察池在 agent、强势股在东财）不在这里写 SQL/HTTP，
而是由 `main.py` 注入各域已有的只读查询函数：
- 依赖方向保持 `marketdata.infrastructure` 不 import trading/agent 的仓储实现；
- 单个来源失败不影响其它来源，失败项转成 gap（与采集口径一致）。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence

from app.marketdata.domain.snapshot import ScopeResult, SymbolGroup

logger = logging.getLogger(__name__)

CodeLoader = Callable[[], Awaitable[Sequence[str]]]


class CompositeSnapshotScope:
    """按注入顺序组合多个候选来源（顺序只影响说明，最终排序在 domain 做）。"""

    def __init__(self, loaders: Iterable[tuple[str, CodeLoader]]) -> None:
        self._loaders = tuple(loaders)

    async def list_groups(self) -> ScopeResult:
        groups: list[SymbolGroup] = []
        gaps: list[str] = []
        for source, loader in self._loaders:
            try:
                codes = await loader()
            except Exception as exc:  # noqa: BLE001 — 一个来源坏了，其余来源照采
                logger.warning("行情快照范围来源 %s 读取失败: %s", source, exc)
                gaps.append(f"snapshot:scope_failed:{source}")
                continue
            groups.append(SymbolGroup(source=source, codes=tuple(codes)))
        return ScopeResult(groups=tuple(groups), gaps=tuple(gaps))
