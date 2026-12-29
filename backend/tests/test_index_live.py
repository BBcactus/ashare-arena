"""`/market/indexes` 盘中实时叠加（want-list）与东财指数报价解析。

核心回归：周一盘中的本地最新日线是**上周五已 final** 的行，接口必须补一次实时，
不能因为「所有行都 final」就整组跳过（137 上 v1 的 bug：周一全天停在 11-27）。
全部纯内存（fake repo / fake live），不碰真库与上游。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.marketdata.api import routes
from app.marketdata.application.get_indexes import ListIndexes
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import IndexQuote
from app.marketdata.infrastructure.eastmoney import (
    INDEX_QUOTE_FIELDS,
    INDEX_QUOTE_TTL,
    EastmoneyAdapter,
)
from app.shared.infra.cache import TTLCache
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

MONDAY_OPEN = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)   # 周一盘中
MONDAY_CLOSE = datetime(2026, 11, 30, 15, 30, tzinfo=CN_TZ)  # 周一收盘后
SATURDAY = datetime(2026, 11, 28, 10, 0, tzinfo=CN_TZ)      # 周末
HOLIDAY = datetime(2026, 10, 1, 10, 0, tzinfo=CN_TZ)        # 国庆
FRIDAY = "2026-11-27"
INGESTED = datetime(2026, 11, 27, 8, 0, tzinfo=CN_TZ)


def _bar(trade_date: str, close: str = "3500") -> dict:
    return {
        "code": "sh",
        "trade_date": datetime.fromisoformat(trade_date).date(),
        "open": Decimal(close),
        "high": Decimal(close),
        "low": Decimal(close),
        "close": Decimal(close),
        "change_pct": None,
        "ingested_at": INGESTED,
    }


def _all_cn_bars(trade_date: str, close: str = "3500") -> dict:
    """14 个国内指数都有同一根日线的库，用来把 want-list 缩到「是否该打实时」本身。"""
    return {defn.key: [_bar(trade_date, close)] for defn in index_catalog.index_defs()}


class _Repo:
    def __init__(self, cn=None, overseas=None) -> None:
        self.cn = cn or {}
        self.overseas = overseas or []

    async def latest_index_bars(self, codes):
        return {key: rows for key, rows in self.cn.items() if key in codes}

    async def latest_overseas(self):
        return list(self.overseas)


def _scope(repo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


def _quote(
    secid: str,
    *,
    price: str = "3550",
    prev_close: str = "3500",
    as_of: datetime = MONDAY_OPEN,
    change_pct: str | None = "0.014286",
    source: str = "eastmoney_ulist",
) -> IndexQuote:
    return IndexQuote(
        secid=secid,
        code=secid.split(".", 1)[-1],
        name="上证指数",
        price=Decimal(price),
        change_pct=None if change_pct is None else Decimal(change_pct),
        prev_close=Decimal(prev_close),
        high=Decimal(3560),
        low=Decimal(3480),
        amount=Decimal(1000000),
        as_of=as_of,
        ingested_at=as_of,
        source=source,
    )


class _Live:
    def __init__(self, quotes=None, error: Exception | None = None) -> None:
        self.quotes = quotes or []
        self.error = error
        self.calls: list[list[str]] = []

    async def __call__(self, secids):
        self.calls.append(list(secids))
        if self.error is not None:
            raise self.error
        return {quote.secid: quote for quote in self.quotes if quote.secid in secids}


def _by_key(result, key: str) -> dict:
    return next(
        item
        for section in result.fact["groups"]
        for item in section["items"]
        if item["key"] == key
    )


async def test_monday_overlays_live_even_though_friday_bar_is_final():
    live = _Live([_quote("1.000001")])
    usecase = ListIndexes(
        _scope(_Repo({"sh": [_bar("2026-11-26", "3450"), _bar(FRIDAY)]})), live=live
    )

    result = await usecase.execute("cn", now=MONDAY_OPEN)

    item = _by_key(result, "sh")
    assert item["source"] == "live"
    assert item["final"] is False
    assert item["price"] == 3550.0
    assert item["prev_close"] == 3500.0
    assert item["change"] == 50.0
    assert item["change_pct"] == pytest.approx(0.014286)
    assert item["as_of"] == MONDAY_OPEN.isoformat()
    assert len(live.calls) == 1 and "1.000001" in live.calls[0]


@pytest.mark.parametrize(
    ("now", "trade_date"),
    [
        (MONDAY_CLOSE, FRIDAY),      # 收盘后：下一个会话已收盘
        (SATURDAY, FRIDAY),          # 周末：下一个会话还没来
        (HOLIDAY, "2026-09-30"),     # 节假日：下一个会话 10-09
    ],
)
async def test_no_upstream_calls_when_next_session_has_not_started_or_already_closed(now, trade_date):
    live = _Live([_quote("1.000001")])
    usecase = ListIndexes(_scope(_Repo(_all_cn_bars(trade_date))), live=live)

    result = await usecase.execute("cn", now=now)

    assert live.calls == []
    assert _by_key(result, "sh")["source"] == "db"


async def test_unfinalized_bar_always_asks_for_live():
    live = _Live([_quote("1.000001")])
    # 周一 11:00：库里已有今天这根，但 15:00 前 final=False（半截日线）。
    usecase = ListIndexes(_scope(_Repo(_all_cn_bars("2026-11-30"))), live=live)

    await usecase.execute("cn", now=datetime(2026, 11, 30, 11, 0, tzinfo=CN_TZ))

    assert len(live.calls) == 1


async def test_upstream_failure_falls_back_to_daily_bar():
    live = _Live(error=TimeoutError("upstream down"))
    usecase = ListIndexes(_scope(_Repo({"sh": [_bar(FRIDAY)]})), live=live)

    result = await usecase.execute("cn", now=MONDAY_OPEN)

    item = _by_key(result, "sh")
    assert item["source"] == "db"
    assert item["price"] == 3500.0
    assert item["final"] is True


async def test_suspended_index_is_skipped_without_zeroing_others():
    adapter = object.__new__(EastmoneyAdapter)
    adapter._base = "https://push2.eastmoney.com"
    adapter._get_json = AsyncMock(
        return_value={
            "data": {
                "diff": [
                    {"f2": "3550.12", "f3": "1.23", "f12": "000001", "f13": 1,
                     "f14": "上证指数", "f18": "3507.00", "f124": 1764294000},
                    {"f2": "-", "f3": "-", "f12": "399001", "f13": 0,
                     "f14": "深证成指", "f18": "11000.00", "f124": 0},
                ]
            }
        }
    )

    quotes = await adapter._fetch_index_quotes(["1.000001", "0.399001"])

    assert set(quotes) == {"1.000001"}
    assert quotes["1.000001"].price == Decimal("3550.12")


def test_index_quote_fields_cover_price_change_market_and_clock():
    assert INDEX_QUOTE_FIELDS == "f2,f3,f4,f6,f12,f13,f14,f15,f16,f17,f18,f124"
    quote = EastmoneyAdapter.parse_index_quote(
        {"f2": "3550.12", "f3": "1.23", "f12": "000001", "f13": 1,
         "f14": "上证指数", "f15": "3560", "f16": "3480", "f18": "3507.00",
         "f124": 1764294000},
        ingested_at=INGESTED,
    )
    assert quote.secid == "1.000001"
    assert quote.change_pct == Decimal("0.0123")  # f3 是百分数，÷100 还原成 ratio
    assert quote.prev_close == Decimal("3507.00")
    assert quote.as_of.tzinfo is not None


def test_index_quote_without_price_raises_instead_of_zero():
    with pytest.raises(DataUnavailable):
        EastmoneyAdapter.parse_index_quote(
            {"f2": "-", "f3": "-", "f12": "000001", "f13": 1}, ingested_at=INGESTED
        )


async def test_live_quotes_are_cached_for_ten_seconds():
    adapter = object.__new__(EastmoneyAdapter)
    adapter._base = "https://push2.eastmoney.com"
    adapter._cache = TTLCache()
    adapter._get_json = AsyncMock(
        return_value={"data": {"diff": [
            {"f2": "3550.12", "f12": "000001", "f13": 1, "f3": "1.23"}]}}
    )

    first = await adapter.get_index_quotes(["1.000001"])
    second = await adapter.get_index_quotes(["1.000001"])

    assert first == second and INDEX_QUOTE_TTL == 10.0
    assert adapter._get_json.await_count == 1


async def test_route_still_returns_200_when_upstream_fails():
    live = _Live(error=TimeoutError("upstream down"))
    app = FastAPI()
    app.include_router(routes.router)
    app.state.marketdata = SimpleNamespace(
        get_quote=object(),
        list_indexes=ListIndexes(_scope(_Repo({"sh": [_bar(FRIDAY)]})), live=live),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/market/indexes", params={"group": "cn"})

    assert response.status_code == 200
    payload = response.json()["data"]["fact"]
    assert payload["groups"][0]["items"][0]["source"] == "db"


def test_index_quote_parses_shenzhen_zero_market_id():
    """深市/北交/中证指数的 f13 是整数 0：`0 or ""` 曾把它当缺失，整行被跳过。

    2026-11-30 现场回归：沪深同批请求只有沪市拿到 live，深市 6 个指数停在上一交易日。
    """
    quote = EastmoneyAdapter.parse_index_quote(
        {"f2": "11067.0", "f3": 2.34, "f12": "399001", "f13": 0,
         "f14": "深证成指", "f18": 10814.02, "f124": 1796009622},
        ingested_at=INGESTED,
    )
    assert quote.secid == "0.399001"
    assert quote.price == Decimal("11067.0")
    # 字符串形式的市场号同样可用
    assert EastmoneyAdapter.parse_index_quote(
        {"f2": "1", "f12": "399001", "f13": "0"}, ingested_at=INGESTED
    ).secid == "0.399001"
    # 脏市场号（停牌行常见 "-"）仍按缺 secid 跳过，不当 0 也不拼出怪 secid
    with pytest.raises(DataUnavailable):
        EastmoneyAdapter.parse_index_quote(
            {"f2": "1", "f12": "399001", "f13": "-"}, ingested_at=INGESTED
        )


async def test_all_fourteen_cn_indices_overlay_live():
    """cn 组 14 个指数盘中缺一不可：任何一只回落日线都算回归。"""
    defs = index_catalog.index_defs()
    live = _Live([_quote(d.secid) for d in defs])
    usecase = ListIndexes(_scope(_Repo(_all_cn_bars(FRIDAY))), live=live)

    result = await usecase.execute("cn", now=MONDAY_OPEN)

    items = result.fact["groups"][0]["items"]
    assert len(items) == 14
    assert [item["key"] for item in items if item["source"] != "live"] == []
    assert {item["trade_date"] for item in items} == {"2026-11-30"}
    assert all(item["final"] is False for item in items)
    assert live.calls == [[d.secid for d in defs]]


async def test_tencent_fallback_reports_coverage_scope_for_unsupported_indices():
    """整组切到腾讯（备源只覆盖 6 个指数）后，其余指数缺报价要写明覆盖范围。"""
    covered = {"sh", "sz", "cyb", "kc50", "bj50", "hs300"}
    quotes = [
        _quote(defn.secid, source="tencent")
        for defn in index_catalog.index_defs()
        if defn.key in covered
    ]
    usecase = ListIndexes(_scope(_Repo(_all_cn_bars(FRIDAY))), live=_Live(quotes))

    result = await usecase.execute("cn", now=MONDAY_OPEN)

    assert _by_key(result, "sh")["source"] == "live"
    assert _by_key(result, "hs300")["live_missing"] is None
    missing = _by_key(result, "sh50")
    assert missing["source"] == "db"
    assert "备源腾讯仅覆盖 6 个指数" in missing["live_missing"]


async def test_primary_source_missing_quote_keeps_plain_reason():
    """主源（东财）个别标的没报价时，不能挂上「备源覆盖」的误导文案。"""
    live = _Live([_quote(index_catalog.get_index("sh").secid)])
    usecase = ListIndexes(_scope(_Repo(_all_cn_bars(FRIDAY))), live=live)

    result = await usecase.execute("cn", now=MONDAY_OPEN)

    assert _by_key(result, "sh50")["live_missing"] == "实时源无该指数报价"


async def test_shenzhen_index_gets_live_through_the_real_batch_parser():
    """深市走完整链路：`ulist.np` 响应（f13=0）→ 解析 → 叠加，必须拿到 live。"""
    adapter = object.__new__(EastmoneyAdapter)
    adapter._base = "https://push2.eastmoney.com"
    adapter._cache = TTLCache()
    adapter._get_json = AsyncMock(
        return_value={"data": {"diff": [
            {"f2": "3655.31", "f12": "000001", "f13": 1, "f18": 3606.49, "f3": 1.35,
             "f124": 1796009649},
            {"f2": "11067.0", "f12": "399001", "f13": 0, "f18": 10814.02, "f3": 2.34,
             "f124": 1796009622},
        ]}}
    )
    usecase = ListIndexes(_scope(_Repo(_all_cn_bars(FRIDAY))), live=adapter.get_index_quotes)

    result = await usecase.execute("cn", now=MONDAY_OPEN)

    assert _by_key(result, "sh")["source"] == "live"
    sz = _by_key(result, "sz")
    assert sz["source"] == "live"
    assert sz["price"] == 11067.0
    assert sz["trade_date"] == "2026-11-30"
