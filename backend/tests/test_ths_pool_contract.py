"""P4b 同花顺三池等价源契约：单位（原始价 / 股，不 ×1000 / ×100）、补字段、能力边界。

验收口径（`docs/design/marketdata-multisource-architecture.md` §7 P4）：
把其它源全禁用、只留同花顺，`POOL_SNAPSHOT` 仍能走通完整链路（目录 → 构建 → 适配器 → 路由）；
未声明的 `get_sprint_pool` 必须 `SourceNotApplicable`，不得静默返回空列表。

单位坑（调研 §0.1.5）：同花顺 `latest` 是**原始价**（东财才是 ×1000），
`order_volume` 是**股**（东财才是手），`turnover_rate` / `change_rate` 是百分数。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import (
    BuiltinSourceCatalog,
    capability_spec,
    supports_capability,
)
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.ths_pool import (
    POOL_URLS,
    ThsPoolAdapter,
    _days_parts,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import (
    AllSourcesUnavailable,
    DataUnavailable,
    SourceNotApplicable,
)
from app.shared.kernel.time import CN_TZ

POOL = DataCapability.POOL_SNAPSHOT
TRADE_DATE = date(2026, 12, 1)

#: 真实响应形状（2026-12-02 实测涨停池首行）。
_ZT_ROW: dict[str, Any] = {
    "open_num": None,
    "first_limit_up_time": "1796192321",
    "last_limit_up_time": "1796192321",
    "code": "603270",
    "limit_up_type": "换手板",
    "order_volume": 1282400.0,
    "is_new": 0,
    "limit_up_suc_rate": 0.75,
    "currency_value": 2976668300.0,
    "market_id": 17,
    "is_again_limit": 0,
    "change_rate": 10.0038,
    "turnover_rate": 8.0206,
    "reason_type": None,
    "order_amount": 36804880.0,
    "high_days": "首板",
    "name": "金帝股份",
    "high_days_value": 65537,
    "change_tag": "FIRST_LIMIT",
    "market_type": "HS",
    "latest": 28.7,
}
#: 4 天 3 板：0x30004 = 196612。
_ZT_ROW_4D3B = {**_ZT_ROW, "code": "600000", "high_days_value": 196612, "high_days": "4天3板"}
#: 炸板池：open_num 是炸板次数、order_amount 恒 0、high_days 为 null。
_ZB_ROW: dict[str, Any] = {
    **_ZT_ROW,
    "code": "002151",
    "open_num": 2,
    "order_amount": 0.0,
    "high_days": None,
    "high_days_value": None,
    "change_tag": "LIMIT_FAILED",
}
_DT_ROW: dict[str, Any] = {
    **_ZT_ROW,
    "code": "000001",
    "open_num": None,
    "order_amount": 0.0,
    "high_days": None,
    "high_days_value": None,
    "change_rate": -10.01,
    "change_tag": "LIMIT_DOWN",
}


class _Amounts:
    def __init__(self, value: str = "123456789") -> None:
        self.value = Decimal(value)
        self.calls: list[list[str]] = []

    async def amounts(self, codes):
        self.calls.append(list(codes))
        return {code: self.value for code in codes}


class _Sectors:
    async def sectors(self, codes):
        return {code: "汽车零部件" for code in codes}


class _Days:
    def __init__(self, value: int = 3) -> None:
        self.value = value
        self.calls: list[tuple[list[str], date]] = []

    async def days(self, codes, trade_date):
        self.calls.append((list(codes), trade_date))
        return {code: self.value for code in codes}


def _payload(
    rows: list[dict[str, Any]], *, page: int = 1, pages: int = 1, total: int | None = None
):
    return {
        "status_code": 0,
        "data": {
            "page": {
                "limit": 200,
                "total": len(rows) if total is None else total,
                "count": pages,
                "page": page,
            },
            "info": rows,
        },
    }


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _adapter(handler, **kwargs) -> ThsPoolAdapter:
    return ThsPoolAdapter(
        _client(handler),
        amount_lookup=kwargs.pop("amount_lookup", _Amounts()),
        sector_lookup=kwargs.pop("sector_lookup", _Sectors()),
        days_lookup=kwargs.pop("days_lookup", _Days()),
        page_delay=0.0,
        **kwargs,
    )


def _router(ports: dict[str, object]) -> SourceRouter:
    """只留 `ports` 里给了适配器的源（其它源 `port_for` 返回 None → 被过滤）。"""
    health = InMemorySourceHealthStore(failure_threshold=3, cooldown_seconds=60.0)
    selector = RouteSelector(
        BuiltinSourceCatalog(),
        health,
        lambda name, capability: ports.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=0.0,
        enabled_capabilities={POOL},
    )
    return SourceRouter(selector, health)


# ---- 解析与单位


@pytest.mark.asyncio
async def test_zt_pool_units_are_raw_price_and_shares() -> None:
    """`latest` 原始价、`turnover_rate` 百分数→比例；**不能 ×1000 也不能 ×100**。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([_ZT_ROW])))

    stocks = await adapter.get_zt_pool(TRADE_DATE)

    assert len(stocks) == 1
    stock = stocks[0]
    assert stock.code == "603270"
    assert stock.name == "金帝股份"
    assert stock.price == Decimal("28.7")  # 不是 28700
    assert stock.change_pct == Decimal("0.1000")  # 10.0038% → 0.1000
    assert stock.turnover_pct == Decimal("0.0802")  # 8.0206% → 0.0802
    assert stock.seal_amount == Decimal("36804880.0")  # 元
    assert stock.float_cap == Decimal("2976668300.0")  # 元
    assert stock.source == "ths"
    assert stock.break_count == 0
    assert stock.first_limit_time is not None
    assert stock.first_limit_time.tzinfo == CN_TZ


