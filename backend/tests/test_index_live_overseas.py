"""港股 / 外盘 / 期货外汇的盘中实时叠加。

A 股那套「按交易日历推下一个交易会话」判不了别的市场（休市表不同、还有跨日），
这些用例守的是品种自己的会话窗口 + 上游 `f124` 时间戳两道闸：

1. 会话窗口（`index_catalog.is_session_open`）决定要不要问上游；
2. 报价时间戳（`f124` → `quote.as_of`）必须晚于库里那根日线的收盘时刻，且不能
   属于上一个交易会话，才允许标 `source="live"`。

跨日重点：美股收盘落在中国时间的次日凌晨，`trade_date` 必须按标的所在时区算，
不能拿北京日期顶替。全部纯内存（fake repo / fake live），不碰真库与上游。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.marketdata.api import routes
from app.marketdata.application.get_indexes import ListIndexes
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import IndexQuote
from app.shared.kernel.time import CN_TZ, now_cn

FRIDAY = "2026-11-27"
INGESTED = datetime(2026, 11, 27, 8, 0, tzinfo=CN_TZ)

MONDAY_1100 = datetime(2026, 11, 30, 11, 0, tzinfo=CN_TZ)   # 港股/日股盘中，美股未开
MONDAY_1030 = datetime(2026, 11, 30, 10, 30, tzinfo=CN_TZ)  # 港股早盘
MONDAY_1700 = datetime(2026, 11, 30, 17, 0, tzinfo=CN_TZ)   # 港股收盘后
MONDAY_1800 = datetime(2026, 11, 30, 18, 0, tzinfo=CN_TZ)   # 港股收盘后
MONDAY_2300 = datetime(2026, 11, 30, 23, 0, tzinfo=CN_TZ)   # 冬令美东 10:00，美股盘中
MONDAY_0800 = datetime(2026, 11, 30, 8, 0, tzinfo=CN_TZ)    # 冬令美东前一天 19:00，美股未开
TUESDAY_0300 = datetime(2026, 12, 1, 3, 0, tzinfo=CN_TZ)    # 冬令美东周一 14:00
SUMMER_MONDAY_2200 = datetime(2026, 7, 6, 22, 0, tzinfo=CN_TZ)  # 夏令美东 10:00
SATURDAY_0300 = datetime(2026, 11, 28, 3, 0, tzinfo=CN_TZ)  # 周五夜盘，期货还在走
SUNDAY_2300 = datetime(2026, 11, 29, 23, 0, tzinfo=CN_TZ)   # 周一开盘前，期货未开


def _overseas_row(secid: str, day: str, close: str = "26000", prev: str = "25800") -> dict:
    return {
        "secid": secid,
        "us_date": datetime.fromisoformat(day).date(),
        "open": Decimal(close),
        "high": Decimal(close),
        "low": Decimal(close),
        "close": Decimal(close),
        "volume": 100,
        "amount": Decimal(1000000),
        "prev_close": Decimal(prev),
        "change_pct": None,
        "ingested_at": INGESTED,
    }


def _overseas_rows(group: str, day: str, close: str = "26000") -> list[dict]:
    """整组指数都有同一根日线：缺行会进 want-list，会让「没打上游」的断言失效。"""
    return [_overseas_row(defn.secid, day, close) for defn in index_catalog.group_defs(group)]


class _Repo:
    def __init__(self, overseas=None) -> None:
        self.overseas = overseas or []

    async def latest_index_bars(self, codes):
        return {}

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
    price: str = "26500",
    prev_close: str = "26000",
    as_of: datetime = MONDAY_1100,
    change_pct: str | None = None,
) -> IndexQuote:
    return IndexQuote(
        secid=secid,
        code=secid.split(".", 1)[-1],
        name="测试指数",
        price=Decimal(price),
        change_pct=None if change_pct is None else Decimal(change_pct),
        prev_close=Decimal(prev_close),
        high=Decimal(price),
        low=Decimal(price),
        amount=Decimal(1000000),
        as_of=as_of,
        ingested_at=as_of,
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

    @property
    def called(self) -> set[str]:
        return {secid for call in self.calls for secid in call}


def _by_key(result, key: str) -> dict:
    return next(
        item
        for section in result.fact["groups"]
        for item in section["items"]
        if item["key"] == key
    )


def _usecase(overseas, live, clock=now_cn):
    return ListIndexes(_scope(_Repo(overseas)), live=live, clock=clock)


def _route_app(usecase) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    app.state.marketdata = SimpleNamespace(get_quote=object(), list_indexes=usecase)
    return app


async def _route_item(app: FastAPI, key: str = "100.HSI") -> dict:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/market/indexes", params={"group": "hk"})
    assert response.status_code == 200
    return next(
        row
        for row in response.json()["data"]["fact"]["groups"][0]["items"]
        if row["key"] == key
    )


async def test_hk_overlays_live_during_its_own_session():
    live = _Live([_quote("100.HSI")])

    result = await _usecase(_overseas_rows("hk", FRIDAY), live).execute("hk", now=MONDAY_1100)

    item = _by_key(result, "100.HSI")
    assert item["source"] == "live"
    assert item["final"] is False
    assert item["price"] == 26500.0
    assert item["prev_close"] == 26000.0
    assert item["change"] == 500.0
    assert item["change_pct"] == pytest.approx(0.019231)  # 上游没给 f3 时按现价/昨收算
    assert item["trade_date"] == "2026-11-30"  # 港股的交易日就是报价那一刻的香港日期
    assert item["as_of"] == MONDAY_1100.isoformat()
    assert "100.HSI" in live.called


async def test_hk_after_close_keeps_the_daily_bar():
    live = _Live([_quote("100.HSI", as_of=MONDAY_1700)])

    result = await _usecase(_overseas_rows("hk", FRIDAY), live).execute(
        "hk", now=MONDAY_1700
    )

    item = _by_key(result, "100.HSI")
    assert live.calls == []
    assert item["source"] == "db"
    assert item["trade_date"] == FRIDAY
    assert item["final"] is True


async def test_us_overlays_live_at_beijing_night_with_new_york_trade_date():
    live = _Live([_quote("100.DJIA", price="47000", prev_close="46500", as_of=MONDAY_2300)])

    result = await _usecase(_overseas_rows("global", FRIDAY), live).execute(
        "global", now=MONDAY_2300
    )

    item = _by_key(result, "100.DJIA")
    assert item["source"] == "live"
    assert item["price"] == 47000.0
    assert item["trade_date"] == "2026-11-30"  # 纽约 11-30 10:00，不是北京日期推出来的
    assert item["as_of"] == MONDAY_2300.isoformat()
    # 同一时刻日股/港股已收盘，不该被问上游
    assert _by_key(result, "100.N225")["source"] == "db"
    assert _by_key(result, "100.HSI")["source"] == "db"
    assert "100.N225" not in live.called


async def test_us_closed_keeps_previous_session_bar():
    live = _Live([_quote("100.DJIA", as_of=MONDAY_0800)])

    result = await _usecase(_overseas_rows("global", FRIDAY), live).execute(
        "global", now=MONDAY_0800
    )

    item = _by_key(result, "100.DJIA")
    assert "100.DJIA" not in live.called
    assert item["source"] == "db"
    assert item["trade_date"] == FRIDAY  # 北京 08:00 = 纽约 11-29 19:00，仍是上一交易日


async def test_us_session_follows_daylight_saving_time():
    live = _Live(
        [_quote("100.DJIA", price="47000", prev_close="46500", as_of=SUMMER_MONDAY_2200)]
    )

    result = await _usecase(_overseas_rows("global", "2026-07-02"), live).execute(
        "global", now=SUMMER_MONDAY_2200
    )

    item = _by_key(result, "100.DJIA")
    assert item["source"] == "live"  # 夏令 21:30 开盘，北京 22:00 已在盘中
    assert item["trade_date"] == "2026-07-06"


async def test_us_after_beijing_midnight_uses_the_previous_new_york_date():
    """北京周二 03:00 = 纽约周一 14:00：不许把 04:00 收的算成周二。"""
    live = _Live([_quote("100.DJIA", price="47000", prev_close="46500", as_of=TUESDAY_0300)])

    result = await _usecase(_overseas_rows("global", FRIDAY), live).execute(
        "global", now=TUESDAY_0300
    )

    item = _by_key(result, "100.DJIA")
    assert item["source"] == "live"
    assert item["trade_date"] == "2026-11-30"


@pytest.mark.parametrize(
    "quote_as_of",
    [
        datetime(2026, 11, 27, 15, 0, tzinfo=CN_TZ),  # 比日线收盘（16:00）更旧
        datetime(2026, 11, 27, 16, 0, tzinfo=CN_TZ),  # 正好是那根日线的收盘时刻
        datetime(2026, 11, 28, 9, 0, tzinfo=CN_TZ),   # 周末停更的报价（上一会话）
    ],
)
async def test_quote_not_newer_than_daily_bar_is_not_marked_live(quote_as_of):
    live = _Live([_quote("100.HSI", as_of=quote_as_of)])

    result = await _usecase(_overseas_rows("hk", FRIDAY), live).execute("hk", now=MONDAY_1100)

    item = _by_key(result, "100.HSI")
    assert len(live.calls) == 1  # 会话开着，问过上游
    assert item["source"] == "db"
    assert item["price"] == 26000.0
    assert item["trade_date"] == FRIDAY


async def test_continuous_futures_are_live_through_the_weeknight():
    """A50 期指/黄金/离岸人民币近乎连续：周五夜盘（周六凌晨）有报价就算盘中。"""
    live = _Live([_quote("104.CN00Y", price="13000", prev_close="12900", as_of=SATURDAY_0300)])
    rows = _overseas_rows("futures_fx", FRIDAY)

    result = await _usecase(rows, live).execute("futures_fx", now=SATURDAY_0300)

    item = _by_key(result, "104.CN00Y")
    assert item["source"] == "live"
    assert item["trade_date"] == "2026-11-28"
    assert "104.CN00Y" in live.called


async def test_continuous_futures_before_week_open_stay_on_daily_bar():
    live = _Live([_quote("104.CN00Y", as_of=SUNDAY_2300)])
    rows = _overseas_rows("futures_fx", FRIDAY)

    result = await _usecase(rows, live).execute("futures_fx", now=SUNDAY_2300)

    assert live.calls == []
    assert _by_key(result, "104.CN00Y")["source"] == "db"


async def test_japan_lunch_break_is_not_live():
    """北京 11:00 = 东京 12:00，日股午休（11:30–12:30 JST）：窗口关着，不去问上游。"""
    live = _Live([_quote("100.N225", price="41000", prev_close="40800", as_of=MONDAY_1100)])

    result = await _usecase(_overseas_rows("global", FRIDAY), live).execute(
        "global", now=MONDAY_1100
    )

    assert "100.N225" not in live.called
    assert _by_key(result, "100.N225")["source"] == "db"


async def test_overseas_upstream_failure_falls_back_to_daily_bar():
    live = _Live(error=TimeoutError("upstream down"))

    result = await _usecase(_overseas_rows("hk", FRIDAY), live).execute(
        "hk", now=MONDAY_1100
    )

    item = _by_key(result, "100.HSI")
    assert item["source"] == "db"
    assert item["price"] == 26000.0
    assert item["final"] is True


async def test_quote_without_f124_is_taken_as_live_during_session():
    """退化行为锁定：`f124` 缺失时 as_of 退化成采集时刻，无法证明新鲜度，按会话采信。"""
    live = _Live([_quote("133.USDCNH", price="7.05", prev_close="7.10", as_of=MONDAY_1100)])

    result = await _usecase(_overseas_rows("futures_fx", FRIDAY), live).execute(
        "futures_fx", now=MONDAY_1100
    )

    item = _by_key(result, "133.USDCNH")
    assert item["source"] == "live"
    assert item["as_of"] == MONDAY_1100.isoformat()


async def test_route_returns_source_and_as_of_for_overseas_groups():
    """路由不传 `now`：港股盘中走用例的 clock，标 live 并回报价 as_of。"""
    live = _Live([_quote("100.HSI", as_of=MONDAY_1030)])
    app = _route_app(_usecase(_overseas_rows("hk", FRIDAY), live, clock=lambda: MONDAY_1030))

    item = await _route_item(app)

    assert item["source"] == "live"
    assert item["as_of"] == MONDAY_1030.isoformat()
    assert "100.HSI" in live.called


async def test_route_keeps_daily_bar_after_hk_close():
    """港股收盘后同一条路由：会话关着，不碰上游，source 必须是 db。"""
    live = _Live([_quote("100.HSI", as_of=MONDAY_1800)])
    app = _route_app(_usecase(_overseas_rows("hk", FRIDAY), live, clock=lambda: MONDAY_1800))

    item = await _route_item(app)

    assert live.calls == []
    assert item["source"] == "db"
    assert item["trade_date"] == FRIDAY
    assert item["final"] is True
