"""3 秒实时行情流（M1）的领域模型：帧、gap、ring 与端口。

只做数值行情（tick + 买卖五档）：本模块及采集用例不发布事件、不唤醒 agent、
不调模型（设计稿 §4.7 硬不变量）。ring 是有界的进程内结构，不新增表。
"""
from __future__ import annotations

import struct
from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Protocol, runtime_checkable

from app.marketdata.domain.models import Depth, DepthLevel, Quote

#: 固定节拍（秒）与单请求超时（秒）
STREAM_INTERVAL_SECONDS = 3.0
STREAM_DEFAULT_TIMEOUT_SECONDS = 2.0
#: 一拍内目标范围加载 / 单批落库的独立预算（秒），避免慢源/慢库拖死 3s 节拍
STREAM_DEFAULT_SCOPE_TIMEOUT_SECONDS = 0.5
STREAM_DEFAULT_DB_TIMEOUT_SECONDS = 0.5
#: 腾讯批量行情单请求最多 50 只；采集层按块并发，每块独立超时/失败隔离
STREAM_CHUNK_SIZE = 50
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
GAP_RING_APPEND_FAILED = "ring_append_failed"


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
class QuoteStreamFrameMeta:
    """ring 里保留的一帧元数据（M2 摘要/读取用；不参与紧凑编码，不改 payload_bytes 口径）。

    只存指针级信息（seq/时点/来源/本拍覆盖的代码/本拍 gap），每拍一条，容量与
    ring 每 symbol 拍数一致（默认 600 ≈ 30 分钟）。ring 的 tick/book 仍按 symbol
    独立存放；这份元数据让读侧能回答「这一拍有没有这只」「上游/落库缺口是什么」，
    而不用另建第二套行情流。
    """

    seq: int
    trade_date: date
    ts: datetime
    as_of: datetime
    source: str
    codes: tuple[str, ...] = ()
    gaps: tuple[StreamGap, ...] = ()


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
    - 跨交易日清空（只保留当日最近 `capacity` 拍）。

    内存：ring 内层用紧凑二进制记录（`struct`，约 286 字节/拍，含 tick+五档），
    读取时再解码为 `RingEntry`/`StreamTick`/`StreamBook`，避免每拍常驻
    Python 对象与 Decimal 的 ~3KB 开销（实测 50 只 × 600 拍 < 12 MiB）。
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
        self._entries: OrderedDict[str, deque[bytes]] = OrderedDict()
        self._source_ids: dict[str, int] = {}
        self._source_names: list[str] = []
        self._trade_date: date | None = None
        self._last_seq: int | None = None
        self._duplicates = 0
        #: 最近 capacity 拍的帧元数据（seq/时点/来源/覆盖代码/gaps），供 M2 只读视图使用。
        self._frames: deque[QuoteStreamFrameMeta] = deque(maxlen=capacity)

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

    @property
    def frames(self) -> tuple[QuoteStreamFrameMeta, ...]:
        """ring 保留的最近若干拍元数据（最旧→最新）。"""
        return tuple(self._frames)

    @property
    def last_frame(self) -> QuoteStreamFrameMeta | None:
        return self._frames[-1] if self._frames else None

    def frames_between(
        self, start: datetime, end: datetime
    ) -> tuple[QuoteStreamFrameMeta, ...]:
        """按帧 `as_of` 过滤窗口内元数据（两端闭区间；时区比较前统一到上海）。"""
        from app.shared.kernel.time import to_cn

        lo, hi = to_cn(start), to_cn(end)
        return tuple(meta for meta in self._frames if lo <= to_cn(meta.as_of) <= hi)

    def __len__(self) -> int:
        return sum(len(bucket) for bucket in self._entries.values())

    def payload_bytes(self) -> int:
        """ring 内紧凑记录的字节数（不含 bytes 对象头/容器开销，供容量核算）。"""
        return sum(len(record) for bucket in self._entries.values() for record in bucket)

    def size(self, code: str) -> int:
        bucket = self._entries.get(code)
        return len(bucket) if bucket is not None else 0

    def series(self, code: str, *, limit: int | None = None) -> tuple[RingEntry, ...]:
        """按时间顺序返回某只代码的 ring 条目（最旧→最新），可按 `limit` 取尾部。"""
        bucket = self._entries.get(code)
        if bucket is None:
            return ()
        records = list(bucket)
        if limit is not None:
            if limit <= 0:
                return ()
            records = records[-limit:]
        return tuple(self._decode(code, record) for record in records)

    def latest(self, code: str) -> RingEntry | None:
        bucket = self._entries.get(code)
        if not bucket:
            return None
        return self._decode(code, bucket[-1])

    def since(self, code: str, seq: int) -> tuple[RingEntry, ...]:
        """返回 seq 严格大于给定值的条目（M2 增量读取用）。"""
        bucket = self._entries.get(code)
        if bucket is None:
            return ()
        out: list[RingEntry] = []
        for record in bucket:
            record_seq = _SEQ_ONLY.unpack_from(record, 0)[0]
            if record_seq > seq:
                out.append(self._decode(code, record))
        return tuple(out)

    def reset(self) -> None:
        self._entries.clear()
        self._source_ids.clear()
        self._source_names.clear()
        self._frames.clear()
        self._trade_date = None
        self._last_seq = None

    def _reset_for_new_day(self) -> None:
        self._entries.clear()
        self._source_ids.clear()
        self._source_names.clear()
        self._frames.clear()

    @staticmethod
    def _source_id_in(source: str, source_ids: dict[str, int], source_names: list[str]) -> int:
        source_id = source_ids.get(source)
        if source_id is None:
            source_id = len(source_names)
            if source_id > 0xFFFF:
                raise ValueError("ring 内 source 种类超过上限")
            source_ids[source] = source_id
            source_names.append(source)
        return source_id

    def append_frame(self, frame: QuoteStreamFrame) -> RingAppendResult:
        """把一帧的 tick/book 写入 ring；重复 `(code, as_of)` 跳过并计数。

        先在同一帧内全部编码/校验成功，再原子提交 ring 状态（跨日清空、LRU、
        source 映射、last_seq/duplicates）。编码失败（非法 Decimal、超 5 档、
        溢出等）时 ring 保持调用前状态不变，由调用方记 gap/日志。
        """
        day_changed = self._trade_date is not None and frame.trade_date != self._trade_date
        sim_entries: OrderedDict[str, deque[bytes]] = (
            OrderedDict() if day_changed else OrderedDict(self._entries)
        )
        staged_source_ids = dict(self._source_ids)
        staged_source_names = list(self._source_names)
        ops: list[tuple[str, str, bytes | None]] = []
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
            as_of_us, _ = _encode_dt(as_of)
            bucket = sim_entries.get(code)
            if bucket:
                latest_us = _AS_OF_ONLY.unpack_from(bucket[-1], _AS_OF_OFFSET)[0]
                if latest_us == as_of_us:
                    duplicates += 1
                    sim_entries.move_to_end(code)
                    ops.append(("duplicate", code, None))
                    continue
            entry = RingEntry(
                seq=frame.seq,
                trade_date=frame.trade_date,
                ts=frame.ts,
                as_of=as_of,
                tick=tick,
                book=book,
            )
            record = self._encode(entry, staged_source_ids, staged_source_names)
            if bucket is None:
                if len(sim_entries) >= self._max_symbols:
                    evicted, _ = sim_entries.popitem(last=False)
                    ops.append(("evict", evicted, None))
                sim_entries[code] = deque(maxlen=self._capacity)
                ops.append(("append", code, record))
            else:
                sim_entries.move_to_end(code)
                ops.append(("append", code, record))
            appended += 1

        # 全部预编码成功后才提交：编码异常不会留下半截状态。
        if day_changed:
            # 跨日：新交易日从空 ring 开始（每 symbol 600 拍只属于当日）
            self._reset_for_new_day()
        self._trade_date = frame.trade_date
        self._last_seq = frame.seq
        self._source_ids = staged_source_ids
        self._source_names = staged_source_names
        for op, code, record in ops:
            if op == "evict":
                self._entries.pop(code, None)
                continue
            if op == "duplicate":
                self._entries.move_to_end(code)
                self._duplicates += 1
                continue
            assert record is not None
            bucket = self._entries.get(code)
            if bucket is None:
                bucket = deque(maxlen=self._capacity)
                self._entries[code] = bucket
            else:
                self._entries.move_to_end(code)
            bucket.append(record)
        # 帧元数据与 entries 一起提交（原子）；payload_bytes 口径不含这份元数据。
        self._frames.append(
            QuoteStreamFrameMeta(
                seq=frame.seq,
                trade_date=frame.trade_date,
                ts=frame.ts,
                as_of=frame.as_of,
                source=frame.source,
                codes=tuple(ordered_codes),
                gaps=tuple(frame.gaps),
            )
        )
        return RingAppendResult(appended=appended, duplicates=duplicates)

    def total_entries(self) -> int:
        return len(self)

    # -- 紧凑编码（约 286 B/拍，避免 dataclass+Decimal 的 ~3KB/拍） ------------

    def _encode(
        self,
        entry: RingEntry,
        source_ids: dict[str, int],
        source_names: list[str],
    ) -> bytes:
        ts_us, ts_off = _encode_dt(entry.ts)
        as_of_us, as_of_off = _encode_dt(entry.as_of)
        parts = [
            _ENTRY_HEADER.pack(
                entry.seq,
                ts_us,
                ts_off,
                as_of_us,
                as_of_off,
                1 if entry.tick is not None else 0,
                1 if entry.book is not None else 0,
            )
        ]
        if entry.tick is not None:
            tick = entry.tick
            parts.append(
                _TICK_BODY.pack(
                    _encode_decimal(tick.price),
                    _encode_decimal(tick.change_pct),
                    int(tick.volume),
                    _encode_decimal(tick.amount),
                    _encode_decimal(tick.open),
                    _encode_decimal(tick.high),
                    _encode_decimal(tick.low),
                    _encode_decimal(tick.prev_close),
                    _encode_decimal(tick.limit_up),
                    _encode_decimal(tick.limit_down),
                    self._source_id_in(tick.source, source_ids, source_names),
                )
            )
        if entry.book is not None:
            book = entry.book
            if len(book.bids) > 5 or len(book.asks) > 5:
                raise ValueError("五档最多 5 档")
            book_as_of_us, book_as_of_off = _encode_dt(book.as_of)
            levels = tuple(book.bids) + tuple(book.asks)
            parts.append(
                _BOOK_HEADER.pack(
                    book_as_of_us,
                    book_as_of_off,
                    self._source_id_in(book.source, source_ids, source_names),
                    len(book.bids),
                    len(book.asks),
                )
            )
            parts.extend(
                _LEVEL.pack(_encode_decimal(level.price), int(level.qty))
                for level in levels
            )
        return b"".join(parts)

    def _decode(self, code: str, record: bytes) -> RingEntry:
        seq, ts_us, ts_off, as_of_us, as_of_off, has_tick, has_book = (
            _ENTRY_HEADER.unpack_from(record, 0)
        )
        pos = _ENTRY_HEADER.size
        tick: StreamTick | None = None
        book: StreamBook | None = None
        if has_tick:
            fields = _TICK_BODY.unpack_from(record, pos)
            pos += _TICK_BODY.size
            tick = StreamTick(
                code=code,
                price=_decode_decimal_required(fields[0]),
                change_pct=_decode_decimal(fields[1]),
                volume=int(fields[2]),
                amount=_decode_decimal_required(fields[3]),
                open=_decode_decimal(fields[4]),
                high=_decode_decimal(fields[5]),
                low=_decode_decimal(fields[6]),
                prev_close=_decode_decimal_required(fields[7]),
                limit_up=_decode_decimal_required(fields[8]),
                limit_down=_decode_decimal_required(fields[9]),
                as_of=_decode_dt(as_of_us, as_of_off),
                source=self._source_names[fields[10]],
            )
        if has_book:
            book_us, book_off, source_id, bid_count, ask_count = _BOOK_HEADER.unpack_from(
                record, pos
            )
            pos += _BOOK_HEADER.size
            bids: list[DepthLevel] = []
            asks: list[DepthLevel] = []
            for index in range(bid_count + ask_count):
                price_raw, qty = _LEVEL.unpack_from(record, pos)
                pos += _LEVEL.size
                level = DepthLevel(price=_decode_decimal_required(price_raw), qty=int(qty))
                if index < bid_count:
                    bids.append(level)
                else:
                    asks.append(level)
            book = StreamBook(
                code=code,
                bids=tuple(bids),
                asks=tuple(asks),
                as_of=_decode_dt(book_us, book_off),
                source=self._source_names[source_id],
            )
        assert self._trade_date is not None
        return RingEntry(
            seq=seq,
            trade_date=self._trade_date,
            ts=_decode_dt(ts_us, ts_off),
            as_of=_decode_dt(as_of_us, as_of_off),
            tick=tick,
            book=book,
        )