@pytest.mark.asyncio
async def test_high_days_value_bit_decoding() -> None:
    """`high_days_value`：低 16 位=统计天数、高 16 位=区间内板数（非连续连板）。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([_ZT_ROW, _ZT_ROW_4D3B])))

    first, second = await adapter.get_zt_pool(TRADE_DATE)

    assert (first.limit_days, first.board_count, first.zt_stat) == (1, 1, "1日1板")
    assert (second.limit_days, second.board_count, second.zt_stat) == (3, 3, "4日3板")


def test_days_parts_handles_null() -> None:
    assert _days_parts(None) is None
    assert _days_parts("") is None
    assert _days_parts(0) is None
    assert _days_parts(65537) == (1, 1)
    assert _days_parts(196612) == (4, 3)


@pytest.mark.asyncio
async def test_amount_and_sector_are_supplemented() -> None:
    """上游没有成交额/行业 → 由补字段钩子填（缺字段不能当 0）。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([_ZT_ROW])))

    stock = (await adapter.get_zt_pool(TRADE_DATE))[0]

    assert stock.amount == Decimal(123456789)
    assert stock.sector == "汽车零部件"
    # 封单额 / 流通市值，与东财 parse_zt_stock 同口径（四位）
    assert stock.seal_ratio == Decimal("0.0124")


@pytest.mark.asyncio
async def test_supplement_failure_degrades_to_none() -> None:
    """补字段失败只丢该字段（None），整池仍然返回。"""

    class _Broken:
        async def amounts(self, codes):
            raise DataUnavailable("腾讯限流")

    adapter = _adapter(
        lambda request: httpx.Response(200, json=_payload([_ZT_ROW])),
        amount_lookup=_Broken(),
    )

    stock = (await adapter.get_zt_pool(TRADE_DATE))[0]

    assert stock.amount is None
    assert stock.sector == "汽车零部件"


