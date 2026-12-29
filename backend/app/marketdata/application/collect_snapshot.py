"""盘中行情快照用例：选范围 → 取行情/五档 → 幂等落 `quote_tick` / `quote_book`。

三条口径：
1. **只落事实**：`ts` 用数据源给的行情时点（`Quote.as_of` / `Depth.ts`），过期行情
   （>300s）直接跳过并记 gap，不拿采集时刻冒充 as_of；数据源没给五档就只落 tick。
2. **缺档不补零**：腾讯盘口用 `0.00/0` 表示「没有该档」，这里从第一档空档截断，
   不把占位零写进 `quote_book`。
3. **幂等**：同一 `(code, ts)` 重复采集由仓储 `ON CONFLICT DO NOTHING` 吞掉；
   用例内也先按主键去重，避免一次事务里自己撞自己。

时段：只在连续竞价 + 交易日跑（与 watch 评估器同口径）。调度器的 interval 任务
本身不判交易日，所以交易日检查必须放在这里。`force=True` 是手动补采用的，
**跳过连续竞价与交易日检查**。
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.marketdata.domain.models import DepthLevel
from app.marketdata.domain.ports import DepthBatchPort, QuotePort, TradingCalendarPort
from app.marketdata.domain.snapshot import (
    BookRow,
    QuoteSnapshotRepositoryPort,
    ScopeResult,
    SnapshotPlan,
    SnapshotScopePort,
    TickRow,
    plan_symbols,
)
from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.time import is_continuous_trading, now_cn, to_beijing_iso, trade_date_of

logger = logging.getLogger(__name__)

# 腾讯单请求上限 ~50 只，与 watch 评估器保持一致
MAX_QUOTE_BATCH = 50
# 行情/盘口太旧就不落库：撮合本身也是「盘口年龄 > 10s 不撮」，快照更不该写旧价
MAX_SNAPSHOT_AGE_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    """一轮快照采集的结果（与 PulseResult 同风格，可直接 to_payload 落日志/接口）。"""

    ran: bool
    skipped: str | None
    codes: int
    ticks: int
    books: int
    gaps: tuple[str, ...]
    as_of: datetime

    def to_payload(self) -> dict:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "codes": self.codes,
            "ticks": self.ticks,
            "books": self.books,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
        }


def _age_seconds(ts: datetime, as_of: datetime) -> float:
    """容忍无时区的测试数据：按参照时点的时区补齐后再比。"""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=as_of.tzinfo)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=ts.tzinfo)
    return (as_of - ts).total_seconds()


def _real_levels(levels: Sequence[DepthLevel]) -> tuple[DepthLevel, ...]:
    """从买一/卖一开始保留连续有效档位；遇到占位 0 即截断（五档不会跳档）。"""
    out: list[DepthLevel] = []
    for level in levels:
        if level.price <= 0 or level.qty <= 0:
            break
        out.append(level)
    return tuple(out)


class CollectQuoteSnapshot:
    """盘中快照采集用例。

    `scope` 为空时只用 `extra_codes`（便于手动指定/测试）；`depths` 为空时只落 tick。
    """

    def __init__(
        self,
        quotes: QuotePort,
        repository: QuoteSnapshotRepositoryPort,
        *,
        scope: SnapshotScopePort | None = None,
        depths: DepthBatchPort | None = None,
        calendar: TradingCalendarPort | None = None,
        extra_codes: Iterable[str] = (),
        max_symbols: int = 200,
        book_max_symbols: int = 50,
        max_age_seconds: float = MAX_SNAPSHOT_AGE_SECONDS,
    ) -> None:
        self._quotes = quotes
        self._repository = repository
        self._scope = scope
        self._depths = depths
        self._calendar = calendar
        self._extra_codes = tuple(extra_codes)
        self._max_symbols = max_symbols
        self._book_max_symbols = book_max_symbols
        self._max_age_seconds = max_age_seconds

    async def execute(self, *, now: datetime | None = None, force: bool = False) -> SnapshotResult:
        as_of = now or now_cn()
        gaps: list[str] = []

        if not force:
            if not is_continuous_trading(as_of):
                return self._skipped("outside_continuous_trading", as_of, gaps)
            # 先走离线休市表：不依赖「今天的日线已入库」，也不受日历 adapter 可用性影响
            if not is_trading_day(trade_date_of(as_of)):
                return self._skipped("non_trading_day", as_of, gaps)
            if not await self._is_trading_day(as_of, gaps):
                return self._skipped("non_trading_day", as_of, gaps)

        scope_result = await self._load_scope(gaps)
        plan = plan_symbols(
            scope_result,
            extra=self._extra_codes,
            limit=self._max_symbols,
            book_limit=self._book_max_symbols,
        )
        if plan.invalid:
            gaps.append(f"snapshot:invalid_symbols:{len(plan.invalid)}")
        if plan.dropped:
            # 截断是设计边界，不是数据缺失；记下来让「为什么没采某只」可审计
            gaps.append(f"snapshot:dropped:{plan.dropped}")
        if not plan.codes:
            return self._skipped("no_symbols", as_of, gaps)

        tick_rows = await self._collect_ticks(plan, as_of, gaps)
        book_rows = await self._collect_books(plan, as_of, gaps)

        ticks = await self._repository.save_ticks(tick_rows) if tick_rows else 0
        books = await self._repository.save_books(book_rows) if book_rows else 0
        return SnapshotResult(
            ran=True,
            skipped=None,
            codes=len(plan.codes),
            ticks=ticks,
            books=books,
            gaps=tuple(gaps),
            as_of=as_of,
        )

    # -- 范围 -------------------------------------------------------------

    async def _load_scope(self, gaps: list[str]) -> ScopeResult:
        if self._scope is None:
            return ScopeResult()
        try:
            result = await self._scope.list_groups()
        except Exception as exc:  # noqa: BLE001 — 范围读取失败：记录并空跑，不让调度任务崩
            logger.warning("行情快照范围读取失败: %s", exc)
            gaps.append(f"snapshot:scope_failed:{type(exc).__name__}")
            return ScopeResult()
        gaps.extend(result.gaps)
        return result

    async def _is_trading_day(self, as_of: datetime, gaps: list[str]) -> bool:
        if self._calendar is None:
            return True
        try:
            calendar = await self._calendar.get_calendar()
            return calendar.is_trading_day(trade_date_of(as_of))
        except Exception as exc:  # noqa: BLE001 — 日历不可用时与调度器同口径：按交易日处理
            logger.warning("行情快照交易日历不可用，按交易日处理: %s", exc)
            gaps.append("snapshot:calendar_unavailable")
            return True

    # -- 行情 -------------------------------------------------------------

    async def _collect_ticks(
        self, plan: SnapshotPlan, as_of: datetime, gaps: list[str]
    ) -> list[TickRow]:
        by_key: dict[tuple[str, datetime], TickRow] = {}
        for start in range(0, len(plan.codes), MAX_QUOTE_BATCH):
            chunk = plan.codes[start : start + MAX_QUOTE_BATCH]
            try:
                quotes = await self._quotes.get_quotes(list(chunk))
            except Exception as exc:  # noqa: BLE001 — 数据源失败 → gap，不伪造 0
                logger.warning("行情快照报价批次失败 codes=%s: %s", chunk[:3], exc)
                gaps.append(f"snapshot:quote_batch_failed:{type(exc).__name__}")
                continue
            # 每批取一次实际命中源：批量里可能整批切到备源，不能只记最后一次。
            batch_source = current_source()
            for code in chunk:
                quote = quotes.get(code)
                if quote is None:
                    gaps.append(f"snapshot:quote_missing:{code}")
                    continue
                if _age_seconds(quote.as_of, as_of) > self._max_age_seconds:
                    gaps.append(f"snapshot:quote_stale:{code}")
                    continue
                row = TickRow(
                    code=code,
                    ts=quote.as_of,
                    price=quote.price,
                    change_pct=quote.change_pct,
                    volume=quote.volume,
                    amount=quote.amount,
                    source=batch_source,
                )
                by_key[(row.code, row.ts)] = row
        return list(by_key.values())

    # -- 五档 -------------------------------------------------------------

    async def _collect_books(
        self, plan: SnapshotPlan, as_of: datetime, gaps: list[str]
    ) -> list[BookRow]:
        if not plan.book_codes:
            return []
        if self._depths is None:
            gaps.append("snapshot:depth_source_unavailable")
            return []
        try:
            depths = await self._depths.get_depths(list(plan.book_codes))
        except Exception as exc:  # noqa: BLE001 — 五档源失败降级为「只落 tick」
            logger.warning("行情快照五档批次失败 codes=%s: %s", plan.book_codes[:3], exc)
            gaps.append(f"snapshot:depth_batch_failed:{type(exc).__name__}")
            return []

        depth_source = current_source()
        rows: list[BookRow] = []
        missing = 0
        for code in plan.book_codes:
            depth = depths.get(code)
            if depth is None or _age_seconds(depth.ts, as_of) > self._max_age_seconds:
                missing += 1
                continue
            bids = _real_levels(depth.bids)
            asks = _real_levels(depth.asks)
            if not bids and not asks:
                missing += 1
                continue
            rows.append(
                BookRow(code=code, ts=depth.ts, bids=bids, asks=asks, source=depth_source)
            )
        if missing:
            gaps.append(f"snapshot:book_missing:{missing}")
        return rows

    @staticmethod
    def _skipped(reason: str, as_of: datetime, gaps: list[str]) -> SnapshotResult:
        return SnapshotResult(
            ran=False,
            skipped=reason,
            codes=0,
            ticks=0,
            books=0,
            gaps=tuple(gaps),
            as_of=as_of,
        )
