"""P5.4 腾讯个股区间日线契约：不复权原价、amount 恒 NULL、向前翻页、路由可切。

验收口径（`docs/design/marketdata-batch-path-reconcile.md` §5 P5.4 / §8 D5）：
- `DailyKlinePort.get_daily_kline(code, beg, end)` 只返回区间内的不复权原价；
- 腾讯不返回成交额，`amount` 必须是 `None`（缺数据不当 0）；
- 单页约 640 根，必须向前翻页覆盖整个 `beg..end`；
- 东财不可用时，`DAILY_KLINE` 路由应能选到腾讯。
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import BuiltinSourceCatalog
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, InvalidArgument

DAILY = DataCapability.DAILY_KLINE


def _row(day: date, *, close: str = "10.50") -> list[str]:
    return [day.isoformat(), "10.00", close, "10.60", "9.90", "1234"]


def _client(
    rows: list[list[str]], calls: list[str]
) -> httpx.AsyncClient:
    """按 param 的 end 截断（模拟上游：返回不晚于 end 的最近 640 根）。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        param = request.url.params["param"]
        calls.append(param)
        pieces = param.split(",")
        end = pieces[3]
        selected = [row for row in rows if not end or row[0] < end]
        return httpx.Response(
            200, json={"data": {pieces[0]: {"day": selected[-640:]}}}
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_daily_kline_is_unadjusted_range_with_null_amount() -> None:
    rows = [_row(date(2024, 1, 2)), _row(date(2024, 1, 3)), _row(date(2024, 1, 4))]
    calls: list[str] = []
    adapter = TencentAdapter(_client(rows, calls))

    bars = asyncio.run(
        adapter.get_daily_kline("600000", date(2024, 1, 2), date(2024, 1, 3))
    )

    assert [bar.trade_date for bar in bars] == [date(2024, 1, 2), date(2024, 1, 3)]
    assert all(bar.amount is None for bar in bars)  # D5：源侧没有就不填 0
    assert all(bar.source == "tencent" for bar in bars)
    assert all(bar.change_pct is None for bar in bars)
    assert bars[0].volume == 123400  # 上游给手，库内存股
    assert bars[0].code == "600000"
    # 显式不复权：param 末尾的 fq 为空，且没有 qfqday 回退
    assert "qfq" not in calls[0]
    assert calls[0] == "sh600000,day,,2024-01-04,640,"


def test_daily_kline_pages_backward_until_beg() -> None:
    end = date(2024, 1, 1)
    beg = end - timedelta(days=699)
    rows = [_row(end - timedelta(days=offset)) for offset in range(699, -1, -1)]
    calls: list[str] = []
    adapter = TencentAdapter(_client(rows, calls))

    bars = asyncio.run(adapter.get_daily_kline("600000", beg, end))

    assert len(bars) == 700
    assert bars[0].trade_date == beg
    assert bars[-1].trade_date == end
    assert len(calls) == 2  # 第一页 640 根没到 beg，继续向前翻
    assert calls[0].endswith(",640,")
    assert calls[1].split(",")[3] == (end - timedelta(days=639)).isoformat()


def test_daily_kline_outside_range_returns_empty_not_error() -> None:
    rows = [_row(date(2023, 12, 29))]
    adapter = TencentAdapter(_client(rows, []))

    bars = asyncio.run(
        adapter.get_daily_kline("600000", date(2024, 1, 2), date(2024, 1, 3))
    )

    assert bars == []


def test_daily_kline_rejects_reversed_range() -> None:
    adapter = TencentAdapter(_client([], []))

    with pytest.raises(InvalidArgument, match="beg 不能晚于 end"):
        asyncio.run(
            adapter.get_daily_kline("600000", date(2024, 1, 3), date(2024, 1, 2))
        )


def test_router_falls_back_to_tencent_for_daily_kline() -> None:
    rows = [_row(date(2024, 1, 2)), _row(date(2024, 1, 3))]
    tencent = TencentAdapter(_client(rows, []))

    class _DownEastmoney:
        async def get_daily_kline(
            self, code: str, beg: date, end: date
        ) -> list:
            raise DataUnavailable("东财日线不可用")

    health = InMemorySourceHealthStore(failure_threshold=3, cooldown_seconds=60.0)
    selector = RouteSelector(
        BuiltinSourceCatalog(),
        health,
        lambda name, capability: {"eastmoney": _DownEastmoney(), "tencent": tencent}.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=0.0,
        enabled_capabilities={DAILY},
    )
    router = SourceRouter(selector, health)

    bars = asyncio.run(
        router.call(DAILY, "get_daily_kline", "600000", date(2024, 1, 2), date(2024, 1, 3))
    )

    assert [bar.trade_date for bar in bars] == [date(2024, 1, 2), date(2024, 1, 3)]
    assert all(bar.amount is None and bar.source == "tencent" for bar in bars)
    assert all(bar.open == Decimal("10.00") for bar in bars)
