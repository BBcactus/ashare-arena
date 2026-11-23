"""历史日期读库：15 天前的涨停池/天梯由本地库出数；库缺该日**不回源**，报缺口（纯内存）。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_snapshot import GetLimitUpLadder, GetZtPool
from app.marketdata.domain.models import ZtStock
from app.marketdata.infrastructure.db_snapshot import LockedFirstSnapshot
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable, LocalDataMissing
from app.shared.kernel.time import CN_TZ

HISTORICAL = date(2026, 11, 2)


def _stock(code: str, name: str, *, days: int, price: str, seal_ratio: str) -> ZtStock:
    at = datetime(2026, 11, 2, 15, 5, tzinfo=CN_TZ)
    return ZtStock(
        code=code,
        name=name,
        first_limit_time=at,
        last_limit_time=at,
        break_count=0,
        seal_amount=Decimal(1_000_000),
        turnover_pct=Decimal("0.0800"),
        limit_days=days,
        as_of=at,
        ingested_at=at,
        source="db",
        price=Decimal(price),
        change_pct=Decimal("0.1000"),
        sector="软件开发",
        board_count=days,
        seal_ratio=Decimal(seal_ratio),
    )


class FakeDb:
    def __init__(self, rows: list[ZtStock], error: Exception | None = None) -> None:
        self.rows = rows
        self.error = error
        self.calls: list[date] = []

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        self.calls.append(trade_date)
        if self.error:
            raise self.error
        return self.rows

    async def get_zb_pool(self, trade_date: date):
        raise DataUnavailable("no zb")

    async def get_dt_pool(self, trade_date: date):
        raise DataUnavailable("no dt")


class FakeLive:
    def __init__(self, rows: list[ZtStock]) -> None:
        self.rows = rows
        self.calls: list[date] = []

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        self.calls.append(trade_date)
        return self.rows

    async def get_zb_pool(self, trade_date: date):
        return []

    async def get_dt_pool(self, trade_date: date):
        return []


class FakeCalendar:
    def __init__(self, days: list[date]) -> None:
        self._cal = TradingCalendar.from_dates(days)

    async def get_calendar(self) -> TradingCalendar:
        return self._cal

    async def refresh(self) -> TradingCalendar:
        return self._cal


async def test_historical_date_reads_local_db_not_upstream():
    db_rows = [_stock("600148", "长春一东", days=3, price="19.700", seal_ratio="0.0200")]
    db = FakeDb(db_rows)
    live = FakeLive([])
    port = LockedFirstSnapshot(db, live)

    rows = await port.get_zt_pool(HISTORICAL)

    assert [row.name for row in rows] == ["长春一东"]
    assert db.calls == [HISTORICAL]
    assert live.calls == []


async def test_missing_historical_day_reports_gap_without_falling_back():
    """2026-11-23 owner 口径（item 117）：定格日库空就报缺口，不在请求里现场回源。

    行情页是轮询的，回源会把「库里缺一天」变成对上游的持续重试；补齐是采集任务的活。
    抛的是 `LocalDataMissing`（`DataUnavailable` 子类），提醒用例别换备用源。
    """
    live_rows = [_stock("003029", "吉大正元", days=4, price="26.610", seal_ratio="0.0300")]
    db = FakeDb([], error=DataUnavailable("本地库没有 2026-11-02 涨停池"))
    live = FakeLive(live_rows)
    port = LockedFirstSnapshot(db, live)

    with pytest.raises(LocalDataMissing) as exc:
        await port.get_zt_pool(HISTORICAL)

    assert "本地库没有 2026-11-02 涨停池" in str(exc.value)
    assert db.calls == [HISTORICAL]
    assert live.calls == []


async def test_historical_ladder_buckets_by_board_count_with_real_fields():
    rows = [
        _stock("003029", "吉大正元", days=4, price="26.610", seal_ratio="0.0300"),
        _stock("002724", "海洋王", days=3, price="9.260", seal_ratio="0.0200"),
        _stock("600860", "京城股份", days=3, price="9.570", seal_ratio="0.0100"),
    ]
    pool = GetZtPool(LockedFirstSnapshot(FakeDb(rows), FakeLive([])), FakeCalendar([HISTORICAL]))

    result = await GetLimitUpLadder(pool).execute(HISTORICAL)

    assert result.gap is None
    assert result.fact["trade_date"] == "2026-11-02"
    assert result.fact["count"] == 3
    assert [item["days"] for item in result.fact["ladder"]] == [4, 3]
    top = result.fact["ladder"][1]["stocks"]
    # 同板数按封单比降序：海洋王 0.02 > 京城股份 0.01
    assert [stock["name"] for stock in top] == ["海洋王", "京城股份"]
    assert top[0]["price"] == "9.260"
    assert top[0]["sector"] == "软件开发"
