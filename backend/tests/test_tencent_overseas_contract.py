"""P4a 腾讯外盘等价源契约：行位置（close 在 2/3 位）、单位（US=股 / HK=成交额元）、能力边界。

验收口径（`docs/design/marketdata-multisource-architecture.md` §7 P4）：
只留腾讯，`OVERSEAS_KLINE` 仍能走通完整链路；不在覆盖表里的指数（日经/韩国/德国/英国）
必须 `SourceNotApplicable` 回落东财，不能静默返回空列表。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import BuiltinSourceCatalog, supports_capability
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.tencent_overseas import (
    MAX_COUNT,
    TENCENT_OVERSEAS_SECIDS,
    TencentOverseasAdapter,
    parse_overseas_kline_row,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.time import CN_TZ, now_utc

OVERSEAS = DataCapability.OVERSEAS_KLINE

#: 实测行结构：[date, open, close, high, low, index5, {}, index7, index8, ...]
_US_ROW = [
    "2026-12-01",
    "33936.87",
    "33596.34",
    "34006.63",
    "33418.59",
    "307790890.00",
    {},
    "0.00",
    "38133605061430.00",
    "0.000",
    "0.000",
]
_HK_ROW = [
    "2026-12-01",
    "22640.949",
    "22800.891",
    "22805.430",
    "22596.770",
    "204099907482.00",
    {},
    "0.00",
    "20409990.75",
    "0.000",
    "0.000",
]


def _payload(symbol: str, rows: list[list[object]]) -> bytes:
    return json.dumps({"code": 0, "msg": "", "data": {symbol: {"day": rows}}}).encode()


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _router(ports: dict[str, object]) -> SourceRouter:
    health = InMemorySourceHealthStore(failure_threshold=3, cooldown_seconds=60.0)
    selector = RouteSelector(
        BuiltinSourceCatalog(),
        health,
        lambda name, capability: ports.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=0.0,
        enabled_capabilities={OVERSEAS},
    )
    return SourceRouter(selector, health)


class _EastmoneyOverseas:
    async def get_overseas_kline(self, secid: str, *, count: int = 520):
        return [f"eastmoney:{secid}:{count}"]


def test_row_positions_are_close_at_index_2() -> None:
    """腾讯行是 [date, open, **close**, high, low, ...]——照 open/high/low/close 顺序抄会错位。"""
    bar = parse_overseas_kline_row(_US_ROW, secid="100.NDX", symbol="usNDX", ingested_at=now_utc())

    assert bar is not None
    assert bar.open == Decimal("33936.87")
    assert bar.close == Decimal("33596.34")
    assert bar.high == Decimal("34006.63")
    assert bar.low == Decimal("33418.59")
    assert bar.code == "100.NDX"
    assert bar.source == "tencent"


def test_us_index_volume_is_shares_and_amount_is_none() -> None:
    """美股指数 index5 是成交量（股）；index8 是合成量（volume×点位×1000），不是货币额。"""
    bar = parse_overseas_kline_row(_US_ROW, secid="100.DJIA", symbol="usDJI", ingested_at=now_utc())

    assert bar is not None
    assert bar.volume == 307790890  # 不 ×100：外盘指数上游就是股
    assert bar.amount is None  # 不拿合成量冒充成交额


def test_hk_index_amount_in_yuan_and_volume_is_none() -> None:
    """港股指数上游**没有成交量**（index5 是成交额元），volume 必须 None 而不是 0。"""
    bar = parse_overseas_kline_row(_HK_ROW, secid="100.HSI", symbol="hkHSI", ingested_at=now_utc())

    assert bar is not None
    assert bar.amount == Decimal("204099907482.00")
    assert bar.volume is None  # 写 0 会把「上游没这个字段」说成「当天零成交」


def test_as_of_uses_market_close_in_beijing_time() -> None:
    us = parse_overseas_kline_row(_US_ROW, secid="100.NDX", symbol="usNDX", ingested_at=now_utc())
    hk = parse_overseas_kline_row(_HK_ROW, secid="100.HSI", symbol="hkHSI", ingested_at=now_utc())

    assert us is not None and hk is not None
    assert us.as_of.tzinfo == CN_TZ
    # 美股次日 05:00（北京）
    assert us.as_of == datetime(2026, 12, 2, 5, 0, tzinfo=CN_TZ)
    # 港股当日 16:00（北京）
    assert hk.as_of == datetime(2026, 12, 1, 16, 0, tzinfo=CN_TZ)


def test_dirty_row_returns_none() -> None:
    assert (
        parse_overseas_kline_row(
            ["bad-date", "1", "2", "3", "4", "5"],
            secid="100.NDX",
            symbol="usNDX",
            ingested_at=now_utc(),
        )
        is None
    )
    assert (
        parse_overseas_kline_row([], secid="100.NDX", symbol="usNDX", ingested_at=now_utc()) is None
    )


@pytest.mark.asyncio
async def test_unsupported_index_is_not_applicable() -> None:
    """日经/韩国/德国/英国没有等价源：`SourceNotApplicable`，不是空列表。"""
    adapter = TencentOverseasAdapter(
        _client(lambda request: httpx.Response(200, content=_payload("usNDX", [_US_ROW])))
    )

    with pytest.raises(SourceNotApplicable):
        await adapter.get_overseas_kline("100.N225")


@pytest.mark.asyncio
async def test_count_bounds() -> None:
    adapter = TencentOverseasAdapter(
        _client(lambda request: httpx.Response(200, content=_payload("usNDX", [_US_ROW])))
    )

    with pytest.raises(InvalidArgument):
        await adapter.get_overseas_kline("100.NDX", count=0)
    with pytest.raises(InvalidArgument):
        await adapter.get_overseas_kline("100.NDX", count=MAX_COUNT + 1)


@pytest.mark.asyncio
async def test_empty_day_raises_unavailable() -> None:
    adapter = TencentOverseasAdapter(
        _client(lambda request: httpx.Response(200, content=_payload("usNDX", [])))
    )

    with pytest.raises(DataUnavailable):
        await adapter.get_overseas_kline("100.NDX")


@pytest.mark.asyncio
async def test_router_serves_overseas_with_only_tencent_enabled() -> None:
    """P4 验收：其它源全禁用，只留腾讯，OVERSEAS_KLINE 仍能走通完整链路。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/usfqkline/get")
        assert request.url.params["param"] == "usNDX,day,,,5,qfq"
        assert request.headers["Referer"] == "https://gu.qq.com/"
        return httpx.Response(200, content=_payload("usNDX", [_US_ROW]))

    router = _router({"tencent": TencentOverseasAdapter(_client(handler))})

    bars = await router.call(OVERSEAS, "get_overseas_kline", "100.NDX", count=5)

    assert len(bars) == 1
    assert bars[0].source == "tencent"
    assert bars[0].close == Decimal("33596.34")


