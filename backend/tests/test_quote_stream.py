"""M1 3 秒实时行情流单测：解析/节拍/ring/seq/落库降级/不触发唤醒。

不连库、不联网：上游用 fake client，时钟/睡眠注入，落库用 fake repository。
真实 `quote_tick`/`quote_book` 批量写与幂等由 `test_quote_stream_db.py` 覆盖。
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import tracemalloc
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.core.config import Settings
from app.marketdata.application import collect_quote_stream as app_module
from app.marketdata.application.collect_quote_stream import (
    CollectQuoteStream,
    QuoteStreamRunner,
    QuoteStreamSequencer,
    QuoteStreamStats,
)
from app.marketdata.domain import quote_stream as domain_module
from app.marketdata.domain.models import Depth, DepthLevel, Quote
from app.marketdata.domain.quote_stream import (
    GAP_BOOK_MISSING,
    GAP_DB_WRITE_FAILED,
    GAP_QUOTE_STALE,
    GAP_RING_APPEND_FAILED,
    GAP_SEQ_PERSIST_FAILED,
    GAP_SEQ_RESET,
    GAP_UPSTREAM_FAILED,
    GAP_UPSTREAM_SLOW,
    QuoteStreamBatch,
    QuoteStreamFrame,
    QuoteStreamRing,
    StreamBook,
    StreamGap,
    StreamResult,
    StreamTick,
)
from app.marketdata.domain.snapshot import ScopeResult, SymbolGroup
from app.marketdata.infrastructure import quote_stream as infra_module
from app.marketdata.infrastructure.quote_stream import FileQuoteStreamSeqStore
from app.marketdata.infrastructure.registry import SourceContext, build
from app.marketdata.infrastructure.tencent import TencentAdapter, TencentFetchError
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 12, 24, 10, 0, 0, tzinfo=CN_TZ)  # 周四上午连续竞价
DAY = date(2026, 12, 24)


# ---------------------------------------------------------------- fake 上游


def _line(
    code: str = "600000",
    *,
    ts: str = "20261224100003",
    price: str = "10.50",
    prev_close: str = "10.40",
    f6: str = "1234",
    bids: list[tuple[str, str]] | None = None,
    asks: list[tuple[str, str]] | None = None,
    include_quote: bool = True,
    name: str = "测试股",
) -> str:
    parts = ["0"] * 40
    parts[0] = "1"
    parts[1] = name
    parts[2] = code
    parts[3] = price if include_quote else "0"
    parts[4] = prev_close
    parts[5] = "10.45"
    parts[6] = f6
    parts[30] = ts
    parts[32] = "1.00"
    parts[33] = "10.60"
    parts[34] = "10.30"
    parts[37] = "105.0"
    bid_levels = bids if bids is not None else [
        (str(Decimal("10.49") - Decimal(i) / 100), str(100 + i)) for i in range(5)
    ]
    ask_levels = asks if asks is not None else [
        (str(Decimal("10.50") + Decimal(i) / 100), str(200 + i)) for i in range(5)
    ]
    for i in range(5):
        if i < len(bid_levels):
            parts[9 + i * 2], parts[10 + i * 2] = bid_levels[i]
        if i < len(ask_levels):
            parts[19 + i * 2], parts[20 + i * 2] = ask_levels[i]
    return f'v_{code}="{ "~".join(parts) }";'


class _Resp:
    def __init__(self, text: str, status: int = 200) -> None:
        self.content = text.encode("gbk")
        self.status_code = status

    def raise_for_status(self) -> None:
        return None


class _Client:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, float | None]] = []

    async def get(self, url, headers=None, timeout=None):
        self.calls.append((url, timeout))
        result = self.handler(url, timeout)
        if isinstance(result, BaseException):
            raise result
        return result


def _adapter(handler, **kwargs) -> TencentAdapter:
    return TencentAdapter(_Client(handler), **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 解析/适配器


def test_parse_depth_filters_zero_and_keeps_single_side():
    # 688 卖一量 0（M0 观测到的单边空）：asks 为空、bids 保留；量按手 ×100 换算成股
    text = _line(
        "688002",
        ts="20261224100005",
        price="113.50",
        prev_close="111.60",
        f6="30630174",
        bids=[("113.49", "29"), ("113.48", "5")],
        asks=[("0.00", "0"), ("0.00", "0")],
    )
    depth = TencentAdapter.parse_depth(text, code="688002")
    assert len(depth.bids) == 2
    assert depth.bids[0] == DepthLevel(price=Decimal("113.49"), qty=2900)  # 29 手 ×100 股
    assert depth.asks == ()
    assert depth.ts == datetime(2026, 12, 24, 10, 0, 5, tzinfo=CN_TZ)


def test_parse_depth_stops_side_at_first_invalid_level():
    # 买一有效、买二占位 0、买三又有值：从第一档截断，不能把买三当买二
    text = _line(
        bids=[("10.49", "100"), ("0.00", "0"), ("10.47", "300")],
        asks=[("10.50", "200"), ("10.51", "0"), ("10.52", "400")],
    )
    depth = TencentAdapter.parse_depth(text, code="600000")
    assert [level.price for level in depth.bids] == [Decimal("10.49")]
    assert [level.qty for level in depth.bids] == [10000]
    assert [level.price for level in depth.asks] == [Decimal("10.50")]
    assert [level.qty for level in depth.asks] == [20000]


def test_parse_depth_both_sides_empty_raises():
    text = _line(bids=[("0", "0")], asks=[("0", "0")])
    with pytest.raises(DataUnavailable):
        TencentAdapter.parse_depth(text, code="600000")


def test_get_quote_stream_parses_tick_and_book_from_single_response():
    text = _line("600000", ts="20261224100003") + _line(
        "688002",
        ts="20261224100012",
        price="113.50",
        prev_close="111.60",
        f6="30630174",
        bids=[("113.49", "29")],
        asks=[("113.51", "31")],
    )
    adapter = _adapter(lambda url, timeout: _Resp(text))

    batch = asyncio.run(adapter.get_quote_stream(["600000", "688002", "600000"]))

    assert len(adapter._client.calls) == 1  # type: ignore[attr-defined]
    url, timeout = adapter._client.calls[0]  # type: ignore[attr-defined]
    assert "sh600000" in url and "sh688002" in url
    assert timeout == 2.0  # 流行情 2s 超时，不是普通行情的 6s
    assert set(batch.quotes) == {"600000", "688002"}
    assert set(batch.depths) == {"600000", "688002"}
    assert batch.gaps == ()
    assert batch.quotes["600000"].as_of == datetime(2026, 12, 24, 10, 0, 3, tzinfo=CN_TZ)
    assert batch.quotes["688002"].as_of == datetime(2026, 12, 24, 10, 0, 12, tzinfo=CN_TZ)
    assert batch.depths["688002"].ts == batch.quotes["688002"].as_of
    # 688 成交量是股（f6 不乘 100），五档量是手×100
    assert batch.quotes["688002"].volume == 30630174
    assert batch.depths["688002"].bids[0].qty == 2900
    assert batch.depths["688002"].asks[0].qty == 3100


def test_get_quote_stream_chunks_over_50_codes():
    codes = [f"600{i:03d}" for i in range(1, 52)]
    adapter = _adapter(lambda url, timeout: _Resp(""))

    batch = asyncio.run(adapter.get_quote_stream(codes))

    assert len(adapter._client.calls) == 2  # type: ignore[attr-defined]
    assert batch.quotes == {}
    assert batch.gaps == ()


def test_get_quote_stream_partial_malformed_fields_record_gaps_not_fake_data():
    valid = _line("600000", ts="20261224100003")
    bad_ts = _line("000001", ts="not-a-ts")
    short_parts = ["0"] * 34
    short_parts[2] = "600519"
    short_parts[30] = "20261224100003"
    short = f'v_sh600519="{"~".join(short_parts)}";'
    invalid_code = _line("ABCDEF", ts="20261224100003")
    text = valid + bad_ts + short + invalid_code + "garbage;"
    adapter = _adapter(lambda url, timeout: _Resp(text))

    batch = asyncio.run(adapter.get_quote_stream(["600000", "000001", "600519"]))

    assert set(batch.quotes) == {"600000"}
    assert set(batch.depths) == {"600000"}
    labels = {(g.code, g.reason, g.detail) for g in batch.gaps}
    assert ("000001", GAP_UPSTREAM_FAILED, "malformed_ts") in labels
    assert ("600519", GAP_UPSTREAM_FAILED, "malformed_quote_and_depth") in labels
    assert (None, GAP_UPSTREAM_FAILED, "malformed_line") in labels


def test_get_quote_stream_tick_malformed_but_book_valid_returns_partial():
    # 字段不足 39 段：tick 解析失败、五档（≥35 段）仍可解析 → 只返回 depth
    parts = ["0"] * 36
    parts[1] = "测试股"
    parts[2] = "600000"
    parts[30] = "20261224100003"
    for i in range(5):
        parts[9 + i * 2], parts[10 + i * 2] = "10.49", "100"
        parts[19 + i * 2], parts[20 + i * 2] = "10.50", "200"
    text = f'v_sh600000="{"~".join(parts)}";'
    adapter = _adapter(lambda url, timeout: _Resp(text))

    batch = asyncio.run(adapter.get_quote_stream(["600000"]))

    assert batch.quotes == {}
    assert set(batch.depths) == {"600000"}


@pytest.mark.parametrize(
    ("result", "kind"),
    [
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError("refused"), "network"),
        (_Resp("err", status=429), "http_429"),
        (_Resp("err", status=503), "http_status"),
    ],
)
def test_get_quote_stream_explicit_failures_do_not_raise(result, kind):
    adapter = _adapter(lambda url, timeout, result=result: result)

    batch = asyncio.run(adapter.get_quote_stream(["600000"]))

    assert batch.quotes == {}
    assert batch.depths == {}
    assert len(batch.gaps) == 1
    gap = batch.gaps[0]
    assert gap.reason == GAP_UPSTREAM_FAILED
    assert gap.detail.startswith("chunk:1..1:")
    assert kind in (gap.detail or "")


def test_get_quote_stream_failed_chunk_does_not_drop_other_chunk():
    codes = [f"600{i:03d}" for i in range(1, 52)]
    calls = {"n": 0}

    def handler(url, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Resp("rate limited", status=429)
        return _Resp(_line("600051"))

    adapter = _adapter(handler)
    batch = asyncio.run(adapter.get_quote_stream(codes))

    assert set(batch.quotes) == {"600051"}
    assert any(g.detail == "chunk:1..50:http_429:429" for g in batch.gaps)


def test_fetch_stream_text_rate_limited_is_explicit(monkeypatch):
    from app.marketdata.infrastructure.ratelimit import UpstreamRateLimited

    async def fail_get(*args, **kwargs):
        raise UpstreamRateLimited("rate limited sh600000")

    adapter = _adapter(lambda url, timeout: _Resp(""))
    monkeypatch.setattr(adapter._client, "get", fail_get)  # type: ignore[attr-defined]

    batch = asyncio.run(adapter.get_quote_stream(["600000"]))

    assert batch.gaps and "rate_limited" in (batch.gaps[0].detail or "")


def test_tencent_fetch_error_keeps_kind_and_status():
    err = TencentFetchError("boom", kind="http_429", status=429)
    assert isinstance(err, DataUnavailable)
    assert err.kind == "http_429" and err.status == 429


# ---------------------------------------------------------------- 目标/时段/开关


def _quote(code: str, as_of: datetime = NOW, **overrides) -> Quote:
    data = {
        "code": code,
        "name": "测试股",
        "price": Decimal("10.50"),
        "change_pct": Decimal("0.0096"),
        "prev_close": Decimal("10.40"),
        "limit_up": Decimal("11.44"),
        "limit_down": Decimal("9.36"),
        "volume": 1000,
        "amount": Decimal(10500),
        "as_of": as_of,
        "ingested_at": as_of,
        "source": "tencent",
        "open": Decimal("10.45"),
        "high": Decimal("10.60"),
        "low": Decimal("10.30"),
    }
    data.update(overrides)
    return Quote(**data)


def _depth(
    code: str = "600000",
    *,
    ts: datetime = NOW,
    bids: tuple[DepthLevel, ...] | None = None,
    asks: tuple[DepthLevel, ...] | None = None,
) -> Depth:
    return Depth(
        code=code,
        bids=bids
        if bids is not None
        else (DepthLevel(price=Decimal("10.49"), qty=100),),
        asks=asks
        if asks is not None
        else (DepthLevel(price=Decimal("10.50"), qty=200),),
        ts=ts,
        ingested_at=ts,
        source="tencent",
    )


class FakeSource:
    def __init__(
        self,
        batch: QuoteStreamBatch | None = None,
        *,
        fail: Exception | None = None,
        delay: float = 0.0,
        delays: dict[str, float] | None = None,
    ) -> None:
        self.batch = batch or QuoteStreamBatch()
        self.fail = fail
        self.delay = delay
        self.delays = dict(delays or {})
        self.calls: list[list[str]] = []

    async def get_quote_stream(self, codes: list[str]) -> QuoteStreamBatch:
        self.calls.append(list(codes))
        delay = self.delays.get(codes[0], self.delay) if codes else self.delay
        if delay:
            await asyncio.sleep(delay)
        if self.fail is not None:
            raise self.fail
        return self.batch


class FakeRepo:
    def __init__(
        self,
        *,
        fail_ticks: bool = False,
        fail_books: bool = False,
        delay_ticks: float = 0.0,
        delay_books: float = 0.0,
    ) -> None:
        self.fail_ticks = fail_ticks
        self.fail_books = fail_books
        self.delay_ticks = delay_ticks
        self.delay_books = delay_books
        self.tick_calls: list[list] = []
        self.book_calls: list[list] = []
        self.ticks: list = []
        self.books: list = []

    async def save_ticks(self, rows):
        self.tick_calls.append(list(rows))
        if self.delay_ticks:
            await asyncio.sleep(self.delay_ticks)
        if self.fail_ticks:
            raise RuntimeError("tick db down")
        self.ticks.extend(rows)
        return len(rows)

    async def save_books(self, rows):
        self.book_calls.append(list(rows))
        if self.delay_books:
            await asyncio.sleep(self.delay_books)
        if self.fail_books:
            raise RuntimeError("book db down")
        self.books.extend(rows)
        return len(rows)


class FakeScope:
    def __init__(
        self, codes: list[str] | None = None, *, fail: bool = False, delay: float = 0.0
    ) -> None:
        self.codes = list(codes or [])
        self.fail = fail
        self.delay = delay
        self.calls = 0

    async def list_groups(self) -> ScopeResult:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("scope down")
        return ScopeResult(groups=(SymbolGroup("position", tuple(self.codes)),))


def _collector(
    source: FakeSource,
    repo: FakeRepo | None = None,
    *,
    scope: FakeScope | None = None,
    ring: QuoteStreamRing | None = None,
    sequencer: QuoteStreamSequencer | None = None,
    enabled: bool = True,
    **kwargs,
) -> CollectQuoteStream:
    return CollectQuoteStream(
        source,
        repo if repo is not None else FakeRepo(),
        ring=ring if ring is not None else QuoteStreamRing(),
        sequencer=sequencer if sequencer is not None else QuoteStreamSequencer(),
        scope=scope if scope is not None else FakeScope(),
        enabled=enabled,
        **kwargs,
    )


def test_default_config_is_disabled():
    assert Settings.model_fields["quote_stream_enabled"].default is False
    assert Settings.model_fields["quote_stream_max_symbols"].default == 50
    assert Settings.model_fields["quote_stream_timeout_seconds"].default == 2.0
    assert Settings.model_fields["quote_stream_scope_timeout_seconds"].default == 0.5
    assert Settings.model_fields["quote_stream_db_timeout_seconds"].default == 0.5
    assert Settings.model_fields["quote_stream_raw_enabled"].default is False
    assert Settings.model_fields["quote_stream_ring_capacity"].default == 600


def test_disabled_makes_zero_upstream_calls_and_writes_nothing():
    source = FakeSource(QuoteStreamBatch(quotes={"600000": _quote("600000")}))
    repo = FakeRepo()
    ring = QuoteStreamRing()
    use_case = _collector(
        source, repo, scope=FakeScope(["600000"]), ring=ring, enabled=False
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "disabled"
    assert result.frame is None
    assert source.calls == []
    assert repo.tick_calls == [] and repo.book_calls == []
    assert len(ring) == 0
    assert result.seq is None


@pytest.mark.parametrize(
    ("moment", "skipped"),
    [
        (datetime(2026, 12, 24, 9, 29, 59, tzinfo=CN_TZ), "outside_continuous_trading"),
        (datetime(2026, 12, 24, 11, 30, 1, tzinfo=CN_TZ), "outside_continuous_trading"),
        (datetime(2026, 12, 24, 12, 0, 0, tzinfo=CN_TZ), "outside_continuous_trading"),
        (datetime(2026, 12, 24, 14, 57, 0, tzinfo=CN_TZ), "outside_continuous_trading"),
        (datetime(2026, 12, 26, 10, 0, 0, tzinfo=CN_TZ), "non_trading_day"),  # 周六
    ],
)
def test_outside_window_or_non_trading_day_makes_zero_requests(moment, skipped):
    source = FakeSource()
    use_case = _collector(source, scope=FakeScope(["600000"]))

    result = asyncio.run(use_case.execute(now=moment))

    assert result.ran is False
    assert result.skipped == skipped
    assert source.calls == []


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 24, 9, 30, 0, tzinfo=CN_TZ),
        datetime(2026, 12, 24, 11, 29, 59, tzinfo=CN_TZ),
        datetime(2026, 12, 24, 13, 0, 0, tzinfo=CN_TZ),
        datetime(2026, 12, 24, 14, 56, 0, tzinfo=CN_TZ),
    ],
)
def test_continuous_window_boundaries_are_included(moment):
    source = FakeSource()
    use_case = _collector(source, scope=FakeScope(["600000"]))

    result = asyncio.run(use_case.execute(now=moment))

    assert result.ran is True
    assert len(source.calls) == 1


def test_no_targets_skips_without_upstream_request():
    source = FakeSource()
    ring = QuoteStreamRing()
    use_case = _collector(source, scope=FakeScope([]), ring=ring)

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "no_symbols"
    assert source.calls == []
    assert len(ring) == 0


def test_scope_failure_records_gap_and_skips_without_request():
    source = FakeSource()
    use_case = _collector(source, scope=FakeScope(["600000"], fail=True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.skipped == "scope_unavailable"
    assert any(g.reason == "target_failed" and g.detail == "RuntimeError" for g in result.gaps)
    assert source.calls == []


def test_target_limit_defaults_to_50_and_hard_caps_at_100():
    codes = [f"60{i:04d}" for i in range(1, 121)]

    source_50 = FakeSource()
    use_case_50 = _collector(source_50, scope=FakeScope(codes))
    result_50 = asyncio.run(use_case_50.execute(now=NOW))
    assert len(source_50.calls[0]) == 50
    assert result_50.codes == 50
    assert any(g.reason == "target_dropped" for g in result_50.gaps)

    source_cap = FakeSource()
    use_case_cap = _collector(source_cap, scope=FakeScope(codes), max_symbols=999)
    asyncio.run(use_case_cap.execute(now=NOW))
    assert [len(call) for call in source_cap.calls] == [50, 50]

    source_80 = FakeSource()
    use_case_80 = _collector(source_80, scope=FakeScope(codes), max_symbols=80)
    asyncio.run(use_case_80.execute(now=NOW))
    assert [len(call) for call in source_80.calls] == [50, 30]


# ---------------------------------------------------------------- 帧/ring/落库


def test_happy_path_frame_ring_and_repository_rows():
    src_ts = NOW - timedelta(seconds=2)
    src_688 = NOW - timedelta(seconds=8)
    batch = QuoteStreamBatch(
        quotes={
            "600000": _quote("600000", as_of=src_ts),
            "688002": _quote("688002", as_of=src_688, price=Decimal("113.50")),
        },
        depths={
            "600000": _depth("600000", ts=src_ts),
            "688002": _depth("688002", ts=src_688, asks=()),
        },
    )
    source = FakeSource(batch)
    repo = FakeRepo()
    ring = QuoteStreamRing()
    sequencer = QuoteStreamSequencer()
    use_case = _collector(
        source, repo, scope=FakeScope(["600000", "688002"]), ring=ring, sequencer=sequencer
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True
    assert result.seq == 1
    frame = result.frame
    assert frame is not None
    assert frame.seq == 1 and frame.trade_date == DAY
    assert frame.ts == NOW and frame.as_of == NOW
    # as_of 按代码保留，不拿批次时间冒充
    ticks = frame.tick_map()
    assert ticks["600000"].as_of == src_ts
    assert ticks["688002"].as_of == src_688
    assert frame.tick_map()["600000"].avg_price is not None
    # 688 卖侧为空：book 仍保留买侧，同时显式记 book_missing
    book_688 = frame.book_map()["688002"]
    assert book_688.asks == ()
    assert len(book_688.bids) == 1
    assert any(
        g.code == "688002" and g.reason == GAP_BOOK_MISSING and g.detail == "asks_empty"
        for g in frame.gaps
    )
    assert any(g.reason == GAP_SEQ_RESET for g in frame.gaps)  # 首帧无水位的显式 gap
    # 落库 rows：tick/book 的 ts 都是各自 as_of
    assert [row.ts for row in repo.ticks] == [src_ts, src_688]
    assert [row.ts for row in repo.books] == [src_ts, src_688]
    assert repo.ticks[0].source == "tencent"
    assert len(ring.series("600000")) == 1
    assert ring.series("600000")[0].tick is not None
    assert ring.series("600000")[0].book is not None
    assert ring.last_seq == 1

    # 第二拍同一 (code, as_of)：ring 幂等、不重复计变化；seq 继续递增
    result2 = asyncio.run(use_case.execute(now=NOW + timedelta(seconds=3)))
    assert result2.seq == 2
    assert result2.duplicates == 2
    assert result2.ring_appended == 0
    assert len(ring.series("600000")) == 1
    assert ring.last_seq == 2
    # 落库仍按拍批量写（重复由 DB ON CONFLICT 幂等，不重复计 ring 变化）
    assert len(repo.tick_calls) == 2
    assert len(repo.book_calls) == 2


def test_quote_stale_missing_and_blank_book_are_gaps_not_zeros():
    old = NOW - timedelta(seconds=120)
    batch = QuoteStreamBatch(
        quotes={
            "600000": _quote("600000", as_of=NOW),
            "000001": _quote("000001", as_of=old),
        },
        depths={
            "600000": _depth("600000", ts=NOW),
            # 600519 五档两侧都是 0：parse_depth 会抛，这里模拟 depth 缺失
            "688002": _depth(
                "688002",
                ts=NOW,
                bids=(DepthLevel(price=Decimal(0), qty=0),),
                asks=(DepthLevel(price=Decimal(0), qty=0),),
            ),
        },
    )
    source = FakeSource(batch)
    repo = FakeRepo()
    use_case = _collector(
        source, repo, scope=FakeScope(["600000", "000001", "600519", "688002", "300750"])
    )

    result = asyncio.run(use_case.execute(now=NOW))

    frame = result.frame
    assert frame is not None
    assert set(frame.tick_map()) == {"600000"}  # 旧行情/缺失都不落 tick，不补 0
    assert set(frame.book_map()) == {"600000"}
    assert len(repo.ticks) == 1 and len(repo.books) == 1
    assert frame.ticks[0].code == "600000"
    gaps = frame.gaps
    assert any(g.code == "000001" and g.reason == GAP_QUOTE_STALE and g.detail == "quote" for g in gaps)
    assert any(g.code == "600519" and g.reason == GAP_UPSTREAM_FAILED and g.detail == "quote_missing" for g in gaps)
    assert any(g.code == "688002" and g.reason == GAP_BOOK_MISSING and g.detail == "both_empty" for g in gaps)
    assert any(g.code == "300750" and g.reason == GAP_BOOK_MISSING for g in gaps)


def test_upstream_timeout_yields_gap_frame_and_no_fake_rows():
    source = FakeSource(delay=0.2)
    repo = FakeRepo()
    ring = QuoteStreamRing()
    use_case = _collector(
        source, repo, scope=FakeScope(["600000"]), ring=ring, timeout_seconds=0.01
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True
    assert result.frame is not None
    assert result.frame.ticks == () and result.frame.books == ()
    assert [row for row in repo.ticks] == [] and [row for row in repo.books] == []
    assert any(g.reason == GAP_UPSTREAM_FAILED and g.detail == "timeout" for g in result.frame.gaps)
    assert len(ring) == 0
    assert result.seq == 1


def test_upstream_exception_yields_gap_and_frame():
    source = FakeSource(fail=RuntimeError("boom"))
    use_case = _collector(source, scope=FakeScope(["600000"]))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.frame is not None
    assert any(
        g.reason == GAP_UPSTREAM_FAILED and g.detail == "RuntimeError"
        for g in result.frame.gaps
    )


def test_db_failure_marks_gap_keeps_frame_and_next_beat_continues():
    src_ts = NOW
    batch = QuoteStreamBatch(
        quotes={"600000": _quote("600000", as_of=src_ts)},
        depths={"600000": _depth("600000", ts=src_ts)},
    )
    source = FakeSource(batch)
    repo = FakeRepo(fail_ticks=True, fail_books=True)
    ring = QuoteStreamRing()
    stats = QuoteStreamStats()
    use_case = _collector(
        source, repo, scope=FakeScope(["600000"]), ring=ring, stats=stats
    )

    first = asyncio.run(use_case.execute(now=NOW))

    assert first.ran is True and first.frame is not None
    assert first.seq == 1
    assert first.ticks == 0 and first.books == 0
    assert {g.detail for g in first.frame.gaps if g.reason == GAP_DB_WRITE_FAILED} == {
        "ticks:RuntimeError",
        "books:RuntimeError",
    }
    assert len(ring.series("600000")) == 1  # ring 不因落库失败而丢数据
    assert stats.db_failures == 2

    repo.fail_ticks = False
    repo.fail_books = False
    later = NOW + timedelta(seconds=3)
    source.batch = QuoteStreamBatch(
        quotes={"600000": _quote("600000", as_of=later)},
        depths={"600000": _depth("600000", ts=later)},
    )
    second = asyncio.run(use_case.execute(now=later))

    assert second.seq == 2
    assert second.ticks == 1 and second.books == 1
    assert len(ring.series("600000")) == 2
    assert not any(g.reason == GAP_DB_WRITE_FAILED for g in second.frame.gaps)


def test_dropped_beats_jump_seq_and_record_upstream_slow():
    source = FakeSource(
        QuoteStreamBatch(
            quotes={"600000": _quote("600000", as_of=NOW)},
            depths={"600000": _depth("600000", ts=NOW)},
        )
    )
    ring = QuoteStreamRing()
    use_case = _collector(source, scope=FakeScope(["600000"]), ring=ring)

    first = asyncio.run(use_case.execute(now=NOW, dropped_beats=2))

    assert first.seq == 3  # 跳过 2 个被丢弃的节拍槽位
    assert first.dropped_beats == 2
    assert any(g.reason == GAP_UPSTREAM_SLOW and g.detail == "dropped_beats:2" for g in first.frame.gaps)
    assert use_case.stats.dropped_beats == 2


def test_stats_accumulate_across_beats():
    batch = QuoteStreamBatch(quotes={"600000": _quote("600000")}, depths={"600000": _depth("600000")})
    use_case = _collector(FakeSource(batch), scope=FakeScope(["600000"]))

    asyncio.run(use_case.execute(now=NOW))
    asyncio.run(use_case.execute(now=NOW + timedelta(seconds=3)))

    assert use_case.stats.beats == 2
    assert use_case.stats.ticks_seen == 2 and use_case.stats.ticks_written == 2
    assert use_case.stats.books_seen == 2 and use_case.stats.books_written == 2
    assert use_case.stats.ticks_duplicates == 1  # 第二拍同 (code, as_of)


# ---------------------------------------------------------------- 不触发唤醒/事件


def test_collector_and_ring_modules_never_touch_events_or_wake():
    forbidden_names = {"PublishEvent", "publish_event", "enqueue_wake"}
    for module in (app_module, domain_module, infra_module):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.shared.events"), module.__name__
            if isinstance(node, ast.Import):
                assert all(
                    not alias.name.startswith("app.shared.events")
                    for alias in node.names
                ), module.__name__
            if isinstance(node, ast.Name):
                assert node.id not in forbidden_names, (module.__name__, node.id)
            if isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_names, (module.__name__, node.attr)
    # 端口只有取行情 / 存水位；ring 只有纯数据操作
    assert set(app_module.CollectQuoteStream.execute.__code__.co_names).isdisjoint(
        {"publish", "enqueue_wake", "PublishEvent"}
    )


# ---------------------------------------------------------------- seq 水位


class MemorySeqStore:
    def __init__(self, initial: dict[date, int] | None = None) -> None:
        self.values = dict(initial or {})
        self.loads: list[date] = []
        self.saves: list[tuple[date, int]] = []
        self.fail_load = False
        self.fail_save = False
        self.slow_load = 0.0
        self.slow_save = 0.0

    async def load(self, trade_date: date) -> int | None:
        self.loads.append(trade_date)
        if self.slow_load:
            await asyncio.sleep(self.slow_load)
        if self.fail_load:
            raise OSError("load failed")
        return self.values.get(trade_date)

    async def save(self, trade_date: date, seq: int) -> None:
        self.saves.append((trade_date, seq))
        if self.slow_save:
            await asyncio.sleep(self.slow_save)
        if self.fail_save:
            raise OSError("save failed")
        self.values[trade_date] = seq


def test_sequencer_restart_continues_from_persisted_watermark():
    store = MemorySeqStore()
    first = QuoteStreamSequencer(store)

    seq1, gaps1 = asyncio.run(first.next(DAY))
    asyncio.run(first.persist())
    seq2, gaps2 = asyncio.run(first.next(DAY))
    asyncio.run(first.persist())

    assert seq1 == 1
    assert any(g.reason == GAP_SEQ_RESET for g in gaps1)  # 进程首帧无水位的显式 gap
    assert seq2 == 2 and gaps2 == []
    assert store.values[DAY] == 2

    # 模拟进程重启：新 sequencer 从已存水位续号，不伪装从 1 开始
    restarted = QuoteStreamSequencer(store)
    seq3, gaps3 = asyncio.run(restarted.next(DAY))
    assert seq3 == 3
    assert gaps3 == []


def test_sequencer_cross_day_resets_without_reset_gap_and_uses_day_watermark():
    store = MemorySeqStore()
    seq = QuoteStreamSequencer(store)
    asyncio.run(seq.next(DAY))
    asyncio.run(seq.persist())
    next_day = date(2026, 12, 25)

    seq_next, gaps_next = asyncio.run(seq.next(next_day))
    assert seq_next == 1
    assert gaps_next == []  # 同进程跨日按设计重置，不是异常

    restarted = QuoteStreamSequencer(store)  # store 只有 DAY 的水位
    seq_restart, gaps_restart = asyncio.run(restarted.next(next_day))
    assert seq_restart == 1
    assert any(g.reason == GAP_SEQ_RESET for g in gaps_restart)

    store.values[next_day] = 7
    restarted2 = QuoteStreamSequencer(store)
    seq_7, gaps_7 = asyncio.run(restarted2.next(next_day))
    assert seq_7 == 8 and gaps_7 == []


def test_sequencer_load_and_save_failures_are_explicit_and_non_blocking():
    store = MemorySeqStore()
    store.fail_load = True
    seq = QuoteStreamSequencer(store)

    value, gaps = asyncio.run(seq.next(DAY))
    assert value == 1
    assert [g.reason for g in gaps] == [GAP_SEQ_PERSIST_FAILED]
    assert gaps[0].detail == "load:OSError"

    store.fail_save = True
    gap = asyncio.run(seq.persist())
    assert gap is not None and gap.reason == GAP_SEQ_PERSIST_FAILED
    assert gap.detail == "save:OSError"

    # 写失败不阻塞下一拍，进程内仍单调递增
    value2, gaps2 = asyncio.run(seq.next(DAY))
    assert value2 == 2 and gaps2 == []


def test_sequencer_slow_store_load_and_save_time_out_as_persist_gap():
    store = MemorySeqStore()
    store.slow_load = 1.0
    store.slow_save = 1.0
    seq = QuoteStreamSequencer(store, timeout_seconds=0.02)

    import time

    started = time.monotonic()
    value, gaps = asyncio.run(seq.next(DAY))
    assert time.monotonic() - started < 0.5
    assert value == 1
    assert [(g.reason, g.detail) for g in gaps] == [
        (GAP_SEQ_PERSIST_FAILED, "load:TimeoutError")
    ]

    started = time.monotonic()
    gap = asyncio.run(seq.persist())
    assert time.monotonic() - started < 0.5
    assert gap is not None
    assert (gap.reason, gap.detail) == (GAP_SEQ_PERSIST_FAILED, "save:TimeoutError")

    # 慢盘超时后进程内序号仍单调递增，不阻塞下一拍
    store.slow_load = 0.0
    store.slow_save = 0.0
    value2, gaps2 = asyncio.run(seq.next(DAY))
    assert value2 == 2 and gaps2 == []


def test_collector_records_seq_persist_failure_in_frame_gap():
    store = MemorySeqStore()
    store.fail_save = True
    sequencer = QuoteStreamSequencer(store)
    source = FakeSource(
        QuoteStreamBatch(
            quotes={"600000": _quote("600000")},
            depths={"600000": _depth("600000")},
        )
    )
    use_case = _collector(source, scope=FakeScope(["600000"]), sequencer=sequencer)

    result = asyncio.run(use_case.execute(now=NOW))

    assert any(g.reason == GAP_SEQ_PERSIST_FAILED for g in result.frame.gaps)
    assert use_case.stats.seq_persist_failures == 1


def test_file_seq_store_roundtrip_cross_date_and_corrupt(tmp_path: Path):
    store = FileQuoteStreamSeqStore(tmp_path / "seq.json")
    assert asyncio.run(store.load(DAY)) is None

    asyncio.run(store.save(DAY, 12))
    assert asyncio.run(store.load(DAY)) == 12
    assert asyncio.run(store.load(date(2026, 12, 25))) is None

    # 换交易日覆盖写
    asyncio.run(store.save(date(2026, 12, 25), 3))
    assert asyncio.run(store.load(DAY)) is None
    assert asyncio.run(store.load(date(2026, 12, 25))) == 3

    # 与 sequencer 组合：重启后续号
    asyncio.run(store.save(DAY, 41))
    seq = QuoteStreamSequencer(FileQuoteStreamSeqStore(tmp_path / "seq.json"))
    value, gaps = asyncio.run(seq.next(DAY))
    assert value == 42 and gaps == []

    # 损坏文件 → 抛错（由 sequencer 记 seq_persist_failed，不假装连续）
    (tmp_path / "seq.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(RuntimeError):
        asyncio.run(FileQuoteStreamSeqStore(tmp_path / "seq.json").load(DAY))

    (tmp_path / "seq.json").write_text('{"trade_date": "2026-12-24", "seq": -1}', encoding="utf-8")
    with pytest.raises(RuntimeError):
        asyncio.run(FileQuoteStreamSeqStore(tmp_path / "seq.json").load(DAY))


# ---------------------------------------------------------------- ring


def _frame(seq: int, as_of: datetime, codes: dict[str, datetime] | None = None, *, trade_date: date = DAY) -> QuoteStreamFrame:
    mapping = codes if codes is not None else {"600000": as_of}
    ticks = tuple(
        StreamTick(
            code=code,
            price=Decimal("10.50"),
            change_pct=Decimal("0.01"),
            volume=100,
            amount=Decimal(1050),
            open=None,
            high=None,
            low=None,
            prev_close=Decimal("10.40"),
            limit_up=Decimal("11.44"),
            limit_down=Decimal("9.36"),
            as_of=ts,
        )
        for code, ts in mapping.items()
    )
    return QuoteStreamFrame(
        seq=seq,
        trade_date=trade_date,
        ts=as_of,
        as_of=as_of,
        source="tencent",
        ticks=ticks,
    )


def test_ring_keeps_last_capacity_per_symbol_in_order():
    ring = QuoteStreamRing(capacity=3)
    for seq in range(1, 5):
        ring.append_frame(_frame(seq, NOW + timedelta(seconds=3 * (seq - 1))))

    series = ring.series("600000")
    assert len(series) == 3
    assert [entry.seq for entry in series] == [2, 3, 4]
    assert ring.last_seq == 4
    assert ring.series("600000", limit=2)[0].seq == 3
    assert ring.latest("600000").seq == 4
    assert [e.seq for e in ring.since("600000", 2)] == [3, 4]


def test_ring_dedups_same_code_same_as_of_and_not_other_code():
    ring = QuoteStreamRing()
    first = ring.append_frame(_frame(1, NOW, {"600000": NOW}))
    # 第二拍同一 (code, as_of)，但另一个代码是新 as_of
    second = ring.append_frame(_frame(2, NOW + timedelta(seconds=3), {"600000": NOW, "000001": NOW}))

    assert (first.appended, first.duplicates) == (1, 0)
    assert (second.appended, second.duplicates) == (1, 1)
    assert ring.size("600000") == 1 and ring.size("000001") == 1
    assert ring.duplicates == 1
    assert ring.latest("600000").seq == 1  # 重复拍不覆盖、不重复计变化
    assert ring.latest("000001").seq == 2


def test_ring_cross_day_resets_and_symbols_stay_isolated():
    ring = QuoteStreamRing()
    ring.append_frame(_frame(1, NOW, {"600000": NOW, "000001": NOW - timedelta(seconds=9)}))
    assert len(ring) == 2
    assert ring.series("600000")[0].as_of != ring.series("000001")[0].as_of  # 按代码 as_of

    next_day = date(2026, 12, 25)
    ring.append_frame(
        _frame(1, datetime(2026, 12, 25, 10, 0, tzinfo=CN_TZ), {"600000": datetime(2026, 12, 25, 10, 0, tzinfo=CN_TZ)}, trade_date=next_day)
    )
    assert ring.trade_date == next_day
    assert ring.codes == ("600000",)
    assert ring.size("000001") == 0
    assert len(ring) == 1


def test_ring_is_bounded_by_symbol_cap_and_lru():
    ring = QuoteStreamRing(capacity=2, max_symbols=2)
    codes = {"600000": NOW, "000001": NOW, "300750": NOW}
    result = ring.append_frame(_frame(1, NOW, codes))

    assert result.appended == 3
    assert ring.codes == ("000001", "300750")  # 最久未更新的 600000 被淘汰
    assert len(ring) <= ring.max_symbols * ring.capacity

    # 101 个 symbol、每只 5 拍 → 总条目 ≤ 100 * 600，不无限增长
    big = QuoteStreamRing()
    for seq in range(1, 6):
        ring_map = {f"60{i:04d}": NOW + timedelta(seconds=seq) for i in range(1, 102)}
        big.append_frame(_frame(seq, NOW + timedelta(seconds=seq), ring_map))
    assert len(big.codes) <= 100
    assert all(big.size(code) <= 600 for code in big.codes)
    assert len(big) <= 100 * 600


def test_ring_accessors_with_unknown_code():
    ring = QuoteStreamRing()
    assert ring.series("999999") == ()
    assert ring.latest("999999") is None
    assert ring.since("999999", 0) == ()
    assert ring.size("999999") == 0


def test_ring_append_encode_failure_leaves_state_unchanged():
    ring = QuoteStreamRing(capacity=5)
    ring.append_frame(_frame(1, NOW, {"600000": NOW}))
    before_bytes = ring.payload_bytes()
    before_codes = ring.codes

    bad_tick = StreamTick(
        code="000001",
        price=Decimal("1e30"),  # 超出 int64 缩放范围，_encode_decimal 抛 ValueError
        change_pct=Decimal("0.01"),
        volume=100,
        amount=Decimal(100),
        open=None,
        high=None,
        low=None,
        prev_close=Decimal(10),
        limit_up=Decimal(11),
        limit_down=Decimal(9),
        as_of=NOW + timedelta(seconds=3),
        source="new-source",
    )
    good_tick = replace(bad_tick, code="600000", price=Decimal("10.50"), source="tencent")
    bad_frame = QuoteStreamFrame(
        seq=2,
        trade_date=DAY,
        ts=NOW + timedelta(seconds=3),
        as_of=NOW + timedelta(seconds=3),
        source="tencent",
        ticks=(good_tick, bad_tick),  # 第一只已预编码，第二只失败 → 全部不提交
    )

    with pytest.raises(ValueError):
        ring.append_frame(bad_frame)

    assert ring.last_seq == 1
    assert ring.trade_date == DAY
    assert ring.codes == before_codes == ("600000",)
    assert ring.size("600000") == 1 and ring.size("000001") == 0
    assert ring.payload_bytes() == before_bytes
    assert [e.seq for e in ring.series("600000")] == [1]
    assert ring.duplicates == 0

    # 跨日失败也不清空当日 ring / 不推进 trade_date
    next_day = date(2026, 12, 25)
    cross_day_bad = QuoteStreamFrame(
        seq=9,
        trade_date=next_day,
        ts=NOW + timedelta(days=1),
        as_of=NOW + timedelta(days=1),
        source="tencent",
        ticks=(replace(bad_tick, as_of=NOW + timedelta(days=1)),),
    )
    with pytest.raises(ValueError):
        ring.append_frame(cross_day_bad)
    assert ring.trade_date == DAY
    assert ring.codes == ("600000",) and ring.last_seq == 1
    assert ring.size("600000") == 1


def test_collector_catches_ring_append_failure_and_records_gap():
    class _BrokenRing(QuoteStreamRing):
        def append_frame(self, frame):  # type: ignore[override]
            raise ValueError("encode failed")

    ring = _BrokenRing()
    repo = FakeRepo()
    source = FakeSource(
        QuoteStreamBatch(
            quotes={"600000": _quote("600000")},
            depths={"600000": _depth("600000")},
        )
    )
    use_case = _collector(source, repo, scope=FakeScope(["600000"]), ring=ring)

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True and result.frame is not None
    assert result.ring_appended == 0 and result.duplicates == 0
    assert result.frame.gaps[-1].reason == GAP_RING_APPEND_FAILED
    assert result.frame.gaps[-1].detail == "ValueError"
    assert len(repo.ticks) == 1 and len(repo.books) == 1  # 落库不受 ring 失败影响
    assert use_case.stats.beats == 1


def test_frame_payload_contains_required_fields():
    frame = _frame(7, NOW)
    payload = frame.to_payload()
    assert payload["seq"] == 7
    assert payload["trade_date"] == "2026-12-24"
    assert payload["ts"] == NOW.isoformat()
    assert payload["as_of"] == NOW.isoformat()
    assert payload["source"] == "tencent"
    assert payload["ticks"][0]["code"] == "600000"
    assert payload["ticks"][0]["as_of"] == NOW.isoformat()
    assert "gaps" in payload and "books" in payload


def test_stream_result_payload_lists_gaps_and_counts():
    result = StreamResult(
        ran=True,
        skipped=None,
        seq=1,
        codes=2,
        ticks=1,
        books=1,
        gaps=(StreamGap("600000", GAP_BOOK_MISSING, "both_empty"),),
        as_of=NOW,
        duplicates=0,
        ring_appended=1,
        dropped_beats=0,
    )
    payload = result.to_payload()
    assert payload["ran"] is True
    assert payload["gaps"] == [
        {"code": "600000", "reason": GAP_BOOK_MISSING, "detail": "both_empty"}
    ]


# ---------------------------------------------------------------- runner 节拍


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


def test_runner_fixed_interval_no_accumulation():
    clock = _FakeClock()
    calls: list[tuple[float, int]] = []

    async def beat(*, dropped_beats: int = 0):
        calls.append((clock.now, dropped_beats))

    runner = QuoteStreamRunner(beat, interval_seconds=3.0, clock=clock, sleep=clock.sleep)
    asyncio.run(runner.run(max_beats=4))

    assert calls == [(0.0, 0), (3.0, 0), (6.0, 0), (9.0, 0)]
    assert runner.dropped_total == 0


def test_runner_slow_beat_drops_missed_slots_without_stacking():
    clock = _FakeClock()
    calls: list[tuple[float, int]] = []

    async def beat(*, dropped_beats: int = 0):
        calls.append((clock.now, dropped_beats))
        if len(calls) == 1:
            clock.now += 4.0  # 第一拍耗时 4s > 3s 节拍

    runner = QuoteStreamRunner(beat, interval_seconds=3.0, clock=clock, sleep=clock.sleep)
    asyncio.run(runner.run(max_beats=3))

    # 第 1 拍 0s 开始、4s 结束；3s 槽位已错过（丢 1 拍），直接等 6s 槽位
    assert calls == [(0.0, 0), (6.0, 1), (9.0, 0)]
    assert runner.dropped_total == 1
    # 不发生并发叠加：下一次调用总在上一拍返回之后
    assert all(calls[i][0] < calls[i + 1][0] for i in range(len(calls) - 1))


def test_runner_continues_after_beat_exception():
    clock = _FakeClock()
    calls: list[float] = []

    async def beat(*, dropped_beats: int = 0):
        calls.append(clock.now)
        if len(calls) == 1:
            raise RuntimeError("one beat exploded")

    runner = QuoteStreamRunner(beat, interval_seconds=3.0, clock=clock, sleep=clock.sleep)
    asyncio.run(runner.run(max_beats=2))

    assert calls == [0.0, 3.0]


def test_runner_start_and_stop_cancels_task():
    clock = _FakeClock()
    calls: list[float] = []

    async def beat(*, dropped_beats: int = 0):
        calls.append(clock.now)

    async def scenario():
        runner = QuoteStreamRunner(beat, interval_seconds=3.0, clock=clock, sleep=clock.sleep)
        runner.start()
        await asyncio.sleep(0)
        await runner.stop()
        assert runner.running is False
        return runner

    runner = asyncio.run(scenario())
    assert calls == [0.0]
    asyncio.run(runner.stop())  # 幂等


# ---------------------------------------------------------------- review 回归


class _FakeRaw:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict, str]] = []

    async def save(self, source, endpoint, *, request=None, payload, status=None):
        self.calls.append((source, endpoint, dict(request or {}), payload))
        return Path("memory")


def test_registry_injects_stream_timeout_and_raw_switch():
    settings = Settings(
        _env_file=None,
        quote_stream_timeout_seconds=5.0,
        quote_stream_raw_enabled=True,
    )
    raw = _FakeRaw()
    client = _Client(lambda url, timeout: _Resp(_line("600000")))
    ctx = SourceContext(client=client, settings=settings, raw_store=raw)  # type: ignore[arg-type]
    adapter = build("tencent", ctx)
    assert isinstance(adapter, TencentAdapter)
    assert adapter._stream_timeout == 5.0  # type: ignore[attr-defined]

    batch = asyncio.run(adapter.get_quote_stream(["600000"]))

    assert "600000" in batch.quotes
    assert client.calls[0][1] == 5.0  # HTTP 请求真的用配置值，不只是外层 wait_for
    assert len(raw.calls) == 1 and raw.calls[0][0] == "tencent"
    assert raw.calls[0][2] == {"symbol": "sh600000"}


def test_stream_default_does_not_write_raw_but_snapshot_depths_still_does():
    raw = _FakeRaw()
    line = _line("600000", ts="20261224100000")
    adapter = _adapter(lambda url, timeout: _Resp(line), raw_store=raw)  # type: ignore[arg-type]

    asyncio.run(adapter.get_quote_stream(["600000"]))
    assert raw.calls == []  # 3 秒流默认不逐拍追加 raw

    depths = asyncio.run(adapter.get_depths(["600000"]))
    assert "600000" in depths
    assert len(raw.calls) == 1 and raw.calls[0][1] == "depth"


class _AsyncUrlClient:
    """按 URL 里的 symbols 决定行为的异步 fake 腾讯 client。"""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, float | None]] = []

    async def get(self, url, headers=None, timeout=None):
        self.calls.append((url, timeout))
        return await self.handler(url)


def _codes(n: int) -> list[str]:
    return [f"60{i:04d}" for i in range(1, n + 1)]


def _url_codes(url: str) -> list[str]:
    raw = url.split("q=", 1)[1]
    return [symbol[2:] for symbol in raw.split(",") if symbol]


def test_collector_second_chunk_timeout_keeps_first_chunk_through_real_adapter():
    codes = _codes(60)

    async def handler(url: str):
        chunk = _url_codes(url)
        if chunk and chunk[0] == "600051":
            await asyncio.sleep(1.0)  # 第二块超时
        return _Resp("".join(_line(code, ts="20261224100000") for code in chunk))

    client = _AsyncUrlClient(handler)
    adapter = TencentAdapter(client, stream_timeout=1.0)  # type: ignore[arg-type]
    stats = QuoteStreamStats()
    use_case = _collector(
        adapter,  # type: ignore[arg-type]
        scope=FakeScope(codes),
        max_symbols=60,
        timeout_seconds=0.05,
        stats=stats,
    )

    import time

    started = time.monotonic()
    result = asyncio.run(use_case.execute(now=NOW))
    assert time.monotonic() - started < 0.5
    assert result.ran is True and result.frame is not None
    assert {t.code for t in result.frame.ticks} == set(codes[:50])
    assert {b.code for b in result.frame.books} == set(codes[:50])
    assert len(client.calls) == 2
    timeout_gaps = [
        g for g in result.frame.gaps if g.reason == GAP_UPSTREAM_FAILED and "timeout" in (g.detail or "")
    ]
    assert [g.detail for g in timeout_gaps] == ["timeout:chunk:51..60"]
    assert stats.upstream_failures == 1


def test_collector_first_chunk_timeout_keeps_second_chunk_through_real_adapter():
    codes = _codes(60)

    async def handler(url: str):
        chunk = _url_codes(url)
        if chunk and chunk[0] == "600001":
            await asyncio.sleep(1.0)  # 第一块超时
        return _Resp("".join(_line(code, ts="20261224100000") for code in chunk))

    client = _AsyncUrlClient(handler)
    adapter = TencentAdapter(client, stream_timeout=1.0)  # type: ignore[arg-type]
    stats = QuoteStreamStats()
    use_case = _collector(
        adapter,  # type: ignore[arg-type]
        scope=FakeScope(codes),
        max_symbols=60,
        timeout_seconds=0.05,
        stats=stats,
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.frame is not None
    assert {t.code for t in result.frame.ticks} == set(codes[50:])
    assert {b.code for b in result.frame.books} == set(codes[50:])
    timeout_gaps = [
        g for g in result.frame.gaps if g.reason == GAP_UPSTREAM_FAILED and "timeout" in (g.detail or "")
    ]
    assert [g.detail for g in timeout_gaps] == ["timeout:chunk:1..50"]
    assert stats.upstream_failures == 1


def test_collector_two_chunks_same_failure_keep_two_distinct_timeout_gaps():
    codes = _codes(100)
    source = FakeSource(fail=TimeoutError())
    stats = QuoteStreamStats()
    use_case = _collector(
        source,
        scope=FakeScope(codes),
        max_symbols=100,
        timeout_seconds=0.05,
        stats=stats,
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.frame is not None
    timeout_gaps = [
        g
        for g in result.frame.gaps
        if g.reason == GAP_UPSTREAM_FAILED and "timeout" in (g.detail or "")
    ]
    assert [g.detail for g in timeout_gaps] == [
        "timeout:chunk:1..50",
        "timeout:chunk:51..100",
    ]
    assert stats.upstream_failures == 2


def test_collector_two_chunks_same_adapter_network_failure_keep_two_gaps():
    codes = _codes(100)

    async def handler(url: str):
        raise httpx.ConnectError("network down")

    client = _AsyncUrlClient(handler)
    adapter = TencentAdapter(client, stream_timeout=1.0)  # type: ignore[arg-type]
    stats = QuoteStreamStats()
    use_case = _collector(
        adapter,  # type: ignore[arg-type]
        scope=FakeScope(codes),
        max_symbols=100,
        timeout_seconds=0.5,
        stats=stats,
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.frame is not None
    network_gaps = [
        g
        for g in result.frame.gaps
        if g.reason == GAP_UPSTREAM_FAILED and "network" in (g.detail or "")
    ]
    assert len(network_gaps) == 2
    assert len({g.detail for g in network_gaps}) == 2
    assert all("chunk:1..50" in (g.detail or "") or "chunk:51..100" in (g.detail or "") for g in network_gaps)
    assert stats.upstream_failures == 2


def test_slow_scope_times_out_within_budget_and_records_gap():
    import time

    source = FakeSource()
    scope = FakeScope(["600000"], delay=1.0)
    use_case = _collector(
        source, scope=scope, scope_timeout_seconds=0.03, timeout_seconds=0.03
    )
    started = time.monotonic()
    result = asyncio.run(use_case.execute(now=NOW))
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert result.ran is False
    assert result.skipped == "scope_unavailable"
    assert any(
        g.reason == "target_failed" and g.detail == "timeout" for g in result.gaps
    )
    assert source.calls == []


def test_slow_db_write_times_out_without_blocking_beat_or_other_table():
    import time

    ts = NOW - timedelta(seconds=2)
    batch = QuoteStreamBatch(
        quotes={"600000": _quote("600000", as_of=ts)},
        depths={"600000": _depth("600000", ts=ts)},
    )
    source = FakeSource(batch)
    repo = FakeRepo(delay_ticks=1.0)
    stats = QuoteStreamStats()
    ring = QuoteStreamRing()
    use_case = _collector(
        source,
        repo,
        scope=FakeScope(["600000"]),
        ring=ring,
        stats=stats,
        db_timeout_seconds=0.03,
    )
    started = time.monotonic()
    result = asyncio.run(use_case.execute(now=NOW))
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert result.ran is True and result.frame is not None
    assert result.ticks == 0 and result.books == 1
    assert stats.ticks_written == 0 and stats.books_written == 1
    assert stats.db_failures == 1
    assert [g.detail for g in result.frame.gaps if g.reason == GAP_DB_WRITE_FAILED] == [
        "ticks:TimeoutError"
    ]
    assert len(ring.series("600000")) == 1  # ring 仍保留观测

    # 下一拍写入恢复正常，慢库不拖垮后续拍
    repo.delay_ticks = 0.0
    later = NOW + timedelta(seconds=3)
    source.batch = QuoteStreamBatch(
        quotes={"600000": _quote("600000", as_of=ts + timedelta(seconds=3))},
        depths={"600000": _depth("600000", ts=ts + timedelta(seconds=3))},
    )
    second = asyncio.run(use_case.execute(now=later))
    assert second.ticks == 1 and second.books == 1


def test_slow_calendar_degrades_with_gap_and_does_not_block():
    import time

    class _SlowCalendar:
        async def get_calendar(self):
            await asyncio.sleep(1.0)
            raise AssertionError("unreachable")

    ts = NOW - timedelta(seconds=2)
    source = FakeSource(
        QuoteStreamBatch(
            quotes={"600000": _quote("600000", as_of=ts)},
            depths={"600000": _depth("600000", ts=ts)},
        )
    )
    use_case = _collector(
        source,
        scope=FakeScope(["600000"]),
        calendar=_SlowCalendar(),
        scope_timeout_seconds=0.03,
    )
    started = time.monotonic()
    result = asyncio.run(use_case.execute(now=NOW))
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert result.ran is True and result.frame is not None
    assert any(
        g.reason == "calendar_unavailable" and g.detail == "TimeoutError"
        for g in result.frame.gaps
    )
    assert result.ticks == 1


def test_ring_roundtrips_all_stream_fields_and_compact_payload_size():
    as_of_tick = NOW - timedelta(seconds=2)
    as_of_book = NOW - timedelta(seconds=5)
    tick = StreamTick(
        code="688002",
        price=Decimal("113.50"),
        change_pct=None,
        volume=30630174,
        amount=Decimal("3432123456.78"),
        open=None,
        high=Decimal("114.00"),
        low=Decimal("111.00"),
        prev_close=Decimal("111.60"),
        limit_up=Decimal("133.92"),
        limit_down=Decimal("89.28"),
        as_of=as_of_tick,
        source="tencent",
    )
    book = StreamBook(
        code="688002",
        bids=(DepthLevel(price=Decimal("113.49"), qty=2900),),
        asks=(DepthLevel(price=Decimal("113.51"), qty=3100),),
        as_of=as_of_book,
        source="tencent-alt",
    )
    frame = QuoteStreamFrame(
        seq=1,
        trade_date=DAY,
        ts=NOW,
        as_of=as_of_tick,
        source="tencent",
        ticks=(tick,),
        books=(book,),
    )
    ring = QuoteStreamRing(capacity=600)
    appended = ring.append_frame(frame)
    assert appended.appended == 1 and appended.duplicates == 0

    [entry] = ring.series("688002")
    assert entry.seq == 1 and entry.trade_date == DAY and entry.ts == NOW
    assert entry.as_of == as_of_tick
    assert entry.tick == tick
    assert entry.book == book
    assert ring.payload_bytes() == domain_module._ENTRY_HEADER.size + (
        domain_module._TICK_BODY.size
        + domain_module._BOOK_HEADER.size
        + 2 * domain_module._LEVEL.size
    )

    # 容量可配且受上限约束
    meta = Settings.model_fields["quote_stream_ring_capacity"].metadata
    assert any(getattr(item, "le", None) == 600 for item in meta)
    with pytest.raises(ValueError):
        Settings(_env_file=None, quote_stream_ring_capacity=601)


def test_ring_memory_600_beats_x_50_symbols_within_12_mib_budget():
    codes = _codes(50)
    ring = QuoteStreamRing(capacity=600)
    bids = tuple(
        DepthLevel(price=Decimal("10.49") - Decimal(i) / 100, qty=10000 + i)
        for i in range(5)
    )
    asks = tuple(
        DepthLevel(price=Decimal("10.50") + Decimal(i) / 100, qty=20000 + i)
        for i in range(5)
    )
    tracemalloc.start()
    try:
        for seq in range(1, 601):
            as_of = NOW + timedelta(seconds=seq)
            ticks = tuple(
                StreamTick(
                    code=code,
                    price=Decimal("10.50"),
                    change_pct=Decimal("0.0096"),
                    volume=10000,
                    amount=Decimal("105000.00"),
                    open=Decimal("10.45"),
                    high=Decimal("10.60"),
                    low=Decimal("10.30"),
                    prev_close=Decimal("10.40"),
                    limit_up=Decimal("11.44"),
                    limit_down=Decimal("9.36"),
                    as_of=as_of,
                )
                for code in codes
            )
            books = tuple(
                StreamBook(code=code, bids=bids, asks=asks, as_of=as_of)
                for code in codes
            )
            ring.append_frame(
                QuoteStreamFrame(
                    seq=seq,
                    trade_date=DAY,
                    ts=NOW,
                    as_of=as_of,
                    source="tencent",
                    ticks=ticks,
                    books=books,
                )
            )
        current, _peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert sum(ring.size(code) for code in codes) == 50 * 600
    assert ring.payload_bytes() == 50 * 600 * 286
    assert current < 12 * 1024 * 1024
