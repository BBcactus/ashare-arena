"""RS 盘中实时口径（item 490）：实时价替换 close_T、锚点前移、日线回退。

真库接口契约在 `tests/test_relative_strength.py`；这里只测「时间判定 + 截面拼接 +
用例出参」三件纯逻辑，不连上游、不连库。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.marketdata.application.relative_strength import (
    GetRelativeStrength,
    GetRelativeStrengthRanking,
)
from app.marketdata.domain.models import LiveScreenQuote, LiveScreenQuoteBatch
from app.marketdata.domain.relative_strength import WindowCloses, WindowClosesSnapshot
from app.marketdata.infrastructure import db_relative_strength as db_rs
from app.marketdata.infrastructure.db_relative_strength import (
    DbRelativeStrengthAdapter,
    overlay_live_closes,
    quote_coverage,
    realtime_quote_as_of,
    realtime_session_day,
)

module_loop = pytest.mark.asyncio(loop_scope="session")

CN = timezone(timedelta(hours=8))
TODAY = date(2026, 12, 11)  # 周五，交易日
PREV = date(2026, 12, 10)
ANCHOR = date(2026, 11, 13)
QUOTE_AT = datetime.combine(TODAY, time(10, 1), tzinfo=CN)
CLOSED_AT = datetime.combine(PREV, time(15, 10), tzinfo=CN)


def _quote(code: str, price: str, at: datetime = QUOTE_AT) -> LiveScreenQuote:
    return LiveScreenQuote(code=code, name=f"股票{code}", price=Decimal(price), as_of=at)


def _row(
    code: str,
    close: str,
    *,
    stale: bool = False,
    trade_date: date = PREV,
    ingested_at: datetime = CLOSED_AT,
    anchor: str = "100",
) -> WindowCloses:
    return WindowCloses(
        code=code,
        name=f"股票{code}",
        close_now=Decimal(close),
        trade_date=trade_date,
        ingested_at=ingested_at,
        closes={20: Decimal(anchor)},
        stale=stale,
    )


# ---------------------------------------------------------------- 纯函数


def test_realtime_session_day_requires_continuous_trading() -> None:
    assert realtime_session_day(datetime.combine(TODAY, time(10, 0), tzinfo=CN), PREV) == TODAY
    # 午休 / 收盘后 / 周末都不算盘中
    assert realtime_session_day(datetime.combine(TODAY, time(12, 0), tzinfo=CN), PREV) is None
    assert realtime_session_day(datetime.combine(TODAY, time(15, 30), tzinfo=CN), PREV) is None
    assert (
        realtime_session_day(datetime.combine(date(2026, 12, 12), time(10, 0), tzinfo=CN), TODAY)
        is None
    )
    # 库里的日线比墙钟还新（补数/时钟回拨）时不做实时，避免把未来当现在
    assert (
        realtime_session_day(datetime.combine(TODAY, time(10, 0), tzinfo=CN), date(2026, 12, 14))
        is None
    )


def test_quote_batch_must_be_fresh_and_complete() -> None:
    good = LiveScreenQuoteBatch(rows=(_quote("A", "12"),), requested=1, failed_batches=0)
    assert realtime_quote_as_of(good, QUOTE_AT + timedelta(seconds=30), TODAY) == QUOTE_AT
    # 页级失败：没覆盖的代码可能只是失败页，不能当停牌
    partial = LiveScreenQuoteBatch(rows=(_quote("A", "12"),), requested=1, failed_batches=1)
    assert realtime_quote_as_of(partial, QUOTE_AT, TODAY) is None
    # 上游冻结：超过 3 分钟宁可回退上一交易日
    assert realtime_quote_as_of(good, QUOTE_AT + timedelta(minutes=4), TODAY) is None
    # 报价时点在未来（本机时钟回拨）同样是「不新鲜」
    assert realtime_quote_as_of(good, QUOTE_AT - timedelta(minutes=4), TODAY) is None
    # 隔夜报价不是今天的实时价
    stale = LiveScreenQuoteBatch(
        rows=(_quote("A", "12", datetime.combine(PREV, time(14, 0), tzinfo=CN)),),
        requested=1,
    )
    assert realtime_quote_as_of(stale, QUOTE_AT, TODAY) is None


def test_overlay_uses_live_price_and_marks_missing_stale() -> None:
    rows = [_row("A", "10"), _row("B", "20"), _row("C", "30")]
    quotes = {"A": _quote("A", "12"), "C": _quote("C", "33")}
    out = overlay_live_closes(rows, quotes, TODAY, QUOTE_AT)
    assert [row.close_now for row in out] == [Decimal(12), Decimal(20), Decimal(33)]
    # 实时价行：交易日换成今天、入库时点用报价时点
    assert out[0].trade_date == TODAY
    assert out[0].ingested_at == QUOTE_AT
    assert out[0].stale is False
    # 无实时价的停牌股：保留最后一根日线并标 stale
    assert out[1].trade_date == PREV
    assert out[1].stale is True
    assert quote_coverage(rows, quotes) == pytest.approx(2 / 3)


# ---------------------------------------------------------------- 用例出参


class RealtimePort:
    """A 有实时价；B 停牌（stale）；指数基准也是实时点位。"""

    def __init__(self) -> None:
        self.snapshot = WindowClosesSnapshot(
            trade_date=TODAY,
            anchors={20: ANCHOR},
            rows=[
                _row(
                    "A",
                    "120",
                    trade_date=TODAY,
                    ingested_at=QUOTE_AT,
                ),
                _row("B", "150", stale=True),
            ],
            realtime=True,
            as_of=QUOTE_AT,
        )
        self.index = WindowClosesSnapshot(
            trade_date=TODAY,
            anchors={20: ANCHOR},
            rows=[
                WindowCloses(
                    code="hs300",
                    name="沪深300",
                    close_now=Decimal(120),
                    trade_date=TODAY,
                    ingested_at=QUOTE_AT,
                    closes={20: Decimal(100)},
                )
            ],
            realtime=True,
            as_of=QUOTE_AT,
        )
        self.memberships = [
            {"code": "A", "board_code": "BK100", "board_name": "行业一"},
            {"code": "B", "board_code": "BK100", "board_name": "行业一"},
        ]

    async def market_window_closes(self, windows: Any) -> WindowClosesSnapshot:
        return self.snapshot

    async def stock_window_closes(self, code: str, windows: Any):
        return None

    async def index_window_closes(self, code: str, windows: Any):
        return self.index if code == "hs300" else None

    async def industry_memberships(self) -> list[dict[str, str]]:
        return self.memberships

    async def sector_meta_row(self, board_code: str):
        return {"board_code": board_code, "board_name": "行业一", "kind": "industry"}

    async def sector_member_codes(self, board_code: str):
        return ["A", "B"]


def _fact(result: Any) -> dict:
    return result.to_dict()["fact"]


@module_loop
async def test_single_stock_realtime_uses_quote_price_and_quote_time() -> None:
    result = await GetRelativeStrength(RealtimePort()).execute("A", window=20, benchmark="hs300")
    fact = _fact(result)
    assert fact["realtime"] is True
    assert fact["stale"] is False
    assert Decimal(fact["close"]) == Decimal(120)
    assert fact["stock_return"] == "0.2000"
    assert fact["trade_date"] == TODAY.isoformat()
    # as_of 必须是报价时点，不能拿收盘 15:00 冒充盘中的事实时点
    assert result.to_dict()["as_of"] == QUOTE_AT.isoformat()


@module_loop
async def test_suspended_stock_keeps_daily_bar_and_is_excluded_from_rank() -> None:
    port = RealtimePort()
    single = await GetRelativeStrength(port).execute("B", window=20, benchmark="sector")
    fact = _fact(single)
    assert fact["realtime"] is False
    assert fact["stale"] is True
    assert fact["trade_date"] == PREV.isoformat()
    assert fact["rank"] is None and fact["rs_percentile"] is None
    assert single.to_dict()["gap"].startswith("relative_strength.stale")
    # 板块等权只算有实时价的 A（+20%），停牌的 B（+50%）不摊进去
    assert fact["benchmark_return"] == "0.2000"
    assert fact["benchmark_sample"] == 1
    assert fact["benchmark_missing"] == 1

    ranking = _fact(await GetRelativeStrengthRanking(port).execute(window=20, benchmark="sector"))
    assert ranking["realtime"] is True
    assert ranking["universe_count"] == 2
    assert ranking["valid_count"] == 1  # stale 不进分位/位次
    assert ranking["missing_count"] == 1
    assert [item["code"] for item in ranking["items"]] == ["A", "B"]
    assert ranking["items"][1]["stale"] is True
    assert ranking["items"][1]["rank"] is None


@module_loop
async def test_daily_snapshot_keeps_legacy_as_of_and_notes() -> None:
    port = RealtimePort()
    port.snapshot = WindowClosesSnapshot(
        trade_date=PREV,
        anchors={20: ANCHOR},
        rows=[_row("A", "110")],
    )
    port.index = WindowClosesSnapshot(
        trade_date=PREV,
        anchors={20: ANCHOR},
        rows=[
            WindowCloses(
                code="hs300",
                name="沪深300",
                close_now=Decimal(105),
                trade_date=PREV,
                ingested_at=CLOSED_AT,
                closes={20: Decimal(100)},
            )
        ],
    )
    result = await GetRelativeStrength(port).execute("A", window=20, benchmark="hs300")
    fact = _fact(result)
    assert fact["realtime"] is False
    assert result.to_dict()["as_of"] == "2026-12-10T15:10:00+08:00"
    assert any("日线口径" in note for note in result.to_dict()["notes"])


# ---------------------------------------------------------------- 适配器截面拼接


CALENDAR = [PREV - timedelta(days=i) for i in range(30)]
DB_CODES = ["A", "B", "C", "D", "E"]


class _FakeScope:
    async def __aenter__(self):
        class _Session:
            async def scalar(self, stmt):
                return PREV

            async def scalars(self, stmt):
                return DB_CODES

        return _Session()

    async def __aexit__(self, *exc):
        return False


def _scope():
    return _FakeScope()


def _db_rows() -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            code=code,
            name=f"股票{code}",
            close_now=Decimal(10),
            trade_date=PREV,
            ingested_at=CLOSED_AT,
            close_0=Decimal(8),
        )
        for code in DB_CODES
    ]


async def _fake_calendar(session, on_or_before, limit):
    return CALENDAR


async def _fake_market_closes(session, day, anchors):
    return _db_rows()


@module_loop
async def test_adapter_intraday_overlays_live_price_and_shifts_anchor() -> None:
    async def _live(codes):
        # 5 只有 4 只有实时价：覆盖率正好 80%，E 停牌标 stale
        return LiveScreenQuoteBatch(
            rows=tuple(_quote(code, "12") for code in DB_CODES[:4]),
            requested=len(codes),
            failed_batches=0,
        )

    adapter = DbRelativeStrengthAdapter(
        scope=_scope,
        live_quotes=_live,
        clock=lambda: datetime.combine(TODAY, time(10, 0), tzinfo=CN),
        quote_ttl=0,
    )
    with (
        patch.object(db_rs, "_calendar", _fake_calendar),
        patch.object(db_rs, "_fetch_market_closes", _fake_market_closes),
    ):
        snapshot = await adapter.market_window_closes((20,))

    assert snapshot.realtime is True
    assert snapshot.trade_date == TODAY
    assert snapshot.as_of == QUOTE_AT
    # 锚点跟着往前挪一个交易日：w=20 用 calendar[19]，不是 calendar[20]
    assert snapshot.anchors[20] == CALENDAR[19]
    by_code = {row.code: row for row in snapshot.rows}
    assert by_code["A"].close_now == Decimal(12)
    assert by_code["A"].trade_date == TODAY
    assert by_code["A"].stale is False
    # 停牌股保留最后一根日线并标记 stale
    assert by_code["E"].close_now == Decimal(10)
    assert by_code["E"].trade_date == PREV
    assert by_code["E"].stale is True


@module_loop
async def test_adapter_after_close_keeps_daily_snapshot_and_never_calls_live() -> None:
    called = False

    async def _live(codes):
        nonlocal called
        called = True
        raise AssertionError("盘后不该取实时价")

    adapter = DbRelativeStrengthAdapter(
        scope=_scope,
        live_quotes=_live,
        clock=lambda: datetime.combine(TODAY, time(15, 30), tzinfo=CN),
        quote_ttl=0,
    )
    with (
        patch.object(db_rs, "_calendar", _fake_calendar),
        patch.object(db_rs, "_fetch_market_closes", _fake_market_closes),
    ):
        snapshot = await adapter.market_window_closes((20,))

    assert called is False
    assert snapshot.realtime is False
    assert snapshot.as_of is None
    assert snapshot.trade_date == PREV
    assert snapshot.anchors[20] == CALENDAR[20]
    assert all(row.stale is False and row.close_now == Decimal(10) for row in snapshot.rows)