@pytest.mark.asyncio
async def test_router_uses_hk_path_for_hk_symbols() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/hkfqkline/get")
        return httpx.Response(200, content=_payload("hkHSI", [_HK_ROW]))

    router = _router({"tencent": TencentOverseasAdapter(_client(handler))})

    bars = await router.call(OVERSEAS, "get_overseas_kline", "100.HSI", count=5)

    assert bars[0].amount == Decimal("204099907482.00")
    assert bars[0].volume is None


@pytest.mark.asyncio
async def test_router_falls_back_for_unsupported_index() -> None:
    """`SourceNotApplicable` 只表示本批不覆盖，路由应换东财而不是整体失败。"""
    adapter = TencentOverseasAdapter(
        _client(lambda request: httpx.Response(200, content=_payload("usNDX", [_US_ROW])))
    )
    router = _router({"tencent": adapter, "eastmoney": _EastmoneyOverseas()})

    result = await router.call(OVERSEAS, "get_overseas_kline", "100.N225", count=5)

    assert result == ["eastmoney:100.N225:5"]


@pytest.mark.asyncio
async def test_host_stickiness_prefers_last_good_host() -> None:
    """主 host 挂了就粘住备用 host，别每次请求都先撞一遍（否则每个请求多一次 501 延迟）。"""
    hits: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.host)
        if request.url.host == "web.ifzq.gtimg.cn":
            raise httpx.ConnectError("blocked", request=request)
        return httpx.Response(200, content=_payload("usNDX", [_US_ROW]))

    adapter = TencentOverseasAdapter(_client(handler))

    await adapter.get_overseas_kline("100.NDX", count=5)
    await adapter.get_overseas_kline("100.NDX", count=5)

    assert hits == ["web.ifzq.gtimg.cn", "proxy.finance.qq.com", "proxy.finance.qq.com"]


def test_catalog_declares_overseas_for_tencent() -> None:
    assert supports_capability("tencent", OVERSEAS)
    # 覆盖表必须都是目录里存在的 secid（否则永远拿不到数据）
    from app.marketdata.domain import index_catalog

    for secid in TENCENT_OVERSEAS_SECIDS:
        assert index_catalog.find_index(secid) is not None, secid