# 紧凑记录布局（小端、无对齐）：
# 头 30B：seq(8) ts_us(8) ts_off(2) as_of_us(8) as_of_off(2) has_tick(1) has_book(1)
# tick 82B：9 个 Decimal 缩放整数 + volume(8) + source_id(2)
# book 14B + 每档 16B：book_as_of(8) offset(2) source_id(2) bid_count(1) ask_count(1) + (price,qty)
_ENTRY_HEADER = struct.Struct("<qqhqhBB")
_TICK_BODY = struct.Struct("<qqqqqqqqqqH")
_BOOK_HEADER = struct.Struct("<qhHBB")
_LEVEL = struct.Struct("<qq")
_SEQ_ONLY = struct.Struct("<q")
_AS_OF_ONLY = struct.Struct("<q")
_AS_OF_OFFSET = 18
_DECIMAL_SCALE = Decimal(1_000_000)
_DECIMAL_NULL = -(2**63)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _encode_decimal(value: Decimal | None) -> int:
    if value is None:
        return _DECIMAL_NULL
    scaled = int(
        (value * _DECIMAL_SCALE).to_integral_value(rounding=ROUND_HALF_EVEN)
    )
    if scaled == _DECIMAL_NULL or not (-(2**63) < scaled < 2**63):
        raise ValueError(f"Decimal 超出 ring 编码范围: {value}")
    return scaled


def _decode_decimal(raw: int) -> Decimal | None:
    if raw == _DECIMAL_NULL:
        return None
    return Decimal(raw).scaleb(-6)


def _decode_decimal_required(raw: int) -> Decimal:
    value = _decode_decimal(raw)
    assert value is not None
    return value


def _encode_dt(value: datetime) -> tuple[int, int]:
    offset = value.utcoffset()
    offset_minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    delta = aware.astimezone(UTC) - _EPOCH
    microseconds = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return microseconds, offset_minutes


def _decode_dt(microseconds: int, offset_minutes: int) -> datetime:
    tz = timezone(timedelta(minutes=offset_minutes))
    return (_EPOCH + timedelta(microseconds=microseconds)).astimezone(tz)


def valid_levels(levels: Iterable[DepthLevel]) -> tuple[DepthLevel, ...]:
    """从第一档开始保留连续有效档（价>0 且量>0）；缺档/占位 0 即截断，不补零。"""
    out: list[DepthLevel] = []
    for level in levels:
        if level.price <= 0 or level.qty <= 0:
            break
        out.append(level)
    return tuple(out)
