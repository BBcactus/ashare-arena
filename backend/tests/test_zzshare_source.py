"""zzshare 备用源契约：只声明日频能力、口径与东财 clist 对齐、限频/鉴权失败要可判。

验收口径（`docs/design/marketdata-multisource-architecture.md` §4.3）：
- 备用源只声明**它真的有**的能力：`DAILY_SNAPSHOT` + `DAILY_KLINE`，且都标 partial；
- 快照与区间日线都是不复权原价（`candle_mode=0`），`volume` 已是股、`turnover` 转
  `amount`（这是它相对腾讯的增量：腾讯没有成交额）；
- `quote_rate` 是百分数，落库必须是比例（1.06% → 0.0106）；
- 匿名额度有限（30 次/分钟），适配器要自己节流；401/429 要变成 `DataUnavailable`
  让路由器换源，而不是抛未分类异常；
- 行不齐（停牌/无成交）宁可丢行也不写 0。
"""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import BuiltinSourceCatalog, source_spec
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.zzshare_source import (
    MIN_SNAPSHOT_ROWS,
    ZzshareAdapter,
    parse_bar_row,
    ts_code_of,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, InvalidArgument


def _row(
    code: str = "600519.SH",
    trade_date: str = "20261204",
    *,
    close: float = 1513.0,
    volume: float = 3_856_033.0,
    turnover: float = 5_679_880_937.06,
    quote_rate: float = 1.06175,
    paused: int = 0,
) -> dict:
    return {
        "ts_code": code,
        "trade_date": trade_date,
        "open": close - 2,
        "high": close + 3,
        "low": close - 4,
        "close": close,
        "prev_close": close - 5,
        "volume": volume,
        "turnover": turnover,
        "quote_rate": quote_rate,
        "is_paused": paused,
        "factor": 7.67,
    }


def _client(rows: list[dict], calls: list[httpx.Request], *, status: int = 200, body=None):
    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if body is not None:
            return httpx.Response(status, json=body)
        return httpx.Response(
            200, json={"code": 200, "data": {"count": len(rows), "list": rows}}
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _adapter(rows: list[dict], calls: list[httpx.Request], **kw) -> ZzshareAdapter:
    return ZzshareAdapter(_client(rows, calls, **kw), min_interval=0.0)


def _many_rows(count: int, *, start: str = "600000") -> list[dict]:
    rows = []
    for index in range(count):
        code = f"{int(start) + index:06d}"
        rows.append(_row(f"{code}.SH", "20261204"))
    return rows


def test_capability_declaration_is_daily_only_and_partial() -> None:
    spec = source_spec("zzshare")

    caps = {item.capability: item for item in spec.capabilities}
    assert set(caps) == {DataCapability.DAILY_SNAPSHOT, DataCapability.DAILY_KLINE}
    assert all(item.equivalence == "partial" for item in caps.values())
    assert caps[DataCapability.DAILY_SNAPSHOT].methods == ("get_daily_snapshot",)
    assert caps[DataCapability.DAILY_KLINE].methods == ("get_daily_kline",)
    assert caps[DataCapability.DAILY_SNAPSHOT].probe_tier == "slow"
    assert spec.priority >= 30  # 排在东财/腾讯之后，只做兜底


def test_daily_snapshot_maps_row_to_unadjusted_bar() -> None:
    calls: list[httpx.Request] = []
    adapter = _adapter(_many_rows(MIN_SNAPSHOT_ROWS + 5), calls)

    snapshot = asyncio.run(adapter.get_daily_snapshot(date(2026, 12, 4)))

    assert len(snapshot.bars) == MIN_SNAPSHOT_ROWS + 5
    bar = snapshot.bars[0]
    assert bar.code == "600000"
    assert bar.trade_date == date(2026, 12, 4)
    assert bar.volume == 3_856_033  # 上游已是股，不能再 ×100
    assert bar.amount == Decimal("5679880937.06")
    assert bar.change_pct == Decimal("0.0106")  # 1.06175% → 比例
    assert bar.source == "zzshare"
    params = calls[0].url.params
    assert params["trade_date"] == "20261204"
    assert params["candle_mode"] == "0"  # 不复权
    assert calls[0].headers["sdk-key"] == "anonymous"


def test_daily_snapshot_rejects_incomplete_batch() -> None:
    calls: list[httpx.Request] = []
    adapter = _adapter(_many_rows(50), calls)

    with pytest.raises(DataUnavailable, match="不完整"):
        asyncio.run(adapter.get_daily_snapshot(date(2026, 12, 4)))


def test_daily_snapshot_drops_paused_and_zero_volume_rows() -> None:
    rows = _many_rows(MIN_SNAPSHOT_ROWS)
    rows.append(_row("300999.SZ", "20261204", volume=0.0))
    calls: list[httpx.Request] = []
    adapter = _adapter(rows, calls)

    snapshot = asyncio.run(adapter.get_daily_snapshot(date(2026, 12, 4)))

    assert "300999" not in {bar.code for bar in snapshot.bars}


def test_daily_kline_range_is_filtered_and_sorted() -> None:
    rows = [
        _row("600519.SH", "20261204"),
        _row("600519.SH", "20261202"),
        _row("600519.SH", "20261203"),
        _row("600519.SH", "20261201"),
    ]
    calls: list[httpx.Request] = []
    adapter = _adapter(rows, calls)

    bars = asyncio.run(
        adapter.get_daily_kline("600519", date(2026, 12, 2), date(2026, 12, 3))
    )

    assert [bar.trade_date for bar in bars] == [date(2026, 12, 2), date(2026, 12, 3)]
    url = calls[0].url
    assert url.path.endswith("/v3/market/kline/day/600519.SH")
    assert url.params["get_type"] == "range"
    assert url.params["start_date"] == "20261202"
    assert url.params["end_date"] == "20261203"
    assert url.params["candle_mode"] == "0"


def test_daily_kline_pages_by_offset() -> None:
    rows = [_row("600519.SH", "20261204")] * 1000
    calls: list[httpx.Request] = []

    class _Paged:
        async def handler(self, request: httpx.Request) -> httpx.Response:
            calls.append(request)
            offset = int(request.url.params.get("offset", "0"))
            return httpx.Response(
                200,
                json={"code": 200, "data": {"list": rows if offset == 0 else []}},
            )

    adapter = ZzshareAdapter(
        httpx.AsyncClient(transport=httpx.MockTransport(_Paged().handler)),
        min_interval=0.0,
    )
    bars = asyncio.run(
        adapter.get_daily_kline("600519", date(2026, 1, 2), date(2026, 12, 4))
    )

    assert len(bars) == 1000
    assert [int(call.url.params["offset"]) for call in calls] == [0, 1000]


def test_daily_kline_empty_range_is_not_source_failure() -> None:
    calls: list[httpx.Request] = []
    adapter = _adapter([], calls)

    assert asyncio.run(adapter.get_daily_kline("600519", date(2026, 1, 2), date(2026, 1, 3))) == []


def test_daily_kline_rejects_bad_input() -> None:
    adapter = _adapter([], [])

    with pytest.raises(InvalidArgument):
        asyncio.run(adapter.get_daily_kline("600519", date(2026, 12, 3), date(2026, 12, 2)))
    with pytest.raises(InvalidArgument, match="1500"):
        asyncio.run(adapter.get_daily_kline("600519", date(2020, 1, 1), date(2026, 12, 3)))
    with pytest.raises(InvalidArgument):
        ts_code_of("60051")


@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (401, {"detail": "Not authenticated"}, "token"),
        (429, {"detail": "Rate limit exceeded"}, "限频"),
        (200, {"code": 40001, "message": "参数错误"}, "业务失败"),
    ],
)
def test_transport_errors_become_data_unavailable(status: int, body: dict, match: str) -> None:
    calls: list[httpx.Request] = []
    adapter = _adapter([], calls, status=status, body=body)

    with pytest.raises(DataUnavailable, match=match):
        asyncio.run(adapter.get_daily_snapshot(date(2026, 12, 4)))


