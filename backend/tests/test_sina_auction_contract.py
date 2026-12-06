"""P4a 新浪竞价等价源契约：单位（股/元）、涨停口径、120 只分批、并发窗口、停牌过滤。

验收口径（`docs/design/marketdata-multisource-architecture.md` §7 P4）：
只留新浪，`AUCTION` 仍能走通完整链路；停牌/脏行必须跳过，全空时 `DataUnavailable`
而不是返回空列表（「拿不到」不能变成「没变化」）。

**剩余风险**：09:25 的竞价语义（09:25 之后 `现价` 就是竞价成交价）非交易时段无法实盘验证，
本文件只覆盖解析、单位、分批、并发与契约形状。
"""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import BuiltinSourceCatalog, supports_capability
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.probe import _probe_auction
from app.marketdata.infrastructure.sina_auction import (
    BATCH_SIZE,
    MAX_CONCURRENCY,
    SinaAuctionAdapter,
    parse_auction_line,
    parse_auction_text,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable

AUCTION = DataCapability.AUCTION

#: 实测 34 字段（2026-12-02 `sh600000`）。
_SH600000 = (
    'var hq_str_sh600000="浦发银行,10.170,10.260,10.320,10.380,10.100,10.320,10.330,'
    "53959508,554742907.000,28200,10.320,109100,10.310,70600,10.300,73700,10.290,"
    "58100,10.280,113200,10.330,29800,10.340,111900,10.350,228900,10.360,598000,"
    '10.370,2026-12-02,14:01:19,00";'
)
#: 北交所：920 段（30% 涨跌幅），多 4 个尾部字段。
_BJ920002 = (
    'var hq_str_bj920002="万达轴承,47.580,46.870,47.450,47.970,46.600,47.440,47.450,'
    "1016387,48176419.660,1000,47.440,2000,47.430,3000,47.420,4000,47.410,5000,47.400,"
    "1100,47.450,2100,47.460,3100,47.470,4100,47.480,5100,47.490,2026-12-02,14:01:19,"
    '00,47.6369,0.000,0.000,0.000,0.000";'
)
#: 停牌/退市：现价全 0、状态 -3。
_BJ430047 = (
    'var hq_str_bj430047="诺思兰德,0.000,0.000,0.000,0.000,0.000,0.000,0.000,0,0.000,'
    "0.000,0.000,0.000,0.000,0.000,0.000,0.000,0.000,0.000,0.000,0.000,0.000,0.000,"
    '0.000,0.000,0.000,0.000,0.000,0.000,2026-11-27,11:45:01,-3";'
)


def _line_for(code: str) -> str:
    return (
        f'var hq_str_{code}="测试股,10.170,10.260,10.320,10.380,10.100,10.320,'
        f"10.330,53959508,554742907.000,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,"
        f'2026-12-02,09:25:00,00";'
    )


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
        enabled_capabilities={AUCTION},
    )
    return SourceRouter(selector, health)


def test_units_are_shares_and_yuan() -> None:
    """新浪上游就是「股 / 元」，**不能再 ×100**（东财 f5 才是手）。"""
    tick = parse_auction_line(_SH600000)

    assert tick is not None
    assert tick.code == "600000"
    assert tick.name == "浦发银行"
    assert tick.auction_price == Decimal("10.320")
    assert tick.prev_close == Decimal("10.260")
    assert tick.auction_volume == 53959508
    assert tick.auction_amount == Decimal("554742907.000")


def test_change_pct_is_ratio() -> None:
    tick = parse_auction_line(_SH600000)

    assert tick is not None
    assert tick.change_pct == Decimal("0.0058")  # 10.320/10.260-1


def test_limit_up_and_is_limit_for_main_board() -> None:
    tick = parse_auction_line(_SH600000)

    assert tick is not None
    assert tick.limit_up == Decimal("11.29")  # round(10.26×1.10, 2)
    assert tick.is_limit is False


def test_limit_up_for_bse_rounds_down() -> None:
    """北交所 30%：涨停向下取整（60.931 → 60.93）。"""
    tick = parse_auction_line(_BJ920002)

    assert tick is not None
    assert tick.code == "920002"
    assert tick.limit_up == Decimal("60.93")
    assert tick.auction_volume == 1016387


def test_suspended_code_is_skipped() -> None:
    """停牌（现价 0 / 状态 -3）不能产出竞价行——0 不是「没变化」。"""
    assert parse_auction_line(_BJ430047) is None


def test_dirty_line_is_skipped() -> None:
    assert parse_auction_line('var hq_str_sh600000="";') is None
    assert parse_auction_line("garbage") is None


