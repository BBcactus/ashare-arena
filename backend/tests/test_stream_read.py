"""M2 行情流摘要 + stream_read 单测（item 630）。

不连库、不联网：直接构造 M1b `QuoteStreamRing`，时钟/范围/日历/特征适配器注入。
覆盖：ring 帧元数据、摘要上限/阈值/状态、缺数不补 0、stream_read 参数校验/
降采样/raw 短窗/agent 权限/seq/stale gap、未来 item 633 特征适配器接口。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.core.config import Settings
from app.marketdata.application.read_quote_stream import (
    BuildWakeStreamSummary,
    ReadQuoteStream,
)
from app.marketdata.domain.models import DepthLevel
from app.marketdata.domain.quote_stream import (
    QuoteStreamFrame,
    QuoteStreamRing,
    StreamBook,
    StreamTick,
)
from app.marketdata.domain.quote_stream_view import (
    STREAM_READ_MAX_CODES,
    STREAM_READ_MAX_POINTS_PER_CODE,
    STREAM_READ_RAW_MAX_POINTS_PER_CODE,
    STREAM_SUMMARY_MAX_CHARS,
    StreamSummaryConfig,
    build_stream_code_view,
    build_stream_summary,
    choose_sample_seconds,
)
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 12, 24, 10, 0, 15, tzinfo=CN_TZ)  # 周四上午连续竞价
DAY = date(2026, 12, 24)
AGENT = UUID("11111111-1111-1111-1111-111111111111")


def _tick(
    code: str,
    *,
    price: Decimal,
    ts: datetime,
    volume: int = 100_000,
    amount: Decimal | None = None,
    change_pct: Decimal = Decimal("0.0200"),
) -> StreamTick:
    return StreamTick(
        code=code,
        price=price,
        change_pct=change_pct,
        volume=volume,
        amount=amount if amount is not None else (price * volume).quantize(Decimal("0.01")),
        open=price,
        high=price,
        low=price,
        prev_close=Decimal("9.80"),
        limit_up=Decimal("10.78"),
        limit_down=Decimal("8.82"),
        as_of=ts,
        source="tencent",
    )


def _book(code: str, ts: datetime, *, bid_qty: int = 1000, ask_qty: int = 200) -> StreamBook:
    return StreamBook(
        code=code,
        bids=(DepthLevel(price=Decimal("9.99"), qty=bid_qty),),
        asks=(DepthLevel(price=Decimal("10.01"), qty=ask_qty),),
        as_of=ts,
        source="tencent",
    )


def _frame(
    seq: int,
    ts: datetime,
    *,
    codes: tuple[str, ...] = ("600000",),
    price: Decimal = Decimal("10.00"),
    gap_codes: tuple[str, ...] = (),
) -> QuoteStreamFrame:
    ticks: list[StreamTick] = []
    books: list[StreamBook] = []
    for idx, code in enumerate(codes):
        px = price + Decimal(idx) / Decimal(100)
        ticks.append(_tick(code, price=px, ts=ts, volume=100_000 + seq * 1_000))
        books.append(_book(code, ts, bid_qty=1000 + seq * 10, ask_qty=200 + idx * 10))
    for code in gap_codes:
        ticks.append(_tick(code, price=Decimal("10.00"), ts=ts))
        # 没有 book → collector 会给 book_missing；这里直接用 frame gap 模拟
    return QuoteStreamFrame(
        seq=seq,
        trade_date=DAY,
        ts=ts,
        as_of=ts,
        source="tencent",
        ticks=tuple(ticks),
        books=tuple(books),
    )


def _ring(
    codes: tuple[str, ...] = ("600000", "000001"),
    *,
    count: int = 10,
    end: datetime = NOW,
    step: int = 3,
    capacity: int = 600,
    seq_start: int = 1,
) -> QuoteStreamRing:
    ring = QuoteStreamRing(capacity=capacity, max_symbols=100)
    for i in range(count):
        ts = end - timedelta(seconds=(count - 1 - i) * step)
        ring.append_frame(
            _frame(
                seq_start + i,
                ts,
                codes=codes,
                price=Decimal("10.00") + Decimal("0.01") * i,
            )
        )
    return ring


class _Focus:
    def __init__(self, mapping: dict[UUID, list[str]] | None = None, error: Exception | None = None):
        self.mapping = mapping or {}
        self.error = error
        self.calls: list[tuple[UUID, datetime]] = []

    async def focus_codes(self, agent_id: UUID, now: datetime) -> list[str]:
        self.calls.append((agent_id, now))
        if self.error is not None:
            raise self.error
        return list(self.mapping.get(agent_id, []))


def _read(ring: QuoteStreamRing | None, **kwargs) -> ReadQuoteStream:
    defaults = {
        "clock": lambda: NOW,
        "stale_after_seconds": 15.0,
    }
    defaults.update(kwargs)
    return ReadQuoteStream(ring, **defaults)


# ---------------------------------------------------------------- ring 元数据


def test_ring_records_frame_meta_and_resets_on_new_day() -> None:
    ring = _ring(count=3)
    assert ring.last_seq == 3
    meta = ring.last_frame
    assert meta is not None
    assert (meta.seq, meta.source, meta.codes) == (3, "tencent", ("600000", "000001"))
    assert len(ring.frames) == 3
    start = NOW - timedelta(seconds=3)
    between = ring.frames_between(start, NOW)
    assert [item.seq for item in between] == [2, 3]
    # 帧元数据不改变 ring 的紧凑载荷口径（仍只算拍字节）
    assert ring.payload_bytes() > 0
    assert ring.payload_bytes() == 948

    next_day = datetime(2026, 12, 25, 9, 30, 3, tzinfo=CN_TZ)
    ring.append_frame(
        _frame(1, next_day, codes=("600000",)).__class__(
            seq=1,
            trade_date=date(2026, 12, 25),
            ts=next_day,
            as_of=next_day,
            source="tencent",
            ticks=_frame(1, next_day).ticks,
            books=_frame(1, next_day).books,
        )
    )
    assert ring.last_seq == 1
    assert [item.seq for item in ring.frames] == [1]
    assert len(ring) == 1


# ---------------------------------------------------------------- 摘要上限/阈值


def test_summary_default_is_bounded_and_actionable() -> None:
    ring = _ring(codes=tuple(f"60000{i}" for i in range(8)), count=10)
    summary = build_stream_summary(
        ring,
        now=NOW,
        focus_codes=[f"60000{i}" for i in range(8)],
        in_trading_session=True,
    )
    assert summary["status"] == "ok"
    assert summary["focus_symbols"] == 8
    assert summary["shown_symbols"] == 5
    assert len(summary["hidden_symbols"]) == 3
    text = "\n".join(summary["lines"])
    assert len(text) <= STREAM_SUMMARY_MAX_CHARS == 800
    assert "来源 tencent" in text
    assert "as_of 10:00:15" in text
    assert "stream_read" in text
    assert "另有 3 只重点未展示" in text
    # 异动阈值默认 0.5%：窗口内价格连续抬升 → 应标出
    assert any(symbol["alerts"] for symbol in summary["symbols"])


def test_summary_config_drives_max_chars_symbols_and_thresholds() -> None:
    ring = _ring(codes=tuple(f"60000{i}" for i in range(8)), count=10)
    focus = [f"60000{i}" for i in range(8)]
    tight = StreamSummaryConfig(max_chars=240, max_symbols=2)
    summary = build_stream_summary(
        ring, now=NOW, focus_codes=focus, in_trading_session=True, config=tight
    )
    assert summary["shown_symbols"] == 2
    assert len(summary["hidden_symbols"]) == 6
    assert len("\n".join(summary["lines"])) <= 240
    assert any("已截断" in line for line in summary["lines"])

    lax = StreamSummaryConfig(change_pct=Decimal("1.0"), book_imbalance=Decimal("1.0"))
    quiet = build_stream_summary(
        ring, now=NOW, focus_codes=focus, in_trading_session=True, config=lax
    )
    assert all(symbol["alerts"] == [] for symbol in quiet["symbols"])
    assert "异动" not in "\n".join(quiet["lines"])


def test_summary_missing_symbol_is_marked_not_zeroed() -> None:
    ring = _ring(codes=("600000",), count=4)
    summary = build_stream_summary(
        ring, now=NOW, focus_codes=["600000", "000001"], in_trading_session=True
    )
    assert summary["status"] == "ok"
    missing = next(symbol for symbol in summary["symbols"] if symbol["code"] == "000001")
    assert missing["price"] is None
    assert missing["freshness"]["status"] == "missing"
    assert "no_data:000001" in missing["gaps"]
    text = "\n".join(summary["lines"])
    assert "000001 缺数据（窗口内无拍；非 0）" in text


@pytest.mark.parametrize(
    ("kwargs", "status", "needle"),
    [
        ({"enabled": False}, "disabled", "未启用"),
        ({"ring": "empty"}, "no_data", "无数据"),
        ({"in_trading_session": False}, "outside_trading", "非连续竞价"),
        ({"focus_codes": []}, "no_focus", "无重点"),
        ({"scope_error": "scope_unavailable:DBError"}, "scope_unavailable", "重点标的范围暂不可用"),
    ],
)
def test_summary_explicit_states_and_empty_reasons(
    kwargs: dict, status: str, needle: str
) -> None:
    ring = _ring(codes=("600000",), count=2) if kwargs.get("ring") == "empty" else _ring(
        codes=("600000",), count=4
    )
    kwargs.setdefault("focus_codes", ["600000"])
    kwargs.setdefault("in_trading_session", True)
    kwargs.setdefault("enabled", True)
    ring_arg = None if kwargs.pop("ring", None) == "empty" else ring
    summary = build_stream_summary(ring_arg, now=NOW, **kwargs)
    assert summary["status"] == status
    assert needle in summary["reason"] or needle in "\n".join(summary["lines"])
    assert len("\n".join(summary["lines"])) <= summary["max_chars"]
    if status in ("disabled", "no_data", "scope_unavailable"):
        assert summary["gaps"]


def test_summary_stale_and_gap_are_explicit() -> None:
    ring = _ring(codes=("600000", "000001"), count=4, end=NOW - timedelta(seconds=30))
    ring.append_frame(_frame(5, NOW - timedelta(seconds=20), codes=("600000",)))
    summary = build_stream_summary(
        ring, now=NOW, focus_codes=["600000", "000001"], in_trading_session=True
    )
    text = "\n".join(summary["lines"])
    assert summary["freshness"]["status"] == "stale"
    assert "陈旧" in text
    assert "缺口" in text
    assert any(gap.startswith("stale:") for gap in summary["gaps"])


# ---------------------------------------------------------------- 唤醒摘要装配


@pytest.mark.asyncio
async def test_build_wake_summary_disabled_and_enabled_paths() -> None:
    ring = _ring(codes=("600000",), count=4)
    focus = _Focus({AGENT: ["600000"]})

    disabled = await BuildWakeStreamSummary(
        ring=None, enabled=False, focus_scope=focus, clock=lambda: NOW
    ).execute(agent_id=AGENT)
    assert disabled["status"] == "disabled"
    assert "未启用" in "\n".join(disabled["lines"])
    assert "symbol_views" not in disabled
    assert focus.calls == []

    ok = await BuildWakeStreamSummary(
        ring=ring, enabled=True, focus_scope=focus, clock=lambda: NOW
    ).execute(agent_id=AGENT)
    assert ok["status"] == "ok"
    assert ok["shown_symbols"] == 1
    assert len("\n".join(ok["lines"])) <= 800
    assert focus.calls and focus.calls[0][0] == AGENT


@pytest.mark.asyncio
async def test_build_wake_summary_calendar_failure_falls_back_with_gap() -> None:
    class _BadCalendar:
        async def get_calendar(self):
            raise RuntimeError("calendar db down")

    ring = _ring(codes=("600000",), count=4)
    summary = await BuildWakeStreamSummary(
        ring=ring,
        enabled=True,
        focus_scope=_Focus({AGENT: ["600000"]}),
        calendar=_BadCalendar(),
        clock=lambda: NOW,
    ).execute(agent_id=AGENT)
    assert summary["status"] == "ok"
    assert "calendar_unavailable:RuntimeError" in summary["gaps"]
    assert "calendar_unavailable" in "\n".join(summary["lines"])


@pytest.mark.asyncio
async def test_build_wake_summary_scope_failure_is_not_raising() -> None:
    ring = _ring(codes=("600000",), count=4)
    summary = await BuildWakeStreamSummary(
        ring=ring,
        enabled=True,
        focus_scope=_Focus(error=RuntimeError("boom")),
        clock=lambda: NOW,
    ).execute(agent_id=AGENT)
    assert summary["status"] == "scope_unavailable"
    assert "scope_unavailable:RuntimeError" in summary["reason"]


# ---------------------------------------------------------------- stream_read


@pytest.mark.asyncio
async def test_stream_read_market_entry_and_codes_view() -> None:
    ring = _ring(count=10)
    result = await _read(ring).execute(scope="market", window_seconds=30)
    assert result.ok
    fact = result.to_dict()["fact"]
    assert fact["scope"] == "market"
    assert fact["series"] == []
    # 全局入口只回聚合计数，不列任何 agent/标的明文代码
    assert fact["market"]["ring"]["symbols"] == 2
    assert "codes" not in fact["market"]["ring"]
    assert fact["freshness"]["status"] == "fresh"
    assert fact["seq"]["ring_last"] == 10
    assert fact["window_start"] < fact["window_end"]
    assert fact["view_version"].startswith("quote_stream_view")

    codes = await _read(ring).execute(codes="600000,000001", window_seconds=30)
    assert codes.ok
    cf = codes.to_dict()["fact"]
    assert cf["scope"] == "codes"
    assert [item["code"] for item in cf["series"]] == ["600000", "000001"]
    first = cf["series"][0]
    assert first["source"] == "tencent"
    assert first["as_of"] is not None
    assert len(first["points"]) <= STREAM_READ_MAX_POINTS_PER_CODE
    assert first["features"]["price"] is not None
    assert first["features"]["window_return"] is not None
    assert first["features"]["book_imbalance"] is not None
    assert first["seq"]["missing_frames"] == 0


@pytest.mark.asyncio
async def test_stream_read_downsamples_long_window_and_honors_fields() -> None:
    ring = _ring(codes=("600000",), count=120, step=3)
    result = await _read(ring).execute(
        codes="600000", window_seconds=360, fields="tick"
    )
    assert result.ok
    fact = result.to_dict()["fact"]
    assert fact["sample_seconds"] == 60
    assert fact["downsampled_reason"] == "long_window"
    first = fact["series"][0]
    assert first["sample_seconds"] == 60
    assert len(first["points"]) <= 10
    assert all("book" not in point for point in first["points"])
    assert any(gap.startswith("downsampled:") for gap in fact["gaps"])
    assert any(gap.startswith("downsampled:") for gap in first["gaps"])

    assert choose_sample_seconds(
        window_seconds=30, code_count=1, requested=None, raw=True
    ) == (None, None)
    assert choose_sample_seconds(
        window_seconds=180, code_count=1, requested=None, raw=False
    ) == (3, None)
    assert choose_sample_seconds(
        window_seconds=360, code_count=1, requested=None, raw=False
    ) == (60, "long_window")
    effective, reason = choose_sample_seconds(
        window_seconds=1800, code_count=20, requested=3, raw=False
    )
    assert reason == "total_point_budget"
    assert effective > 3 and effective % 3 == 0


@pytest.mark.asyncio
async def test_stream_read_raw_short_window_is_strictly_capped() -> None:
    ring = _ring(codes=("600000", "000001"), count=20)
    result = await _read(ring).execute(
        codes="600000,000001", window_seconds=30, raw=True
    )
    assert result.ok
    fact = result.to_dict()["fact"]
    assert fact["raw"] is True
    assert fact["sample_seconds"] is None
    for series in fact["series"]:
        assert len(series["points"]) == STREAM_READ_RAW_MAX_POINTS_PER_CODE
        assert all("seq" in point and "as_of" in point for point in series["points"])
        assert any(
            gap.startswith("truncated:raw_points:dropped=") for gap in series["gaps"]
        )
    assert any(gap.startswith("truncated:raw_points:") for gap in fact["gaps"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"scope": "market", "window_seconds": 29}, "invalid_argument.window_seconds"),
        ({"scope": "market", "window_seconds": 1801}, "invalid_argument.window_seconds"),
        ({"codes": "600000", "raw": True, "window_seconds": 60}, "raw_window_too_large"),
        ({"codes": "600000", "raw": True, "sample_seconds": 3}, "raw_sample_conflict"),
        ({"codes": "600000", "sample_seconds": 2}, "sample_seconds"),
        ({"scope": "bogus"}, "invalid_argument.scope"),
        ({"codes": "600000", "scope": "market"}, "conflicting_argument"),
        ({"scope": "codes"}, "missing_argument"),
        ({"codes": "600000,not-a-code"}, "malformed_codes"),
        ({"codes": ",".join(f"{600000 + i}" for i in range(21))}, "too_many_codes"),
        (
            {"codes": "600000,000001,600002,600003", "raw": True, "window_seconds": 30},
            "raw_codes_too_many",
        ),
        ({"codes": "600000", "fields": "tick,level2"}, "unknown_field"),
        ({"scope": "agent"}, "agent_required"),
        ({"scope": "market", "raw": True, "window_seconds": 30}, "raw_market_unsupported"),
    ],
)
async def test_stream_read_validation_errors(kwargs: dict, code: str) -> None:
    ring = _ring(count=4)
    result = await _read(ring).execute(**kwargs)
    assert not result.ok
    assert code in result.gap
    assert result.fact is None


@pytest.mark.asyncio
async def test_stream_read_disabled_and_no_data_and_stale_seq_gap() -> None:
    disabled = await _read(None, enabled=False).execute(scope="market")
    assert not disabled.ok
    assert "quote_stream.disabled" in disabled.gap

    ring = QuoteStreamRing()
    empty = await _read(ring).execute(scope="market", window_seconds=30)
    assert empty.ok
    assert {"ring_empty", "no_data"} <= set(empty.to_dict()["fact"]["gaps"])
    no_code = await _read(ring).execute(codes="600000", window_seconds=30)
    assert no_code.ok
    series = no_code.to_dict()["fact"]["series"][0]
    assert series["freshness"]["status"] == "missing"
    assert "no_data:600000" in series["gaps"]

    # seq 跳号 + 陈旧
    gap_ring = QuoteStreamRing()
    gap_ring.append_frame(_frame(1, NOW - timedelta(seconds=30), codes=("600000",)))
    gap_ring.append_frame(_frame(4, NOW - timedelta(seconds=20), codes=("600000",)))
    result = await _read(gap_ring).execute(codes="600000", window_seconds=60)
    assert result.ok
    fact = result.to_dict()["fact"]
    assert fact["seq"]["missing_frames_in_ring"] == 2
    assert "seq_gap:2" in fact["gaps"]
    assert fact["freshness"]["status"] == "stale"
    assert any(gap.startswith("stale:") for gap in fact["gaps"])


@pytest.mark.asyncio
async def test_stream_read_ring_retention_and_history_limited_are_explicit() -> None:
    ring = _ring(codes=("600000",), count=4, capacity=2)
    result = await _read(ring).execute(codes="600000", window_seconds=30)
    assert result.ok
    gaps = result.to_dict()["fact"]["gaps"]
    # capacity=2 → 保留 6 秒，窗口 30 秒必须显式说被截
    assert "window_clipped:ring_retention:6s" in gaps
    assert any(gap.startswith("history_limited:first_snapshot_at=") for gap in gaps)


@pytest.mark.asyncio
async def test_stream_read_agent_scope_only_sees_own_focus() -> None:
    ring = _ring(codes=("600000", "000001"), count=6)
    other = UUID("22222222-2222-2222-2222-222222222222")
    focus = _Focus({AGENT: ["600000"], other: ["000001"]})
    service = _read(ring, focus_scope=focus)

    mine = await service.execute(scope="agent", agent_id=AGENT, window_seconds=30)
    assert mine.ok
    assert [item["code"] for item in mine.to_dict()["fact"]["series"]] == ["600000"]

    theirs = await service.execute(scope="agent", agent_id=other, window_seconds=30)
    assert theirs.ok
    assert [item["code"] for item in theirs.to_dict()["fact"]["series"]] == ["000001"]

    nobody = await service.execute(
        scope="agent", agent_id=UUID("33333333-3333-3333-3333-333333333333")
    )
    assert not nobody.ok
    assert "stream.scope_empty" in nobody.gap

    no_scope = await _read(ring).execute(scope="agent", agent_id=AGENT)
    assert not no_scope.ok
    assert "stream.scope_unavailable" in no_scope.gap

    failed = await _read(ring, focus_scope=_Focus(error=RuntimeError("db"))).execute(
        scope="agent", agent_id=AGENT
    )
    assert not failed.ok
    assert "stream.scope_unavailable:RuntimeError" in failed.gap


def test_feature_provider_adapter_is_optional_and_versioned() -> None:
    class _Provider:
        version = "future_633.v1"

        def compute(self, *, code: str, entries, now: datetime):
            return {"custom_temperature": 0.42, "code": code, "entries": len(entries)}

    class _Broken:
        version = "broken.v1"

        def compute(self, *, code: str, entries, now: datetime):
            raise ValueError("not ready")

    ring = _ring(codes=("600000",), count=6)
    with_adapter = build_stream_code_view(
        ring, "600000", now=NOW, window_seconds=30, feature_provider=_Provider()
    )
    assert with_adapter["features"]["adapter"]["custom_temperature"] == 0.42
    assert with_adapter["features"]["adapter_version"] == "future_633.v1"

    without_adapter = build_stream_code_view(
        ring, "600000", now=NOW, window_seconds=30
    )
    assert "adapter" not in without_adapter["features"]

    broken = build_stream_code_view(
        ring, "600000", now=NOW, window_seconds=30, feature_provider=_Broken()
    )
    assert "features.adapter_failed:ValueError" in broken["gaps"]


def test_config_defaults_for_summary_are_bounded() -> None:
    settings = Settings()
    assert settings.quote_stream_summary_max_chars == 800
    assert settings.quote_stream_summary_max_symbols == 5
    assert settings.quote_stream_summary_window_seconds == 60
    assert settings.quote_stream_summary_change_pct == 0.005
    assert settings.quote_stream_summary_book_imbalance == 0.35
    assert settings.quote_stream_summary_stale_seconds == 15.0
    assert STREAM_READ_MAX_CODES == 20
