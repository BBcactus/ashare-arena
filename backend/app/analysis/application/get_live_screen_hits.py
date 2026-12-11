"""盘中选股读路径（analysis application，S3）。

S2 的扫描每拍把命中写进 `screen_live_hit`，这里只读：

1. **默认日回退**：`trade_date` 缺省时取该形态最近一个「有命中落库」的交易日
   （`latest_hit_date`），非交易日 / 盘中首拍前也能看到上一扫描日；
2. **命中列表**：按 `pattern` 过滤、`first_seen_at DESC` 取 `limit` 行；
3. **覆盖率**：从最近一次成功的 `screen-live` 任务行取 `coverage` 四个字段
   （表里不存覆盖率，缺了就是 `None`，不当 0）。

**不加 MCP 工具**：agent 已被 `market.box_breakout` 事件唤醒，历史走 `screen_query`；
新增 MCP 工具要动 `docs/mcp-tools.md` 的总数门禁，v1 不做（见 design §5.4、roadmap 缺口）。
"""
from __future__ import annotations

from datetime import date
from typing import Protocol

from app.analysis.domain.live_patterns import BOX_BREAKOUT_20, get_live_pattern
from app.analysis.domain.live_screen import (
    LiveScreenCoverage,
    LiveScreenHit,
    LiveScreenView,
)
from app.shared.kernel.errors import InvalidArgument

#: 默认形态（与 S2 的 `scan_live_screen.PATTERN` 同值）。
DEFAULT_PATTERN = BOX_BREAKOUT_20
#: 默认返回条数（design §5.4）。
DEFAULT_LIMIT = 200
#: 单次上限：再多应该走分页/统计，不把全市场一次性吐给前端。
MAX_LIMIT = 1000


class LiveScreenReadPort(Protocol):
    """S3 读路径的最小依赖（`SqlLiveScreenStore` 实现）。"""

    async def latest_hit_date(self, pattern: str) -> date | None: ...

    async def list_hits(
        self, trade_date: date, pattern: str, *, limit: int = DEFAULT_LIMIT
    ) -> list[LiveScreenHit]: ...

    async def scan_coverage(self, trade_date: date) -> LiveScreenCoverage | None: ...


class GetLiveScreenHits:
    """某交易日某形态的命中列表；`trade_date` 缺省回退最近一个扫描日。"""

    def __init__(self, store: LiveScreenReadPort) -> None:
        self._store = store

    async def execute(
        self,
        *,
        trade_date: date | None = None,
        pattern: str = DEFAULT_PATTERN,
        limit: int = DEFAULT_LIMIT,
    ) -> LiveScreenView:
        # 形态名是外部输入：未注册直接 422，避免「拼错 → 静默空列表」。
        if get_live_pattern(pattern) is None:
            raise InvalidArgument(f"未注册的盘中形态 {pattern}")
        if not 1 <= limit <= MAX_LIMIT:
            raise InvalidArgument(f"limit 必须在 1..{MAX_LIMIT} 之间，收到 {limit}")

        resolved = trade_date or await self._store.latest_hit_date(pattern)
        if resolved is None:
            # 库里还没有任何该形态的命中：不给今天，让前端按空态处理。
            return LiveScreenView(pattern=pattern)

        hits = await self._store.list_hits(resolved, pattern, limit=limit)
        coverage = await self._store.scan_coverage(resolved) or LiveScreenCoverage()
        # 列表的 as_of = 各命中行里最新的上游快照时点，不是 now()。
        as_of = max((hit.as_of for hit in hits), default=None)
        return LiveScreenView(
            pattern=pattern,
            trade_date=resolved,
            as_of=as_of,
            hits=tuple(hits),
            coverage=coverage,
        )


__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_PATTERN",
    "MAX_LIMIT",
    "GetLiveScreenHits",
    "LiveScreenReadPort",
]
