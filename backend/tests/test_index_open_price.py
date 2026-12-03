"""指数报价的 `open`（开盘价）字段回归：f17 才是开盘价，且必须落在当日高低区间内。

2026-11-30 现场：`/market/indexes` 给出 `sh open=3482.38`，低于当日 `low=3592.51`，
物理不可能；而 `/market/index-snapshot` 的 `open=3600.54` 正确。根因不是字段编号
（`f17` 本来就是指数开盘价，`f46` 对指数为 "-"），而是 `ListIndexes._apply_quote`
叠加实时报价时**漏更新 `item["open"]`**，把上一交易日（11-27）的 open 混进今日 OHLC。

守三件事：
1. `parse_index_quote` 用 `f17` 作开盘价（不是个股的 `f46`）；
2. 开盘价必须落在 `[low, high]` 内，越界置 `None` 并告警，绝不拿错误数字冒充；
3. `/market/indexes` 与 `/market/index-snapshot` 对同一报价给出同一个 open，且都在区间内。

全部纯内存（fake repo / fake live），不碰真库与上游。
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_indexes import ListIndexes
from app.marketdata.application.search import GetIndexSnapshot
from app.marketdata.domain.models import IndexQuote
from app.marketdata.infrastructure.eastmoney import (
    INDEX_QUOTE_FIELDS,
    EastmoneyAdapter,
)
from app.shared.kernel.time import CN_TZ

MONDAY_OPEN = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)  # 周一盘中（在 9:15–15:30 窗口内）
FRIDAY = date(2026, 11, 27)
INGESTED = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)

# 2026-11-30 14:2x 实时抓到的 14 个中国指数 ulist 样本：
# (f13 市场, f12 代码, f2 现价, f15 高, f16 低, f17 开, f18 昨收)
REAL_CN_SAMPLES = [
    ("1", "000001", "3663.24", "3671.34", "3592.51", "3600.54", "3606.49"),
    ("0", "399001", "11169.19", "11169.85", "10708.01", "10853.29", "10814.02"),
    ("0", "399006", "2555.35", "2555.88", "2392.07", "2442.59", "2443.96"),
    ("1", "000688", "1427.57", "1429.48", "1332.43", "1353.14", "1346.25"),
    ("0", "899050", "903.52", "903.52", "837.02", "850.01", "851.79"),
    ("1", "000300", "4111.33", "4118.92", "4026.77", "4051.88", "4063.06"),
    ("1", "000016", "2845.79", "2859.78", "2815.45", "2819.13", "2834.68"),
    ("1", "000905", "6576.66", "6577.28", "6296.06", "6366.08", "6313.63"),
    ("1", "000852", "6278.90", "6279.40", "5982.97", "6035.92", "5982.91"),
    ("1", "000510", "4947.78", "4950.65", "4813.19", "4852.48", "4853.29"),
    ("0", "399673", "2561.82", "2562.41", "2389.01", "2449.46", "2452.52"),
    ("0", "399330", "4773.31", "4773.79", "4593.01", "4664.33", "4666.60"),
    ("0", "399005", "7016.74", "7021.25", "6766.60", "6853.83", "6786.58"),
    ("2", "930050", "1607.03", "1610.42", "1584.06", "1592.19", "1598.98"),
]


def _ulist_row(market, code, price, high, low, open_, prev_close, *, f46="-"):
    """构造一行 ulist.np/get 返回（字段编号见 INDEX_QUOTE_FIELDS）。"""
    return {
        "f12": code,
        "f13": market,
        "f14": "指数",
        "f2": price,
        "f15": high,
        "f16": low,
        "f17": open_,
        "f18": prev_close,
        "f3": None,
        "f4": None,
        "f6": "1000000",
        "f124": int(MONDAY_OPEN.timestamp()),
        "f46": f46,
    }


def test_index_quote_fields_fetch_f17_not_f46():
    """指数开盘价字段是 f17；f46 是个股（stock/get）的开盘价，对指数为 "-"。"""
    assert "f17" in INDEX_QUOTE_FIELDS.split(",")
    assert "f46" not in INDEX_QUOTE_FIELDS.split(",")


def test_parse_index_quote_uses_f17_as_open():
    """构造 f17=正确开盘价、f46 为错值（"-"）的样本，断言 open 取 f17。"""
    row = _ulist_row("1", "000001", "3663.24", "3671.34", "3592.51", "3600.54", "3606.49")
    quote = EastmoneyAdapter.parse_index_quote(row, ingested_at=INGESTED)
    assert quote.open == Decimal("3600.54")
    assert quote.high == Decimal("3671.34")
    assert quote.low == Decimal("3592.51")
    assert quote.low <= quote.open <= quote.high


def test_parse_index_quote_rejects_open_outside_high_low(caplog):
    """开盘价越界（低于当日最低）视为不可信：置 None 并记一条告警日志。"""
    # 模拟 2026-11-30 现场：open=3482.38 低于 low=3592.51
    row = _ulist_row("1", "000001", "3663.24", "3671.34", "3592.51", "3482.38", "3606.49")
    with caplog.at_level(logging.WARNING, logger="app.marketdata.infrastructure.eastmoney"):
        quote = EastmoneyAdapter.parse_index_quote(row, ingested_at=INGESTED)
    assert quote.open is None
    assert any("开盘价越界" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("sample", REAL_CN_SAMPLES, ids=[s[1] for s in REAL_CN_SAMPLES])
def test_real_cn_samples_open_within_high_low(sample):
    """14 个今日实测中国指数样本：open 要么缺失，要么落在当日 [low, high] 内。"""
    row = _ulist_row(*sample)
    quote = EastmoneyAdapter.parse_index_quote(row, ingested_at=INGESTED)
    assert quote.open is not None, f"{sample[1]} 开盘价不该缺失"
    assert quote.low <= quote.open <= quote.high


# ------------------------------------------------- 两个接口一致性


def _cn_bar(code: str, day: date, close: str, open_: str, high: str, low: str) -> dict:
    return {
        "code": code,
        "trade_date": day,
        "open": Decimal(open_),
        "high": Decimal(high),
        "low": Decimal(low),
        "close": Decimal(close),
        "change_pct": None,
        "ingested_at": INGESTED,
    }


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


class _Live:
    def __init__(self, quotes) -> None:
        self.quotes = quotes
        self.calls: list[list[str]] = []

    async def __call__(self, secids):
        self.calls.append(list(secids))
        return {q.secid: q for q in self.quotes if q.secid in secids}


def _by_key(result, key: str) -> dict:
    return next(
        item
        for section in result.fact["groups"]
        for item in section["items"]
        if item["key"] == key
    )


async def test_indexes_and_snapshot_share_same_open():
    """同一批实时报价下，`/market/indexes` 与 `/market/index-snapshot` 的 open 必须相同且在区间内。"""
    # 库里是上周五（11-27）的日线，open 是**上一交易日**的开盘价（会混进今日 OHLC 的错值来源）。
    friday_bar = {
        "sh": [_cn_bar("sh", FRIDAY, "3606.49", "3482.38", "3610.72", "3467.41")],
        "sz": [_cn_bar("sz", FRIDAY, "10814.02", "10121.14", "10850.00", "10750.00")],
    }
    live_quotes = [
        IndexQuote(
            secid="1.000001",
            code="000001",
            name="上证指数",
            price=Decimal("3663.24"),
            change_pct=Decimal("0.015715"),
            prev_close=Decimal("3606.49"),
            high=Decimal("3671.34"),
            low=Decimal("3592.51"),
            amount=Decimal(1000000),
            as_of=MONDAY_OPEN,
            ingested_at=MONDAY_OPEN,
            open=Decimal("3600.54"),
        ),
        IndexQuote(
            secid="0.399001",
            code="399001",
            name="深证成指",
            price=Decimal("11169.19"),
            change_pct=Decimal("0.032837"),
            prev_close=Decimal("10814.02"),
            high=Decimal("11169.85"),
            low=Decimal("10708.01"),
            amount=Decimal(1000000),
            as_of=MONDAY_OPEN,
            ingested_at=MONDAY_OPEN,
            open=Decimal("10853.29"),
        ),
    ]

    indexes_result = await ListIndexes(_scope(_Repo(cn=friday_bar)), live=_Live(live_quotes)).execute(
        "cn", now=MONDAY_OPEN
    )
    snapshot_result = await GetIndexSnapshot(
        _scope(_Repo(cn=friday_bar)), live=_Live(live_quotes)
    ).execute(now=MONDAY_OPEN)

    snap_by_key = {item["key"]: item for item in snapshot_result.fact["indexes"]}
    for key, expected_open in (("sh", 3600.54), ("sz", 10853.29)):
        index_item = _by_key(indexes_result, key)
        snap_item = snap_by_key[key]
        assert index_item["source"] == "live"
        assert snap_item["source"] == "live"
        # 两个接口给出同一个开盘价
        assert index_item["open"] == snap_item["open"] == expected_open
        # 且落在当日高低区间内
        assert index_item["low"] <= index_item["open"] <= index_item["high"]
        assert snap_item["low"] <= snap_item["open"] <= snap_item["high"]


async def test_snapshot_missing_live_open_uses_only_same_day_bar():
    today = MONDAY_OPEN.date()
    friday = _cn_bar("sh", FRIDAY, "3606.49", "3482.38", "3610.72", "3467.41")
    current = _cn_bar("sh", today, "3650", "3600.54", "3671.34", "3592.51")
    quote = IndexQuote(secid="1.000001", code="000001", name="上证指数", price=Decimal("3663.24"),
        prev_close=Decimal("3606.49"), change_pct=None, high=None, low=None, open=None,
        amount=None, as_of=MONDAY_OPEN, ingested_at=MONDAY_OPEN)
    for rows, expected in (([friday, current], 3600.54), ([friday], None)):
        result = await GetIndexSnapshot(_scope(_Repo(cn={"sh": rows})), live=_Live([quote])).execute(now=MONDAY_OPEN)
        item = next(row for row in result.fact["indexes"] if row["key"] == "sh")
        assert item["open"] == expected
        assert item["source"] == "live"
        # 替换同日行而非追加，涨跌额仍以昨天收盘为基准。
        assert item["change"] == 56.75


async def test_snapshot_does_not_overlay_yesterday_grace_quote():
    friday = _cn_bar("sh", FRIDAY, "3606.49", "3482.38", "3610.72", "3467.41")
    old = datetime(2026, 11, 27, 15, 0, tzinfo=CN_TZ)
    quote = IndexQuote(secid="1.000001", code="000001", name="上证指数", price=Decimal("3606.49"),
        prev_close=None, change_pct=None, high=None, low=None, amount=None,
        as_of=old, ingested_at=old, open=None)
    result = await GetIndexSnapshot(_scope(_Repo(cn={"sh": [friday]})), live=_Live([quote])).execute(now=MONDAY_OPEN)
    item = next(row for row in result.fact["indexes"] if row["key"] == "sh")
    assert item["source"] == "db" and item["stale"]
    assert item["as_of"] == "2026-11-27"
