"""指数目录与三个新读接口（A0–A3）的契约测试。

守四件事：
1. 目录是唯一来源：key/secid 唯一、`secid_for_index` 认 `2.` 前缀（中证A50 `2.930050`）、
   每个标的都有收盘判定（否则 `is_final` 会晚到次日 05:00）；
2. 旧快照集合不变：国内 6 个、外盘 10 个（`test_watch_subjects` 还盯着 agent 目标）；
3. `/market/indexes` 缺数据返回 200 + `available=false` + gap，不 500、不填 0；
4. `/market/index/{key}/minute` 国内返回分钟线，外盘返回「只提供日线」的 gap。

全部纯内存（fake repo / fake port），不碰真库。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_index_minute import GetIndexMinuteBars
from app.marketdata.application.get_indexes import ListIndexes
from app.marketdata.application.get_quote import GetIndexKline
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import Kline, MinuteBar
from app.marketdata.infrastructure.eastmoney import INDEX_SECIDS, secid_for_index
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 23, 16, 0, tzinfo=CN_TZ)
INGESTED = datetime(2026, 11, 23, 8, 0, tzinfo=CN_TZ)


def _cn_bar(code: str, day: date, close: str) -> dict:
    return {
        "code": code,
        "trade_date": day,
        "open": Decimal(close),
        "high": Decimal(close),
        "low": Decimal(close),
        "close": Decimal(close),
        "change_pct": None,
        "ingested_at": INGESTED,
    }


def _overseas_row(secid: str, day: date, close: str, prev: str | None) -> dict:
    return {
        "secid": secid,
        "us_date": day,
        "open": Decimal(close),
        "high": Decimal(close),
        "low": Decimal(close),
        "close": Decimal(close),
        "volume": 1,
        "amount": Decimal(1),
        "prev_close": None if prev is None else Decimal(prev),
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

    async def overseas_bars(self, secids, *, count=1):
        rows = [row for row in self.overseas if row["secid"] in secids]
        return {secid: [row for row in rows if row["secid"] == secid][-count:] for secid in secids}


def _scope(repo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


class _MinutePort:
    def __init__(self, bars=None) -> None:
        self.bars = bars or []
        self.calls: list[tuple] = []

    async def get_index_minute_bars(self, index, *, klt=1, count=240):
        self.calls.append((index, klt, count))
        return self.bars


class _KlinePort:
    def __init__(self, bars=None) -> None:
        self.bars = bars or []

    async def get_index_kline(self, index, count=120, adjust="none", *, period="1d"):
        return self.bars


# ------------------------------------------------------------------ 目录 (A0)

def test_catalog_keys_and_secids_are_unique():
    keys = [item.key for item in index_catalog.all_indexes()]
    secids = [item.secid for item in index_catalog.all_indexes()]
    assert len(keys) == len(set(keys))
    assert len(secids) == len(set(secids))
    assert len(index_catalog.index_defs()) == 14
    assert len(index_catalog.overseas_defs()) == 21


def test_catalog_groups_and_close_at_are_complete():
    for item in index_catalog.all_indexes():
        assert item.groups, item.key
        for group in item.groups:
            assert group in index_catalog.GROUPS, item.key
        # 每个标的都要有收盘判定，否则 is_final 会晚到次日 05:00。
        assert item.close_at is not None, item.key
        assert index_catalog.close_moment(item, date(2026, 11, 23)) is not None


def test_snapshot_sets_stay_at_legacy_sizes():
    cn = index_catalog.snapshot_labels("index_kline")
    overseas = index_catalog.snapshot_labels("overseas_kline")
    assert list(cn) == ["sh", "sz", "cyb", "kc50", "bj50", "hs300"]
    assert len(overseas) == 10
    assert list(overseas)[:2] == ["100.DJIA", "100.NDX"]


def test_secid_for_index_supports_2_prefix_and_catalog_keys():
    assert secid_for_index("2.930050") == "2.930050"
    assert secid_for_index("sh50") == "1.000016"
    assert secid_for_index("zz1000") == "1.000852"
    assert secid_for_index("100.HSI") == "100.HSI"
    assert secid_for_index("中证A50") == "2.930050"
    assert INDEX_SECIDS["zza50"] == "2.930050"
    assert INDEX_SECIDS["sh"] == "1.000001"
    with pytest.raises(InvalidArgument):
        secid_for_index("not-a-key")


def test_unknown_index_raises_invalid_argument():
    with pytest.raises(InvalidArgument):
        index_catalog.get_index("nope")


# ------------------------------------------------------- /market/indexes (A3.1)

async def test_list_indexes_returns_sections_and_computes_change_pct():
    repo = _Repo(
        cn={
            "sh": [
                _cn_bar("sh", date(2026, 11, 20), "3450"),
                _cn_bar("sh", date(2026, 11, 23), "3500"),
            ]
        },
        overseas=[_overseas_row("100.NDX", date(2026, 11, 21), "20000", "19500")],
    )
    result = await ListIndexes(_scope(repo)).execute("all", now=NOW)

    assert result.fact is not None
    sections = result.fact["groups"]
    assert [section["group"] for section in sections] == list(index_catalog.GROUPS)
    by_key = {
        item["key"]: item for section in sections for item in section["items"]
    }
    assert by_key["sh"]["price"] == 3500.0
    # 接口对外把涨幅收敛到 6 位小数（ratio，不是百分数）。
    assert by_key["sh"]["change_pct"] == pytest.approx(3500 / 3450 - 1, abs=1e-6)
    assert by_key["sh"]["available"] is True
    assert by_key["100.NDX"]["change_pct"] == pytest.approx(20000 / 19500 - 1, abs=1e-6)
    # 没有数据的标的照常出现，price 为 None，缺口进 gap。
    assert by_key["zz500"]["available"] is False
    assert by_key["zz500"]["price"] is None
    assert result.gap is not None and "本地无日线" in result.gap
    assert result.fact["count"] == 2


async def test_list_indexes_single_group_and_unknown_group():
    repo = _Repo()
    result = await ListIndexes(_scope(repo)).execute("cn", now=NOW)
    assert result.fact is not None
    assert [section["group"] for section in result.fact["groups"]] == ["cn"]
    assert len(result.fact["groups"][0]["items"]) == 14

    with pytest.raises(InvalidArgument):
        await ListIndexes(_scope(repo)).execute("us", now=NOW)


# ------------------------------------------------- /market/index/{key}/kline (A3.2)

async def test_index_kline_reads_overseas_table():
    bars = [
        _overseas_row("100.NDX", date(2026, 11, 19), "19000", "18900"),
        _overseas_row("100.NDX", date(2026, 11, 20), "19500", "19000"),
        _overseas_row("100.NDX", date(2026, 11, 21), "20000", "19500"),
    ]
    repo = _Repo(overseas=bars)
    result = await GetIndexKline(_KlinePort(), _scope(repo)).execute("100.NDX", count=2)

    assert result.fact is not None
    assert result.fact["series"] == "overseas_kline"
    assert result.fact["count"] == 2
    assert result.fact["bars"][-1]["trade_date"] == "2026-11-21"
    assert result.fact["bars"][-1]["change_pct"] == pytest.approx(20000 / 19500 - 1, abs=1e-6)
    assert result.fact["bars"][0]["trade_date"] == "2026-11-20"


async def test_index_kline_overseas_period_other_than_daily_returns_gap():
    repo = _Repo(overseas=[_overseas_row("100.NDX", date(2026, 11, 21), "20000", "19500")])
    result = await GetIndexKline(_KlinePort(), _scope(repo)).execute("100.NDX", period="1w")
    assert result.gap is not None and "只有日线" in result.gap


async def test_index_kline_unknown_key_raises():
    with pytest.raises(InvalidArgument):
        await GetIndexKline(_KlinePort(), _scope(_Repo())).execute("nope")


# ------------------------------------------------ /market/index/{key}/minute (A3.3)

def _minute(day: date, hour: int, minute: int, close: str, *, klt: int = 1) -> MinuteBar:
    value = Decimal(close)
    return MinuteBar(
        bar_time=datetime(day.year, day.month, day.day, hour, minute, tzinfo=CN_TZ),
        open=value,
        close=value,
        high=value,
        low=value,
        volume=100,
        amount=Decimal(1000),
        klt=klt,
        source="eastmoney",
        ingested_at=INGESTED,
    )


async def test_index_minute_returns_domestic_bars_with_prev_close():
    day = date(2026, 11, 23)
    port = _MinutePort([_minute(day, 9, 31, "3501"), _minute(day, 9, 32, "3502")])
    kline = _KlinePort(
        [
            Kline(
                code="sh",
                trade_date=date(2026, 11, 20),
                open=Decimal(3400),
                high=Decimal(3400),
                low=Decimal(3400),
                close=Decimal(3400),
                volume=1,
                amount=Decimal(1),
                as_of=NOW,
                ingested_at=INGESTED,
            )
        ]
    )
    result = await GetIndexMinuteBars(port, kline, None, None).execute("sh", now=NOW)

    assert result.fact is not None
    assert result.fact["count"] == 2
    assert result.fact["prev_close"] == 3400.0
    assert result.fact["trade_date"] == day.isoformat()
    assert port.calls == [("sh", 1, 240)]


async def test_index_minute_overseas_returns_gap():
    result = await GetIndexMinuteBars(_MinutePort(), _KlinePort(), None, None).execute(
        "100.HSI", now=NOW
    )
    assert result.gap is not None and "只提供日线" in result.gap
    assert result.fact is not None and result.fact["bars"] == []


async def test_index_minute_invalid_granularity_and_missing_trade_date():
    with pytest.raises(InvalidArgument):
        await GetIndexMinuteBars(_MinutePort(), _KlinePort(), None, None).execute(
            "sh", granularity=3, now=NOW
        )

    port = _MinutePort([_minute(date(2026, 11, 23), 9, 31, "3501")])
    result = await GetIndexMinuteBars(port, _KlinePort(), None, None).execute(
        "sh", trade_date=date(2026, 11, 20), now=NOW
    )
    assert result.gap is not None and "上游没有" in result.gap