def test_ts_code_suffixes_cover_all_boards() -> None:
    assert ts_code_of("600519") == "600519.SH"
    assert ts_code_of("688981") == "688981.SH"
    assert ts_code_of("000001") == "000001.SZ"
    assert ts_code_of("300750") == "300750.SZ"
    assert ts_code_of("920819") == "920819.BJ"
    assert ts_code_of("830799") == "830799.BJ"


def test_parse_bar_row_rejects_missing_prices() -> None:
    row = _row()
    row["high"] = None
    assert parse_bar_row(row, as_of=row_as_of(), ingested_at=row_as_of()) is None


def row_as_of():
    from datetime import datetime

    return datetime(2026, 12, 4, 15, 0)


def test_router_falls_back_to_zzshare_when_eastmoney_blocked() -> None:
    calls: list[httpx.Request] = []
    zzshare = _many_rows(MIN_SNAPSHOT_ROWS)

    class _DownEastmoney:
        async def get_daily_snapshot(self, trade_date: date):
            raise DataUnavailable("东财 clist 被封")

    health = InMemorySourceHealthStore(failure_threshold=1, cooldown_seconds=60.0)
    adapters = {"eastmoney": _DownEastmoney(), "zzshare": _adapter(zzshare, calls)}
    selector = RouteSelector(
        BuiltinSourceCatalog(),
        health,
        lambda name, capability: adapters.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=0.0,
        enabled_capabilities={DataCapability.DAILY_SNAPSHOT},
    )
    router = SourceRouter(selector, health)

    snapshot = asyncio.run(
        router.call(DataCapability.DAILY_SNAPSHOT, "get_daily_snapshot", date(2026, 12, 4))
    )

    assert len(snapshot.bars) == MIN_SNAPSHOT_ROWS