@pytest.mark.asyncio
async def test_zb_pool_break_count() -> None:
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([_ZB_ROW])))

    stocks = await adapter.get_zb_pool(TRADE_DATE)

    assert stocks[0].code == "002151"
    assert stocks[0].break_count == 2
    assert stocks[0].amount == Decimal(123456789)


@pytest.mark.asyncio
async def test_dt_pool_days_from_local_history() -> None:
    """跌停池不给连跌天数 → 本地历史累计，调用方要传交易日。"""
    days = _Days(3)
    adapter = _adapter(
        lambda request: httpx.Response(200, json=_payload([_DT_ROW])), days_lookup=days
    )

    stocks = await adapter.get_dt_pool(TRADE_DATE)

    assert stocks[0].days == 3
    assert days.calls == [(["000001"], TRADE_DATE)]


@pytest.mark.asyncio
async def test_zt_pool_does_not_consult_days_lookup() -> None:
    days = _Days()
    adapter = _adapter(
        lambda request: httpx.Response(200, json=_payload([_ZT_ROW])), days_lookup=days
    )

    await adapter.get_zt_pool(TRADE_DATE)

    assert days.calls == []


# ---- 失败与边界


@pytest.mark.asyncio
async def test_empty_pool_is_legal_empty_list() -> None:
    """`allow_empty=True`：上游明确返回 0 行是合法结果（当日无跌停）。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([])))

    assert await adapter.get_dt_pool(TRADE_DATE) == []


@pytest.mark.asyncio
async def test_status_code_error_is_unavailable() -> None:
    adapter = _adapter(lambda request: httpx.Response(200, json={"status_code": 1, "data": None}))

    with pytest.raises(DataUnavailable):
        await adapter.get_zt_pool(TRADE_DATE)


@pytest.mark.asyncio
async def test_malformed_code_is_unavailable() -> None:
    bad = {**_ZT_ROW, "code": "abc"}
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([bad])))

    with pytest.raises(DataUnavailable):
        await adapter.get_zt_pool(TRADE_DATE)


@pytest.mark.asyncio
async def test_http_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    adapter = _adapter(handler, retries=1)

    with pytest.raises(DataUnavailable):
        await adapter.get_zt_pool(TRADE_DATE)


@pytest.mark.asyncio
async def test_sprint_pool_is_not_applicable() -> None:
    """同花顺没有强势股池：显式 `SourceNotApplicable`，不能当上游故障。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([])))

    with pytest.raises(SourceNotApplicable):
        await adapter.get_sprint_pool(TRADE_DATE)


