"""3 秒实时行情流采集用例（M1）：批量取 tick+五档 → 帧 → 有界 ring → 批量落库。

边界（设计稿 §4.7）：
- 本文件只做数据：不 import / 不调用事件中枢 `PublishEvent`、不 `enqueue_wake`、不调模型；
- 默认开关关闭时 `execute()` 直接返回 skipped，零上游请求；
- 只在连续竞价（09:30–11:30 / 13:00–14:57）且交易日运行，非时段/非交易日不请求；
- 目标集合来自可注入的 `SnapshotScopePort`（M1 用 持仓 ∪ 在途委托 ∪ 观察池 ∪ 活跃池，
  优先级截断默认 50、硬顶 100），M3 再并订阅租约；
- 固定 3 秒节拍由 `QuoteStreamRunner` 驱动，上一拍未回不叠加、不排队补发；
- 单拍上游/落库失败记 gap 后继续下一拍，不阻塞后续拍。
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime

from app.marketdata.domain.ports import TradingCalendarPort
from app.marketdata.domain.quote_stream import (
    GAP_BOOK_MISSING,
    GAP_CALENDAR_UNAVAILABLE,
    GAP_DB_WRITE_FAILED,
    GAP_INVALID_SYMBOLS,
    GAP_QUOTE_STALE,
    GAP_RING_APPEND_FAILED,
    GAP_SEQ_PERSIST_FAILED,
    GAP_SEQ_RESET,
    GAP_TARGET_DROPPED,
    GAP_TARGET_FAILED,
    GAP_UPSTREAM_FAILED,
    GAP_UPSTREAM_SLOW,
    STREAM_CHUNK_SIZE,
    STREAM_DEFAULT_DB_TIMEOUT_SECONDS,
    STREAM_DEFAULT_MAX_SYMBOLS,
    STREAM_DEFAULT_SCOPE_TIMEOUT_SECONDS,
    STREAM_DEFAULT_TIMEOUT_SECONDS,
    STREAM_HARD_MAX_SYMBOLS,
    STREAM_INTERVAL_SECONDS,
    STREAM_MAX_AGE_SECONDS,
    STREAM_SOURCE,
    QuoteStreamBatch,
    QuoteStreamFrame,
    QuoteStreamRing,
    QuoteStreamSeqStorePort,
    QuoteStreamSourcePort,
    StreamBook,
    StreamGap,
    StreamResult,
    StreamTick,
    valid_levels,
)
from app.marketdata.domain.snapshot import (
    BookRow,
    QuoteSnapshotRepositoryPort,
    ScopeResult,
    SnapshotScopePort,
    TickRow,
    plan_symbols,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.time import (
    is_continuous_trading,
    now_cn,
    to_beijing_iso,
    trade_date_of,
)

logger = logging.getLogger(__name__)


def _age_seconds(ts: datetime, as_of: datetime) -> float:
    """容忍无时区的测试数据：按参照时点的时区补齐后再比。"""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=as_of.tzinfo)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=ts.tzinfo)
    return (as_of - ts).total_seconds()


@dataclass
class QuoteStreamStats:
    """进程内可观测计数（不打日志也能看出上游/落库/丢拍情况）。"""

    beats: int = 0
    upstream_failures: int = 0
    dropped_beats: int = 0
    db_failures: int = 0
    seq_persist_failures: int = 0
    ticks_seen: int = 0
    ticks_written: int = 0
    books_seen: int = 0
    books_written: int = 0
    ticks_duplicates: int = 0
    gaps: int = 0


class QuoteStreamSequencer:
    """每交易日单调递增的帧序号；跨进程重启从持久化水位续号。

    - 进程首帧若没有当日水位：`seq` 从 1 重新起算并显式记 `seq_reset` gap，
      不伪装连续（前一进程是否采过该日不可知）；
    - 同一进程跨日：按设计重置为 1（若 store 有该日水位则续号），不记 reset；
    - store 读/写失败：显式记 `seq_persist_failed`，进程内仍单调递增不阻塞采集；
    - `skip` 为被丢弃的节拍数：seq 跳过这些槽位，让断拍在序号上可见。
    """

    def __init__(
        self,
        store: QuoteStreamSeqStorePort | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> None:
        self._store = store
        self._timeout_seconds = timeout_seconds
        self._trade_date: date | None = None
        self._seq = 0
        self._started = False

    async def _store_call(self, coro: Awaitable[object]) -> object:
        if self._timeout_seconds is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=max(0.001, self._timeout_seconds))

    @property
    def trade_date(self) -> date | None:
        return self._trade_date

    @property
    def seq(self) -> int:
        return self._seq

    async def next(self, trade_date: date, *, skip: int = 0) -> tuple[int, list[StreamGap]]:
        gaps: list[StreamGap] = []
        if trade_date != self._trade_date:
            loaded: int | None = None
            load_failed = False
            if self._store is not None:
                try:
                    loaded = await self._store_call(self._store.load(trade_date))
                except Exception as exc:  # noqa: BLE001 — 水位读失败不能阻断采集
                    load_failed = True
                    gaps.append(
                        StreamGap(
                            None,
                            GAP_SEQ_PERSIST_FAILED,
                            f"load:{type(exc).__name__}",
                        )
                    )
            if loaded is not None and loaded >= 0:
                self._seq = loaded
            else:
                self._seq = 0
                if not self._started and not load_failed:
                    gaps.append(
                        StreamGap(
                            None,
                            GAP_SEQ_RESET,
                            f"no_persisted:{trade_date.isoformat()}",
                        )
                    )
            self._trade_date = trade_date
        self._started = True
        self._seq += 1 + max(0, skip)
        return self._seq, gaps

    async def persist(self) -> StreamGap | None:
        if self._store is None or self._trade_date is None:
            return None
        try:
            await self._store_call(self._store.save(self._trade_date, self._seq))
        except Exception as exc:  # noqa: BLE001 — 写失败下一拍继续，gap 显式可见
            return StreamGap(
                None,
                GAP_SEQ_PERSIST_FAILED,
                f"save:{type(exc).__name__}",
            )
        return None


class CollectQuoteStream:
    """3 秒实时行情流采集用例。"""

    def __init__(
        self,
        source: QuoteStreamSourcePort,
        repository: QuoteSnapshotRepositoryPort,
        *,
        ring: QuoteStreamRing,
        sequencer: QuoteStreamSequencer,
        scope: SnapshotScopePort | None = None,
        calendar: TradingCalendarPort | None = None,
        enabled: bool = False,
        max_symbols: int = STREAM_DEFAULT_MAX_SYMBOLS,
        max_age_seconds: float = STREAM_MAX_AGE_SECONDS,
        timeout_seconds: float = STREAM_DEFAULT_TIMEOUT_SECONDS,
        scope_timeout_seconds: float = STREAM_DEFAULT_SCOPE_TIMEOUT_SECONDS,
        db_timeout_seconds: float = STREAM_DEFAULT_DB_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = now_cn,
        stats: QuoteStreamStats | None = None,
    ) -> None:
        self._source = source
        self._repository = repository
        self._ring = ring
        self._sequencer = sequencer
        self._scope = scope
        self._calendar = calendar
        self._enabled = enabled
        self._max_symbols = max_symbols
        self._max_age_seconds = max_age_seconds
        self._timeout_seconds = timeout_seconds
        self._scope_timeout_seconds = scope_timeout_seconds
        self._db_timeout_seconds = db_timeout_seconds
        self._clock = clock
        self.stats = stats if stats is not None else QuoteStreamStats()

    async def execute(
        self,
        *,
        now: datetime | None = None,
        dropped_beats: int = 0,
    ) -> StreamResult:
        as_of = now or self._clock()
        gaps: list[StreamGap] = []
        dropped = max(0, dropped_beats)

        if not self._enabled:
            return self._skipped("disabled", as_of, gaps)

        if not is_continuous_trading(as_of):
            return self._skipped("outside_continuous_trading", as_of, gaps)
        # 先走离线休市表：不依赖「今天的日线已入库」，也不受日历 adapter 可用性影响
        if not is_trading_day(trade_date_of(as_of)):
            return self._skipped("non_trading_day", as_of, gaps)
        if not await self._is_trading_day(as_of, gaps):
            return self._skipped("non_trading_day", as_of, gaps)

        scope_result = await self._load_scope(gaps)
        if scope_result is None:
            return self._skipped("scope_unavailable", as_of, gaps)
        limit = max(0, min(self._max_symbols, STREAM_HARD_MAX_SYMBOLS))
        plan = plan_symbols(
            scope_result,
            extra=(),
            limit=limit,
            book_limit=limit,
        )
        if plan.invalid:
            gaps.append(StreamGap(None, GAP_INVALID_SYMBOLS, str(len(plan.invalid))))
        if plan.dropped:
            # 截断是设计边界，记下来让「为什么没采某只」可审计
            gaps.append(StreamGap(None, GAP_TARGET_DROPPED, str(plan.dropped)))
        if not plan.codes:
            return self._skipped("no_symbols", as_of, gaps)

        requested = list(plan.codes)
        batch = await self._fetch_batch(requested, gaps)

        ticks, books = self._build_observations(requested, batch, as_of, gaps)

        trade_date = trade_date_of(as_of)
        seq, seq_gaps = await self._sequencer.next(trade_date, skip=dropped)
        gaps.extend(seq_gaps)
        if dropped:
            self.stats.dropped_beats += dropped
            gaps.append(StreamGap(None, GAP_UPSTREAM_SLOW, f"dropped_beats:{dropped}"))

        # 水位先落盘：即使本拍落库失败，序号也尽量不丢（写失败记 gap 继续）
        persist_gap = await self._sequencer.persist()
        if persist_gap is not None:
            self.stats.seq_persist_failures += 1
            gaps.append(persist_gap)

        tick_rows = [
            TickRow(
                code=tick.code,
                ts=tick.as_of,
                price=tick.price,
                change_pct=tick.change_pct,
                volume=tick.volume,
                amount=tick.amount,
                source=tick.source,
            )
            for tick in ticks
        ]
        book_rows = [
            BookRow(
                code=book.code,
                ts=book.as_of,
                bids=book.bids,
                asks=book.asks,
                source=book.source,
            )
            for book in books
        ]
        ticks_written = await self._save_ticks(tick_rows, gaps)
        books_written = await self._save_books(book_rows, gaps)

        gaps = self._finalize_frame_gaps(gaps)
        frame = QuoteStreamFrame(
            seq=seq,
            trade_date=trade_date,
            ts=as_of,
            as_of=as_of,
            source=self._frame_source(ticks, books),
            ticks=tuple(ticks),
            books=tuple(books),
            gaps=tuple(gaps),
        )
        ring_appended = 0
        duplicates = 0
        try:
            ring_result = self._ring.append_frame(frame)
            ring_appended = ring_result.appended
            duplicates = ring_result.duplicates
        except Exception as exc:  # noqa: BLE001 — ring 追加失败不阻塞落库/下一拍，显式记 gap
            logger.warning("行情流 ring 追加失败 seq=%d: %s", seq, exc)
            gaps = self._finalize_frame_gaps(
                [*gaps, StreamGap(None, GAP_RING_APPEND_FAILED, type(exc).__name__)]
            )
            frame = replace(frame, gaps=tuple(gaps))

        self.stats.beats += 1
        self.stats.ticks_seen += len(ticks)
        self.stats.ticks_written += ticks_written
        self.stats.books_seen += len(books)
        self.stats.books_written += books_written
        self.stats.ticks_duplicates += duplicates
        self.stats.gaps += len(gaps)

        logger.info(
            "event=quote_stream.beat seq=%d ticks=%d books=%d written=%d/%d "
            "ring_appended=%d duplicates=%d gaps=%d cost_note=as_of=%s",
            seq,
            len(ticks),
            len(books),
            ticks_written,
            books_written,
            ring_appended,
            duplicates,
            len(gaps),
            to_beijing_iso(frame.as_of),
        )
        return StreamResult(
            ran=True,
            skipped=None,
            seq=seq,
            codes=len(requested),
            ticks=ticks_written,
            books=books_written,
            gaps=tuple(gaps),
            as_of=as_of,
            frame=frame,
            duplicates=duplicates,
            ring_appended=ring_appended,
            dropped_beats=dropped,
        )

    # -- 时段 / 范围 -------------------------------------------------------

    async def _is_trading_day(self, as_of: datetime, gaps: list[StreamGap]) -> bool:
        if self._calendar is None:
            return True
        try:
            calendar = await asyncio.wait_for(
                self._calendar.get_calendar(),
                timeout=max(0.001, self._scope_timeout_seconds),
            )
            return calendar.is_trading_day(trade_date_of(as_of))
        except Exception as exc:  # noqa: BLE001 — 日历不可用/超时与调度器同口径：按交易日处理
            logger.warning("行情流交易日历不可用，按交易日处理: %s", exc)
            gaps.append(StreamGap(None, GAP_CALENDAR_UNAVAILABLE, type(exc).__name__))
            return True

    async def _load_scope(self, gaps: list[StreamGap]) -> ScopeResult | None:
        if self._scope is None:
            return ScopeResult()
        try:
            result = await asyncio.wait_for(
                self._scope.list_groups(),
                timeout=max(0.001, self._scope_timeout_seconds),
            )
        except TimeoutError:
            logger.warning(
                "行情流目标范围读取超时（>%.2fs），跳过本拍", self._scope_timeout_seconds
            )
            gaps.append(StreamGap(None, GAP_TARGET_FAILED, "timeout"))
            return None
        except Exception as exc:  # noqa: BLE001 — 范围读取失败：记录并跳过本拍
            logger.warning("行情流目标范围读取失败: %s", exc)
            gaps.append(StreamGap(None, GAP_TARGET_FAILED, type(exc).__name__))
            return None
        for gap in result.gaps:
            gaps.append(StreamGap(None, GAP_TARGET_FAILED, gap))
        return result

    # -- 上游 -------------------------------------------------------------

    async def _fetch_batch(self, requested: list[str], gaps: list[StreamGap]) -> QuoteStreamBatch:
        # 按上游单请求上限分块并发：每块独立 wait_for/失败隔离，某块超时不吃掉
        # 已成功分块的数据（>50 只时不再用外层单个 wait_for 包住全部分块）。
        chunks = [
            (start, requested[start : start + STREAM_CHUNK_SIZE])
            for start in range(0, len(requested), STREAM_CHUNK_SIZE)
        ]
        multi = len(chunks) > 1
        batches = await asyncio.gather(
            *(
                self._fetch_chunk(codes, multi=multi, offset=offset)
                for offset, codes in chunks
            )
        )
        quotes: dict = {}
        depths: dict = {}
        batch_gaps: list[StreamGap] = []
        for batch in batches:
            quotes.update(batch.quotes)
            depths.update(batch.depths)
            batch_gaps.extend(batch.gaps)
        gaps.extend(batch_gaps)
        return QuoteStreamBatch(quotes=quotes, depths=depths, gaps=tuple(batch_gaps))

    async def _fetch_chunk(
        self, codes: list[str], *, multi: bool, offset: int = 0
    ) -> QuoteStreamBatch:
        def detail(base: str) -> str:
            if not multi:
                return base
            return f"{base}:chunk:{offset + 1}..{offset + len(codes)}"

        try:
            batch = await asyncio.wait_for(
                self._source.get_quote_stream(codes),
                timeout=max(0.001, self._timeout_seconds),
            )
        except TimeoutError:
            self.stats.upstream_failures += 1
            logger.warning("行情流上游分块超时 codes=%d", len(codes))
            return QuoteStreamBatch(
                gaps=(StreamGap(None, GAP_UPSTREAM_FAILED, detail("timeout")),)
            )
        except Exception as exc:  # noqa: BLE001 — 单块失败转 gap，不阻塞其它块/下一拍
            self.stats.upstream_failures += 1
            logger.warning("行情流上游分块失败 codes=%d: %s", len(codes), exc)
            return QuoteStreamBatch(
                gaps=(StreamGap(None, GAP_UPSTREAM_FAILED, detail(type(exc).__name__)),)
            )
        if batch.gaps:
            self.stats.upstream_failures += 1
            if multi:
                chunk_tag = f"chunk:{offset + 1}..{offset + len(codes)}"
                batch = replace(
                    batch,
                    gaps=tuple(
                        StreamGap(
                            gap.code,
                            gap.reason,
                            f"{gap.detail}:{chunk_tag}" if gap.detail else chunk_tag,
                        )
                        for gap in batch.gaps
                    ),
                )
        return batch

    # -- 组帧 -------------------------------------------------------------

    def _build_observations(
        self,
        requested: list[str],
        batch: QuoteStreamBatch,
        as_of: datetime,
        gaps: list[StreamGap],
    ) -> tuple[list[StreamTick], list[StreamBook]]:
        ticks: list[StreamTick] = []
        books: list[StreamBook] = []
        for code in requested:
            quote = batch.quotes.get(code)
            tick: StreamTick | None = None
            if quote is None:
                gaps.append(StreamGap(code, GAP_UPSTREAM_FAILED, "quote_missing"))
            elif _age_seconds(quote.as_of, as_of) > self._max_age_seconds:
                gaps.append(StreamGap(code, GAP_QUOTE_STALE, "quote"))
            else:
                tick = StreamTick.from_quote(quote)
                ticks.append(tick)

            depth = batch.depths.get(code)
            book: StreamBook | None = None
            if depth is None:
                gaps.append(StreamGap(code, GAP_BOOK_MISSING, "no_depth"))
            elif _age_seconds(depth.ts, as_of) > self._max_age_seconds:
                gaps.append(StreamGap(code, GAP_QUOTE_STALE, "book"))
            else:
                bids = valid_levels(depth.bids)
                asks = valid_levels(depth.asks)
                if not bids and not asks:
                    gaps.append(StreamGap(code, GAP_BOOK_MISSING, "both_empty"))
                else:
                    if not bids:
                        gaps.append(StreamGap(code, GAP_BOOK_MISSING, "bids_empty"))
                    if not asks:
                        gaps.append(StreamGap(code, GAP_BOOK_MISSING, "asks_empty"))
                    book = StreamBook(
                        code=code,
                        bids=bids,
                        asks=asks,
                        as_of=depth.ts,
                        source=depth.source or STREAM_SOURCE,
                    )
                    books.append(book)
        return ticks, books

    @staticmethod
    def _finalize_frame_gaps(gaps: list[StreamGap]) -> list[StreamGap]:
        """去重但保序（同一 code+reason+detail 只留一条）。"""
        seen: set[tuple[str | None, str, str]] = set()
        out: list[StreamGap] = []
        for gap in gaps:
            key = (gap.code, gap.reason, gap.detail)
            if key in seen:
                continue
            seen.add(key)
            out.append(gap)
        return out

    @staticmethod
    def _frame_source(ticks: list[StreamTick], books: list[StreamBook]) -> str:
        for tick in ticks:
            if tick.source:
                return tick.source
        for book in books:
            if book.source:
                return book.source
        return STREAM_SOURCE

    # -- 落库 -------------------------------------------------------------

    async def _save_ticks(self, rows: list[TickRow], gaps: list[StreamGap]) -> int:
        if not rows:
            return 0
        try:
            return await asyncio.wait_for(
                self._repository.save_ticks(rows),
                timeout=max(0.001, self._db_timeout_seconds),
            )
        except Exception as exc:  # noqa: BLE001 — 单批落库失败/超时记 gap，不阻塞下一拍
            self.stats.db_failures += 1
            gaps.append(StreamGap(None, GAP_DB_WRITE_FAILED, f"ticks:{type(exc).__name__}"))
            logger.warning("行情流 quote_tick 落库失败 rows=%d: %s", len(rows), exc)
            return 0

    async def _save_books(self, rows: list[BookRow], gaps: list[StreamGap]) -> int:
        if not rows:
            return 0
        try:
            return await asyncio.wait_for(
                self._repository.save_books(rows),
                timeout=max(0.001, self._db_timeout_seconds),
            )
        except Exception as exc:  # noqa: BLE001
            self.stats.db_failures += 1
            gaps.append(StreamGap(None, GAP_DB_WRITE_FAILED, f"books:{type(exc).__name__}"))
            logger.warning("行情流 quote_book 落库失败 rows=%d: %s", len(rows), exc)
            return 0

    @staticmethod
    def _skipped(reason: str, as_of: datetime, gaps: list[StreamGap]) -> StreamResult:
        return StreamResult(
            ran=False,
            skipped=reason,
            seq=None,
            codes=0,
            ticks=0,
            books=0,
            gaps=tuple(gaps),
            as_of=as_of,
        )


class QuoteStreamRunner:
    """固定节拍驱动：上一拍未回不叠加、不排队补发（设计稿 §4.6）。

    - 以 `interval_seconds=3` 的固定网格触发；一拍耗时超过节拍时，错过的槽位
      直接丢弃并累计 `dropped_beats` 传给下一拍（帧里记 `upstream_slow` gap，
      seq 跳过这些槽位），不会并发堆积；
    - 仅在配置启用时由 main 启动；`clock` / `sleep` 可注入，单测不真实等待 3 秒；
    - 单拍异常只记日志，循环继续。
    """

    def __init__(
        self,
        beat: Callable[..., Awaitable[StreamResult]],
        *,
        interval_seconds: float = STREAM_INTERVAL_SECONDS,
        tolerance_seconds: float | None = None,
        clock: Callable[[], float] = _time.monotonic,
        sleep: Callable[[float], Awaitable[object]] | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds 必须为正数")
        self._beat = beat
        self._interval = interval_seconds
        self._tolerance = (
            tolerance_seconds
            if tolerance_seconds is not None
            else min(0.25, interval_seconds * 0.1)
        )
        self._clock = clock
        self._sleep = sleep or asyncio.sleep
        self._task: asyncio.Task[None] | None = None
        self._dropped_total = 0
        self._running = False

    @property
    def dropped_total(self) -> int:
        return self._dropped_total

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run_wrapper(), name="quote-stream-runner")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_wrapper(self) -> None:
        self._running = True
        try:
            await self.run()
        finally:
            self._running = False

    async def run(self, *, max_beats: int | None = None) -> None:
        """主循环；`max_beats` 仅测试用（生产不传，直到被取消）。"""
        next_at = self._clock()
        pending_dropped = 0
        completed = 0
        while True:
            now = self._clock()
            if now < next_at:
                await self._sleep(next_at - now)
                now = self._clock()
            if now > next_at + self._tolerance:
                missed = int((now - next_at) // self._interval) + 1
                next_at += missed * self._interval
                pending_dropped += missed
                self._dropped_total += missed
                logger.warning(
                    "event=quote_stream.slow dropped_beats=%d next_at=+%.1fs",
                    missed,
                    next_at - now,
                )
                continue
            try:
                result = await self._beat(dropped_beats=pending_dropped)
                if result is not None and result.skipped == "scope_unavailable":
                    logger.warning(
                        "event=quote_stream.skipped reason=%s gaps=%s",
                        result.skipped,
                        ",".join(gap.label() for gap in result.gaps),
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # 单拍异常不能终止循环
                logger.exception("event=quote_stream.beat_failed")
            pending_dropped = 0
            completed += 1
            if max_beats is not None and completed >= max_beats:
                return
            next_at += self._interval
