"""盘中行情快照的领域判定：采谁、采多少、哪些进五档。

为什么必须有「范围」而不是全市场：
全市场 5000+ 只 × 每 30 秒 × 4 小时 ≈ 240 万行/天 quote_tick、60 万行/天 quote_book
（按 200/50 只上限则是 9.6 万/2.4 万；口径与算法唯一来源
`docs/collection-schedule.md`「盘中行情快照采集」，评审 F8，改数字先改那里），
且上游单请求最多 ~50 只——全采既打爆数据源
也打爆库。真正需要「可回放的盘中序列」的是**有仓位的、被 agent 观察的、当日活跃的**
标的；其余标的的盘中明细没有消费方。

优先级（守门顺序，超出上限时后面的先丢）：
`position`（持仓，风控/估值要用）→ `order`（有在途委托，贴板排队要封单量）
→ `watch`（agent 观察池，唤醒判定要用）→ `config`（运维手工指定）
→ `active`（当日强势股池，只作补充）。

纯领域模块：只做归一化、去重、排序、截断，不连库不联网。
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.marketdata.domain.models import DepthLevel
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import normalize_code

SCOPE_POSITION = "position"
SCOPE_ORDER = "order"
SCOPE_WATCH = "watch"
SCOPE_CONFIG = "config"
SCOPE_ACTIVE = "active"

# 守门优先级：越靠前越先进入采集范围
SCOPE_PRIORITY: tuple[str, ...] = (
    SCOPE_POSITION,
    SCOPE_ORDER,
    SCOPE_WATCH,
    SCOPE_CONFIG,
    SCOPE_ACTIVE,
)


@dataclass(frozen=True, slots=True)
class SymbolGroup:
    """一组候选标的及其来源（来源只用于排序与观测，不影响落库口径）。"""

    source: str
    codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ScopeResult:
    """范围来源的读取结果。单个来源失败不阻断其它来源，失败项进 gaps。"""

    groups: tuple[SymbolGroup, ...] = ()
    gaps: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SnapshotPlan:
    """本轮实际采集计划：tick 全量、book 取前 `book_limit` 只。"""

    codes: tuple[str, ...]
    book_codes: tuple[str, ...]
    by_source: dict[str, int] = field(default_factory=dict)
    dropped: int = 0
    invalid: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TickRow:
    """`quote_tick` 的一行。`ts` 是行情事实时点（不是采集时刻）。"""

    code: str
    ts: datetime
    price: Decimal | None
    change_pct: Decimal | None
    volume: int | None
    amount: Decimal | None
    etl_error: str | None = None
    source: str | None = None  # P3 来源标记


@dataclass(frozen=True, slots=True)
class BookRow:
    """`quote_book` 的一行。只带数据源真实返回的档位，缺档就是空。"""

    code: str
    ts: datetime
    bids: tuple[DepthLevel, ...] = ()
    asks: tuple[DepthLevel, ...] = ()
    source: str | None = None  # P3 来源标记


@runtime_checkable
class SnapshotScopePort(Protocol):
    """候选标的范围来源（持仓 / 观察池 / 活跃池 / 手工配置的组合）。"""

    async def list_groups(self) -> ScopeResult: ...


@runtime_checkable
class QuoteSnapshotRepositoryPort(Protocol):
    """`quote_tick` / `quote_book` 的落库端口（按主键幂等去重）。"""

    async def save_ticks(self, rows: Sequence[TickRow]) -> int: ...

    async def save_books(self, rows: Sequence[BookRow]) -> int: ...


def _rank(source: str) -> int:
    try:
        return SCOPE_PRIORITY.index(source)
    except ValueError:
        return len(SCOPE_PRIORITY)


def plan_symbols(
    scope: ScopeResult,
    *,
    extra: Iterable[str] = (),
    limit: int,
    book_limit: int,
) -> SnapshotPlan:
    """合并各来源 → 归一化去重 → 按优先级截断。

    `limit` 是本轮报价/tick 上限；`book_limit` 是其中允许再采五档的上限
    （五档请求更贵、行更宽，通常只给持仓和观察池用）。
    """
    groups = list(scope.groups)
    extra_codes = tuple(extra)
    if extra_codes:
        groups.append(SymbolGroup(SCOPE_CONFIG, extra_codes))
    groups.sort(key=lambda group: _rank(group.source))

    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []
    invalid: list[str] = []
    for group in groups:
        for raw in group.codes:
            try:
                code = normalize_code(raw)
            except InvalidArgument:
                invalid.append(raw)
                continue
            if code in seen:
                continue
            seen.add(code)
            ordered.append((code, group.source))

    kept = ordered[: max(limit, 0)]
    by_source: dict[str, int] = {}
    for _, source in kept:
        by_source[source] = by_source.get(source, 0) + 1

    codes = tuple(code for code, _ in kept)
    book_codes = codes[: max(book_limit, 0)] if book_limit > 0 else ()
    return SnapshotPlan(
        codes=codes,
        book_codes=book_codes,
        by_source=by_source,
        dropped=max(0, len(ordered) - len(kept)),
        invalid=tuple(invalid),
    )