@pytest.mark.asyncio
async def test_pagination_follows_page_count() -> None:
    """按 `data.page.count` 翻页（`limit=200` 是上游上限，不是总行数）。"""
    pages = {
        1: _payload([_ZT_ROW, _ZT_ROW_4D3B], page=1, pages=2, total=3),
        2: _payload([{**_ZT_ROW, "code": "600519"}], page=2, pages=2, total=3),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["date"] == "20261201"
        assert request.url.params["limit"] == "200"
        assert request.headers["Referer"] == "https://data.10jqka.com.cn/market/ztgc/"
        return httpx.Response(200, json=pages[int(request.url.params["page"])])

    adapter = _adapter(handler)

    stocks = await adapter.get_zt_pool(TRADE_DATE)

    assert [stock.code for stock in stocks] == ["603270", "600000", "600519"]


def test_each_pool_hits_its_own_endpoint() -> None:
    assert POOL_URLS["zt"].endswith("/limit_up_pool")
    assert POOL_URLS["zb"].endswith("/open_limit_pool")
    assert POOL_URLS["dt"].endswith("/lower_limit_pool")


# ---- 目录与路由


@pytest.mark.asyncio
async def test_router_serves_pool_with_only_ths_enabled() -> None:
    """P4 验收：其它源全禁用，只留同花顺，POOL_SNAPSHOT 仍能走通完整链路。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([_ZT_ROW])))
    router = _router({"ths": adapter})

    stocks = await router.call(POOL, "get_zt_pool", TRADE_DATE)

    assert [stock.code for stock in stocks] == ["603270"]
    assert {stock.source for stock in stocks} == {"ths"}


@pytest.mark.asyncio
async def test_router_skips_ths_for_sprint_pool() -> None:
    """未声明的 `get_sprint_pool` 不路由到同花顺（不是候选）；只有它时整体不可用。"""
    adapter = _adapter(lambda request: httpx.Response(200, json=_payload([])))
    router = _router({"ths": adapter})

    with pytest.raises(AllSourcesUnavailable):
        await router.call(POOL, "get_sprint_pool", TRADE_DATE)


def test_catalog_declares_pool_for_ths() -> None:
    assert supports_capability("ths", POOL)
    declared = capability_spec("ths", POOL)
    assert declared is not None
    assert declared.equivalence == "partial"
    assert declared.limitations  # partial 必须写清缺什么
    assert set(declared.methods) == {"get_zt_pool", "get_zb_pool", "get_dt_pool"}
    assert "get_sprint_pool" not in declared.methods
    assert declared.allow_empty is True


# ---- 历史回填严格模式（strict_pages / historical）


@pytest.mark.asyncio
async def test_strict_pages_rejects_empty_pool() -> None:
    """历史回填不允许把「0 行」当有效名单（非交易日/上游缺口必须显式失败）。"""
    adapter = _adapter(
        lambda request: httpx.Response(200, json=_payload([])), strict_pages=True
    )

    with pytest.raises(DataUnavailable, match="空池不能作为历史有效名单"):
        await adapter.get_zt_pool(TRADE_DATE)
    # 默认 strict_pages=False 保持旧语义（空池合法）
    assert await _adapter(lambda request: httpx.Response(200, json=_payload([]))).get_zt_pool(
        TRADE_DATE
    ) == []


@pytest.mark.asyncio
async def test_strict_pages_rejects_truncated_total() -> None:
    """首页 total 声明 2 行但只回 1 行（分页截断）→ DataUnavailable，不能当完整历史。"""
    adapter = _adapter(
        lambda request: httpx.Response(200, json=_payload([_ZT_ROW], total=2)),
        strict_pages=True,
    )

    with pytest.raises(DataUnavailable, match="分页不完整"):
        await adapter.get_zt_pool(TRADE_DATE)


@pytest.mark.asyncio
async def test_strict_pages_rejects_duplicate_codes() -> None:
    row = {**_ZT_ROW}
    adapter = _adapter(
        lambda request: httpx.Response(200, json=_payload([row, row])),
        strict_pages=True,
    )

    with pytest.raises(DataUnavailable, match="代码重复"):
        await adapter.get_zt_pool(TRADE_DATE)


@pytest.mark.asyncio
async def test_strict_pages_accepts_complete_multipage() -> None:
    pages = {
        1: _payload([_ZT_ROW], page=1, pages=2, total=2),
        2: _payload([{**_ZT_ROW, "code": "600519"}], page=2, pages=2, total=2),
    }
    adapter = _adapter(
        lambda request: httpx.Response(
            200, json=pages[int(request.url.params["page"])]
        ),
        strict_pages=True,
    )

    stocks = await adapter.get_zt_pool(TRADE_DATE)

    assert [stock.code for stock in stocks] == ["603270", "600519"]


@pytest.mark.asyncio
async def test_historical_factory_does_not_enrich_with_current_values() -> None:
    """historical：严格校验 + 空 lookup，历史补数不能拿今日实时成交额/行业/连跌天数。"""
    adapter = ThsPoolAdapter.historical(
        _client(lambda request: httpx.Response(200, json=_payload([_ZT_ROW]))),
        page_delay=0.0,
    )
    stock = (await adapter.get_zt_pool(TRADE_DATE))[0]

    assert stock.amount is None
    assert stock.sector is None
    assert stock.limit_days == 1  # 仍是原始区间板数（纠偏由 backfill 用例按 kline 做）
