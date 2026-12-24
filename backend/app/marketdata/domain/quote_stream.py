"""3 秒实时行情流（M1）的领域模型：帧、gap、ring 与端口。

只做数值行情（tick + 买卖五档）：本模块及采集用例不发布事件、不唤醒 agent、
不调模型（设计稿 §4.7 硬不变量）。ring 是有界的进程内结构，不新增表。
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.marketdata.domain.models import Depth, DepthLevel, Quote

#: 固定节拍（秒）与单请求超时（秒）
STREAM_INTERVAL_SECONDS = 3.0
STREAM_DEFAULT_TIMEOUT_SECONDS = 2.0
#: 目标集合上限：默认 50，硬顶 100（与设计稿 §4.1/§4.6 一致）
STREAM_DEFAULT_MAX_SYMBOLS = 50
STREAM_HARD_MAX_SYMBOLS = 100
#: 每个 symbol 在 ring 里保留最近 600 拍（≈30 分钟）
STREAM_RING_CAPACITY = 600
#: 行情/盘口超过该年龄视为陈旧（不落库、记 quote_stale）
STREAM_MAX_AGE_SECONDS = 60.0
STREAM_SOURCE = "tencent"

# gap 原因（统一口径，不改写成别的同义词）
GAP_BOOK_MISSING = "book_missing"
GAP_QUOTE_STALE = "quote_stale"
GAP_UPSTREAM_FAILED = "upstream_failed"
GAP_UPSTREAM_SLOW = "upstream_slow"
GAP_SEQ_RESET = "seq_reset"
GAP_SEQ_PERSIST_FAILED = "seq_persist_failed"
GAP_DB_WRITE_FAILED = "db_write_failed"
GAP_TARGET_FAILED = "target_failed"
GAP_CALENDAR_UNAVAILABLE = "calendar_unavailable"
GAP_INVALID_SYMBOLS = "invalid_symbols"
GAP_TARGET_DROPPED = "target_dropped"


@dataclass(frozen=True, slots=True)
class StreamGap:
    """一拍里某只代码（或整拍/整批）的缺失/失败说明，不补 0、不编造。"""

    code: str | None
    reason: str
    detail: str = ""

    def to_payload(self) -> dict[str, str | None]:
        return {"code": self.code, "reason": self.reason, "detail": self.detail}

    def label(self) -> str:
        parts = [self.reason]
        if self.code:
            parts.append(self.code)
        if self.detail:
            parts.append(self.detail)
        return ":".join(parts)


@dataclass(frozen=True, slots=True)
class StreamTick:
    """帧内单只 tick；`as_of` 是上游行情时点（按代码存，不拿批次时间冒充）。"""

    code: str
    price: Decimal
    change_pct: Decimal | None
    volume: int
    amount: Decimal
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    prev_close: Decimal
    limit_up: Decimal
    limit_down: Decimal
    as_of: datetime
    source: str = STREAM_SOURCE

    @classmethod
    def from_quote(cls, quote: Quote, *, source: str | None = None) -> StreamTick:
        return cls(
            code=quote.code,
            price=quote.price,
            change_pct=quote.change_pct,
            volume=quote.volume,
            amount=quote.amount,
            open=quote.open,
            high=quote.high,
            low=quote.low,
            prev_close=quote.prev_close,
            limit_up=quote.limit_up,
            limit_down=quote.limit_down,
            as_of=quote.as_of,
            source=source or quote.source or STREAM_SOURCE,
        )

    @property
    def avg_price(self) -> Decimal | None:
        """成交均价 = 成交额 ÷ 成交量（量缺失/为 0 时返回 None，不除零）。"""
        if not self.volume:
            return None
        return (self.amount / Decimal(self.volume)).quantize(Decimal("0.0001"))


@dataclass(frozen=True, slots=True)
class StreamBook:
    """帧内单只五档；缺失侧保持为空，不补 0 价/0 量。"""

    code: str
    bids: tuple[DepthLevel, ...]
    asks: tuple[DepthLevel, ...]
    as_of: datetime
    source: str = STREAM_SOURCE

    @classmethod
    def from_depth(cls, depth: Depth, *, source: str | None = None) -> StreamBook:
        return cls(
            code=depth.code,
            bids=tuple(depth.bids),
            asks=tuple(depth.asks),
            as_of=depth.ts,
            source=source or depth.source or STREAM_SOURCE,
        )

    @property
    def best_bid(self) -> DepthLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> DepthLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def spread_bps(self) -> Decimal | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None or bid.price <= 0 or ask.price <= 0:
            return None
        mid = (bid.price + ask.price) / 2
        if mid <= 0:
            return None
        return ((ask.price - bid.price) / mid * Decimal(10000)).quantize(Decimal("0.01"))

    @property
    def imbalance(self) -> float | None:
        """买一/卖一量失衡度：(买一量 - 卖一量) / (买一量 + 卖一量)；单边缺失为 None。"""
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        total = bid.qty + ask.qty
        if total <= 0:
            return None
        return (bid.qty - ask.qty) / total


@dataclass(frozen=True, slots=True)
class QuoteStreamFrame:
    """一拍：`seq` 当日单调递增，`ts` 采集时刻，`as_of` 本拍行情时点（各 tick 保留自己的 as_of）。"""

    seq: int
    trade_date: date
    ts: datetime
    as_of: datetime
    source: str
    ticks: tuple[StreamTick, ...] = ()
    books: tuple[StreamBook, ...] = ()
    gaps: tuple[StreamGap, ...] = ()

    def tick_map(self) -> dict[str, StreamTick]:
        return {tick.code: tick for tick in self.ticks}

    def book_map(self) -> dict[str, StreamBook]:
        return {book.code: book for book in self.books}

    def to_payload(self) -> dict:
        return {
            "seq": self.seq,
            "trade_date": self.trade_date.isoformat(),
            "ts": self.ts.isoformat(),
            "as_of": self.as_of.isoformat(),
            "source": self.source,
            "ticks": [
                {
                    "code": t.code,
                    "price": str(t.price),
                    "change_pct": str(t.change_pct) if t.change_pct is not None else None,
                    "volume": t.volume,
                    "amount": str(t.amount),
                    "as_of": t.as_of.isoformat(),
                    "source": t.source,
                }
                for t in self.ticks
            ],
            "books": [
                {
                    "code": b.code,
                    "as_of": b.as_of.isoformat(),
                    "bids": [[str(level.price), level.qty] for level in b.bids],
                    "asks": [[str(level.price), level.qty] for level in b.asks],
                    "source": b.source,
                }
                for b in self.books
            ],
            "gaps": [g.to_payload() for g in self.gaps],
        }


@dataclass(frozen=True, slots=True)
class QuoteStreamBatch:
    """一次同响应批量请求的解析结果（tick + 五档共用一份响应）。"""

    quotes: dict[str, Quote] = field(default_factory=dict)
    depths: dict[str, Depth] = field(default_factory=dict)
    gaps: tuple[StreamGap, ...] = ()


@dataclass(frozen=True, slots=True)
class StreamResult:
    """一次采集用例执行的观测结果（可直接 to_payload 落日志/给 M2 用）。"""

    ran: bool
    skipped: str | None
    seq: int | None
    codes: int
    ticks: int
    books: int
    gaps: tuple[StreamGap, ...]
    as_of: datetime
    frame: QuoteStreamFrame | None = None
    duplicates: int = 0
    ring_appended: int = 0
    dropped_beats: int = 0

    def to_payload(self) -> dict:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "seq": self.seq,
            "codes": self.codes,
            "ticks": self.ticks,
            "books": self.books,
            "gaps": [gap.to_payload() for gap in self.gaps],
            "as_of": self.as_of.isoformat(),
            "duplicates": self.duplicates,
            "ring_appended": self.ring_appended,
            "dropped_beats": self.dropped_beats,
        }


@runtime_checkable
class QuoteStreamSourcePort(Protocol):
    """同一响应批量取 tick + 买卖五档的端口（腾讯实现）。"""

    async def get_quote_stream(self, codes: list[str]) -> QuoteStreamBatch: ...


@runtime_checkable
class QuoteStreamSeqStorePort(Protocol):
    """seq 水位持久化端口（每交易日单调递增，跨进程重启续号）。"""

    async def load(self, trade_date: date) -> int | None: ...

    async def save(self, trade_date: date, seq: int) -> None: ...


@dataclass(frozen=True, slots=True)
class RingEntry:
    """ring 里某只代码的一拍（tick 与五档各自保留自己的 as_of/source）。"""

    seq: int
    trade_date: date
    ts: datetime
    as_of: datetime
    tick: StreamTick | None = None
    book: StreamBook | None = None


@dataclass(frozen=True, slots=True)
class RingAppendResult:
    appended: int
    duplicates: int


class QuoteStreamRing:
    """进程内有界 ring：每 symbol 最近 `capacity` 拍，符号数亦有硬上限。

    - 每个 symbol 一个 `deque(maxlen=capacity)`，旧拍自动淘汰；
    - 符号数超过 `max_symbols` 时淘汰最久未被更新的 symbol（LRU），
      避免日内目标漂移导致字典无限增长；
    - 同一 symbol 相邻拍 `as_of` 相同视为同一行情（幂等，不重复入 ring、不重复计变化）；
    - 跨交易日清空（只保留当日最近 600 拍）。
    """

    def __init__(
        self,
        capacity: int = STREAM_RING_CAPACITY,
        *,
        max_symbols: int = STREAM_HARD_MAX_SYMBOLS,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity 必须为正整数")
        if max_symbols <= 0:
            raise ValueError("max_symbols 必须为正整数")
        self._capacity = capacity
        self._max_symbols = max_symbols
        self._entries: OrderedDict[str, deque[RingEntry]] = OrderedDict()
        self._trade_date: date | None = None
        self._last_seq: int | None = None
        self._duplicates = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def max_symbols(self) -> int:
        return self._max_symbols

    @property
    def trade_date(self) -> date | None:
        return self._trade_date

    @property
    def last_seq(self) -> int | None:
        return self._last_seq

    @property
    def duplicates(self) -> int:
        return self._duplicates

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def __len__(self) -> int:
        return sum(len(bucket) for bucket in self._entries.values())

    def size(self, code: str) -> int:
        bucket = self._entries.get(code)
        return len(bucket) if bucket is not None else 0

    def series(self, code: str, *, limit: int | None = None) -> tuple[RingEntry, ...]:
        """按时间顺序返回某只代码的 ring 条目（最旧→最新），可按 `limit` 取尾部。"""
        bucket = self._entries.get(code)
        if bucket is None:
            return ()
        if limit is not None:
            if limit <= 0:
                return ()
            return tuple(bucket)[-limit:]
        return tuple(bucket)

    def latest(self, code: str) -> RingEntry | None:
        bucket = self._entries.get(code)
        return bucket[-1] if bucket else None

    def since(self, code: str, seq: int) -> tuple[RingEntry, ...]:
        """返回 seq 严格大于给定值的条目（M2 增量读取用）。"""
        bucket = self._entries.get(code)
        if bucket is None:
            return ()
        return tuple(entry for entry in bucket if entry.seq > seq)

    def reset(self) -> None:
        self._entries.clear()
        self._trade_date = None
        self._last_seq = None

    def append_frame(self, frame: QuoteStreamFrame) -> RingAppendResult:
        """把一帧的 tick/book 写入 ring；重复 `(code, as_of)` 跳过并计数。"""
        if self._trade_date is None:
            self._trade_date = frame.trade_date
        elif frame.trade_date != self._trade_date:
            # 跨日：新交易日从空 ring 开始（每 symbol 600 拍只属于当日）
            self._entries.clear()
            self._trade_date = frame.trade_date

        self._last_seq = frame.seq
        tick_map = frame.tick_map()
        book_map = frame.book_map()
        ordered_codes: list[str] = list(tick_map)
        ordered_codes.extend(code for code in book_map if code not in tick_map)

        appended = 0
        duplicates = 0
        for code in ordered_codes:
            tick = tick_map.get(code)
            book = book_map.get(code)
            if tick is not None:
                as_of = tick.as_of
            else:
                assert book is not None  # ordered_codes 只含 tick/book 至少其一的 code
                as_of = book.as_of
            bucket = self._entries.get(code)
            if bucket:
                latest = bucket[-1]
                if latest.as_of == as_of:
                    duplicates += 1
                    self._duplicates += 1
                    self._entries.move_to_end(code)
                    continue
            if bucket is None:
                if len(self._entries) >= self._max_symbols:
                    self._entries.popitem(last=False)
                bucket = deque(maxlen=self._capacity)
                self._entries[code] = bucket
            else:
                self._entries.move_to_end(code)
            bucket.append(
                RingEntry(
                    seq=frame.seq,
                    trade_date=frame.trade_date,
                    ts=frame.ts,
                    as_of=as_of,
                    tick=tick,
                    book=book,
                )
            )
            appended += 1
        return RingAppendResult(appended=appended, duplicates=duplicates)

    def total_entries(self) -> int:
        return len(self)


def valid_levels(levels: Iterable[DepthLevel]) -> tuple[DepthLevel, ...]:
    """从第一档开始保留连续有效档（价>0 且量>0）；缺档/占位 0 即截断，不补零。"""
    out: list[DepthLevel] = []
    for level in levels:
        if level.price <= 0 or level.qty <= 0:
            break
        out.append(level)
    return tuple(out)
