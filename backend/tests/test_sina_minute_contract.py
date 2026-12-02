"""P4a 新浪分时等价源契约：单位（股/元，不 ×100）、时间语义、能力边界。

验收口径（`docs/design/marketdata-multisource-architecture.md` §7 P4）：
把其它源全禁用、只留新浪，`MINUTE` 仍能走通完整链路（目录 → 构建 → 适配器 → 路由）；
未声明能力（`klt` 不在 1/5）必须 `SourceNotApplicable`，不得静默返回空列表。
"""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import BuiltinSourceCatalog, supports_capability
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.sina_minute import (
    MAX_BARS,
    SinaMinuteAdapter,
    parse_minute_bars,
    sina_symbol,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.time import CN_TZ

MINUTE = DataCapability.MINUTE

#: 真实响应形状（2026-12-02 实测，JSONP 外壳 + 数组）。
_JSONP = (
    '/*<script>load("2026-12-02")</script>*/ var _=(['
    '{"day":"2026-12-02 13:45:00","open":"10.300","high":"10.340","low":"10.290",'
    '"close":"10.320","volume":"880100","amount":"9091200.5000"},'
    '{"day":"2026-12-02 13:50:00","open":"10.320","high":"10.350","low":"10.320",'
    '"close":"10.330","volume":"1100400","amount":"11375186.0215"},'
    '{"day":"2026-12-02 13:55:00","open":"10.330","high":"10.360","low":"10.330",'
    '"close":"10.350","volume":"990000","amount":"10240000.0000"}'
    "]);"
)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _router(ports: dict[str, object]) -> SourceRouter:
    """只留下 `ports` 里给了适配器的源（其它源 `port_for` 返回 None → 被过滤）。"""
    health = InMemorySourceHealthStore(failure_threshold=3, cooldown_seconds=60.0)
    selector = RouteSelector(
        BuiltinSourceCatalog(),
        health,
        lambda name, capability: ports.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=0.0,
        enabled_capabilities={MINUTE},
    )
    return SourceRouter(selector, health)


class _EastmoneyMinute:
    """东财桩：只用来验证「新浪不支持该周期时路由会换源」。"""

    source = "eastmoney"

    async def get_minute_bars(self, code: str, *, klt: int = 5, count: int = 240):
        return [f"eastmoney:{code}:{klt}"]


def test_parse_units_are_shares_and_yuan() -> None:
    """新浪上游就是「股 / 元」，**不能再 ×100**（东财才是手）。"""
    bars = parse_minute_bars(_JSONP, code="600000", klt=5)

    assert [bar.volume for bar in bars] == [880100, 1100400, 990000]
    assert bars[1].amount == Decimal("11375186.0215")
    assert bars[1].close == Decimal("10.330")
    assert bars[1].source == "sina"
    assert bars[1].klt == 5


def test_bar_time_is_interval_end_not_shifted() -> None:
    """`day` 是区间结束时刻（13:50 那根覆盖 13:45–13:50），不减 5 分钟。"""
    bars = parse_minute_bars(_JSONP, code="600000", klt=5)

    assert bars[1].bar_time.tzinfo == CN_TZ
    assert bars[1].bar_time.strftime("%H:%M") == "13:50"


def test_parse_non_jsonp_raises_unavailable() -> None:
    with pytest.raises(DataUnavailable):
        parse_minute_bars("<html>busy</html>", code="600000", klt=5)


def test_parse_all_rows_broken_raises_unavailable() -> None:
    empty = 'var _=([{"day":"","open":"","high":"","low":"","close":"","volume":"","amount":""}]);'
    with pytest.raises(DataUnavailable):
        parse_minute_bars(empty, code="600000", klt=5)


@pytest.mark.asyncio
async def test_klt_outside_supported_is_not_applicable() -> None:
    """未声明的周期必须 `SourceNotApplicable`，不能返回空列表冒充「今天没成交」。"""
    adapter = SinaMinuteAdapter(_client(lambda request: httpx.Response(200, text=_JSONP)))

    with pytest.raises(SourceNotApplicable):
        await adapter.get_minute_bars("600000", klt=15)


@pytest.mark.asyncio
async def test_count_bounds() -> None:
    adapter = SinaMinuteAdapter(_client(lambda request: httpx.Response(200, text=_JSONP)))

    with pytest.raises(InvalidArgument):
        await adapter.get_minute_bars("600000", klt=5, count=0)
    with pytest.raises(InvalidArgument):
        await adapter.get_minute_bars("600000", klt=5, count=MAX_BARS + 1)


@pytest.mark.asyncio
async def test_router_serves_minute_with_only_sina_enabled() -> None:
    """P4 验收：其它源全禁用，只留新浪，MINUTE 仍能走通完整链路。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["symbol"] == "sh600000"
        assert request.url.params["scale"] == "5"
        assert request.url.params["datalen"] == "3"
        assert request.headers["Referer"] == "https://finance.sina.com.cn/"
        return httpx.Response(200, content=_JSONP.encode("gbk"))

    adapter = SinaMinuteAdapter(_client(handler))
    router = _router({"sina": adapter})

    bars = await router.call(MINUTE, "get_minute_bars", "600000", klt=5, count=3)

    assert len(bars) == 3
    assert {bar.source for bar in bars} == {"sina"}


@pytest.mark.asyncio
async def test_router_falls_back_when_klt_unsupported() -> None:
    """`SourceNotApplicable` 只是「本批不覆盖」，路由应换东财而不是整体失败。"""
    adapter = SinaMinuteAdapter(_client(lambda request: httpx.Response(200, text=_JSONP)))
    router = _router({"sina": adapter, "eastmoney": _EastmoneyMinute()})

    result = await router.call(MINUTE, "get_minute_bars", "600000", klt=15, count=3)

    assert result == ["eastmoney:600000:15"]


def test_sina_symbol_markets() -> None:
    assert sina_symbol("600000") == "sh600000"
    assert sina_symbol("688981") == "sh688981"
    assert sina_symbol("000001") == "sz000001"
    assert sina_symbol("300750") == "sz300750"
    assert sina_symbol("430047") == "bj430047"
    assert sina_symbol("920002") == "bj920002"  # 920 必须先于 9 判定


def test_catalog_declares_minute_for_sina() -> None:
    assert supports_capability("sina", MINUTE)