def test_parse_text_sorted_and_deduped() -> None:
    lines = [_SH600000, _BJ920002, _SH600000, _BJ430047, ""]
    text = "\n".join(lines)

    ticks = parse_auction_text(text)

    assert [tick.code for tick in ticks] == ["600000", "920002"]


@pytest.mark.asyncio
async def test_batches_of_120() -> None:
    """上游单次 120 只上限：130 只必须拆成 2 个请求。"""
    seen: list[list[str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        symbols = request.url.path.rsplit("/list=", 1)[-1].split(",")
        seen.append(symbols)
        return httpx.Response(200, content="\n".join(_line_for(s) for s in symbols).encode("gbk"))

    codes = [f"60{i:04d}" for i in range(130)]
    adapter = SinaAuctionAdapter(_client(handler), codes=codes)

    ticks = await adapter.fetch_auction()

    assert [len(batch) for batch in seen] == [BATCH_SIZE, 10]
    assert len(ticks) == 130


@pytest.mark.asyncio
async def test_concurrency_is_capped() -> None:
    """并发上限 6：全市场 45 个请求不能同时打出去（09:25 窗口会被 403）。"""
    in_flight = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        symbols = request.url.path.rsplit("/list=", 1)[-1].split(",")
        return httpx.Response(200, content="\n".join(_line_for(s) for s in symbols).encode("gbk"))

    codes = [f"60{i:04d}" for i in range(MAX_CONCURRENCY * BATCH_SIZE)]
    adapter = SinaAuctionAdapter(_client(handler), codes=codes)

    await adapter.fetch_auction()

    assert peak <= MAX_CONCURRENCY


@pytest.mark.asyncio
async def test_all_batches_failing_raises_unavailable() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    adapter = SinaAuctionAdapter(_client(handler), codes=["600000"])

    with pytest.raises(DataUnavailable):
        await adapter.fetch_auction()


@pytest.mark.asyncio
async def test_empty_codes_raises_unavailable() -> None:
    adapter = SinaAuctionAdapter(_client(lambda request: httpx.Response(200)), codes=[])

    with pytest.raises(DataUnavailable):
        await adapter.fetch_auction()


@pytest.mark.asyncio
async def test_fetch_auction_codes_arg_only_fetches_those() -> None:
    """探活窄探：传 codes 只发 1 个请求，不碰适配器里配的全市场代码。"""
    seen: list[list[str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        symbols = request.url.path.rsplit("/list=", 1)[-1].split(",")
        seen.append(symbols)
        return httpx.Response(200, content="\n".join(_line_for(s) for s in symbols).encode("gbk"))

    adapter = SinaAuctionAdapter(_client(handler), codes=[f"60{i:04d}" for i in range(300)])

    ticks = await adapter.fetch_auction(codes=["600519", "300750"])

    assert seen == [["sh600519", "sz300750"]]
    assert [tick.code for tick in ticks] == ["300750", "600519"]


@pytest.mark.asyncio
async def test_probe_auction_narrows_sina_and_keeps_full_market_sources() -> None:
    """能力探活：新浪能窄探就只拉 2 只；没有 codes 参数的源仍按整市场探（行为不变）。"""
    seen: list[list[str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        symbols = request.url.path.rsplit("/list=", 1)[-1].split(",")
        seen.append(symbols)
        return httpx.Response(200, content="\n".join(_line_for(s) for s in symbols).encode("gbk"))

    sina = SinaAuctionAdapter(_client(handler), codes=[f"60{i:04d}" for i in range(300)])

    sample = await _probe_auction(sina, date(2026, 12, 2))
    assert seen == [["sh600519", "sz300750"]]
    assert sample.startswith("竞价快照 2 条")

    class _FullMarketAuction:
        async def fetch_auction(self) -> list:
            return [object()]

    sample = await _probe_auction(_FullMarketAuction(), date(2026, 12, 2))
    assert sample == "竞价快照 1 条（源站整市场一次拉取）"


@pytest.mark.asyncio
async def test_router_serves_auction_with_only_sina_enabled() -> None:
    """P4 验收：其它源全禁用，只留新浪，AUCTION 仍能走通完整链路（含 Referer）。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Referer"] == "https://finance.sina.com.cn/"
        return httpx.Response(200, content=_SH600000.encode("gbk"))

    adapter = SinaAuctionAdapter(_client(handler), codes=["600000"])
    router = _router({"sina": adapter})

    ticks = await router.call(AUCTION, "fetch_auction")

    assert len(ticks) == 1
    assert ticks[0].auction_volume == 53959508


def test_catalog_declares_auction_for_sina() -> None:
    assert supports_capability("sina", AUCTION)
