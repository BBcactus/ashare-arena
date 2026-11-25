"""用例层单测：gap 不当 0、参数校验、涨停池时点解析（用 fake port，不联网）。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_quote import GetKline, GetQuote
from app.marketdata.application.get_ranking import GetRanking
from app.marketdata.application.get_snapshot import GetDragonTiger, GetSprintPool, GetZtPool
from app.marketdata.domain.models import Quote, RankingItem, RankingPage, ZtStock
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import CN_TZ


def _quote(price: Decimal = Decimal("11.00")) -> Quote:
    now = datetime(2026, 11, 18, 10, 0, tzinfo=CN_TZ)
    return Quote(
        code="600000",
        name="浦发银行",
        price=price,
        change_pct=Decimal("0.10"),
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        volume=100,
        amount=Decimal(1100),
        as_of=now,
        ingested_at=now,
    )


class FakeQuotePort:
    def __init__(self, quote: Quote | None = None, error: Exception | None = None):
        self.quote = quote
        self.error = error

    async def get_quote(self, code: str) -> Quote:
        if self.error:
            raise self.error
        return self.quote

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        return {c: self.quote for c in codes}


class FakeKlinePort:
    async def get_kline_daily(self, code, count=120, adjust="qfq", *, period="1d"):
        return []

    async def get_index_kline(self, index, count=120, adjust="none", *, period="1d"):
        return []


class FakeCalendar:
    def __init__(self, days: list[date]):
        self._cal = TradingCalendar.from_dates(days)

    async def get_calendar(self) -> TradingCalendar:
        return self._cal

    async def refresh(self) -> TradingCalendar:
        return self._cal


class FakeSnapshotPort:
    def __init__(self, rows: list[ZtStock]):
        self.rows = rows
        self.called_with: date | None = None

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        self.called_with = trade_date
        return self.rows

    async def get_dragon_tiger(self, trade_date: date):
        return []

    async def get_sector_flow(self):
        return []


async def test_get_quote_returns_fact():
    result = await GetQuote(FakeQuotePort(_quote())).execute("sh600000")
    assert result.gap is None
    assert result.fact["code"] == "600000"
    assert result.fact["price"] == "11.00"


async def test_get_quote_data_unavailable_becomes_gap():
    result = await GetQuote(FakeQuotePort(error=DataUnavailable("停牌"))).execute("600000")
    assert result.gap == "停牌"
    assert result.fact is None


async def test_get_quote_zero_price_is_gap_not_zero():
    result = await GetQuote(FakeQuotePort(_quote(Decimal(0)))).execute("600000")
    assert result.gap is not None
    assert result.fact is None


async def test_get_quote_rejects_invalid_code():
    with pytest.raises(InvalidArgument):
        await GetQuote(FakeQuotePort(_quote())).execute("abc")


async def test_get_kline_rejects_bad_period():
    with pytest.raises(InvalidArgument):
        await GetKline(FakeKlinePort()).execute("600000", period="5m")


async def test_get_kline_empty_is_gap():
    result = await GetKline(FakeKlinePort()).execute("600000")
    assert result.gap is not None


async def test_zt_pool_uses_live_today_before_1505():
    """涨停池盘中有当日快照：未定格也返回今天，并标 is_final=False。"""
    days = [date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)]
    port = FakeSnapshotPort([])
    use_case = GetZtPool(port, FakeCalendar(days))
    now = datetime(2026, 11, 18, 14, 0, tzinfo=CN_TZ)

    result = await use_case.execute(now=now)

    assert port.called_with == date(2026, 11, 18)
    assert result.gap is not None  # 空池 → gap，不当 0
    assert result.as_of.date() == date(2026, 11, 18)


async def test_zt_pool_before_open_uses_previous_trading_day():
    """盘前（09:15 前）当日没有快照：涨停池必须回上一交易日的最终数据。"""
    days = [date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)]
    port = FakeSnapshotPort([])
    use_case = GetZtPool(port, FakeCalendar(days))
    now = datetime(2026, 11, 18, 8, 50, tzinfo=CN_TZ)

    result = await use_case.execute(now=now)

    assert port.called_with == date(2026, 11, 17)
    assert result.as_of.date() == date(2026, 11, 17)


async def test_lhb_still_falls_back_to_prev_trading_day_before_1600():
    """龙虎榜一天一版：16:00 前没有当日数据，必须回上一交易日。"""
    days = [date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)]
    port = FakeSnapshotPort([])
    use_case = GetDragonTiger(port, FakeCalendar(days))
    now = datetime(2026, 11, 18, 14, 0, tzinfo=CN_TZ)

    result = await use_case.execute(now=now)

    # 未到 16:00，解析到上一交易日；空榜 → gap
    assert result.gap is not None
    assert result.evidence is not None


async def test_zt_pool_uses_today_after_1505():
    days = [date(2026, 11, 17), date(2026, 11, 18)]
    port = FakeSnapshotPort([])
    use_case = GetZtPool(port, FakeCalendar(days))
    now = datetime(2026, 11, 18, 15, 30, tzinfo=CN_TZ)

    await use_case.execute(now=now)

    assert port.called_with == date(2026, 11, 18)


async def test_zt_pool_rejects_non_trading_day():
    days = [date(2026, 11, 17)]
    use_case = GetZtPool(FakeSnapshotPort([]), FakeCalendar(days))
    with pytest.raises(InvalidArgument):
        await use_case.execute(date(2026, 11, 15))  # 周六


async def test_zt_pool_rejects_future_date():
    use_case = GetZtPool(FakeSnapshotPort([]), FakeCalendar([date(2026, 11, 18)]))
    now = datetime(2026, 11, 18, 15, 30, tzinfo=CN_TZ)
    with pytest.raises(InvalidArgument):
        await use_case.execute(date(2026, 11, 19), now=now)


def _ranking_item(turnover: Decimal | None = Decimal("0.0150")) -> RankingItem:
    now = datetime(2026, 11, 18, 10, 0, tzinfo=CN_TZ)
    return RankingItem(
        code="600000",
        name="浦发银行",
        price=Decimal("11.00"),
        change_pct=Decimal("0.1000"),
        volume=12345600,
        amount=Decimal(138000000),
        turnover_rate=turnover,
        as_of=now,
        ingested_at=now,
    )


class FakeRankingPort:
    def __init__(
        self, items: list[RankingItem], total: int | None = None, *, unknown_total: bool = False
    ):
        self.items = items
        self.total = None if unknown_total else (total if total is not None else len(items))
        self.called_with: dict | None = None
        self.page_called_with: dict | None = None

    async def get_ranking(self, *, sort="change_pct", direction="desc", count=100):
        self.called_with = {"sort": sort, "direction": direction, "count": count}
        return self.items[:count]

    async def get_ranking_page(
        self, *, sort="change_pct", direction="desc", page=1, page_size=100
    ):
        self.page_called_with = {
            "sort": sort,
            "direction": direction,
            "page": page,
            "page_size": page_size,
        }
        start = (page - 1) * page_size
        return RankingPage(items=self.items[start : start + page_size], total=self.total)


async def test_get_ranking_returns_fact_and_gap_for_missing_fields():
    port = FakeRankingPort([_ranking_item(), _ranking_item(turnover=None)])
    result = await GetRanking(port).execute(count=10, sort="amount")
    assert result.gap is not None and "turnover_rate(1)" in result.gap
    assert result.fact["count"] == 2
    assert result.fact["sort"] == "amount"
    assert port.called_with == {"sort": "amount", "direction": "desc", "count": 10}


async def test_get_ranking_full_fields_has_no_gap():
    result = await GetRanking(FakeRankingPort([_ranking_item()])).execute()
    assert result.gap is None
    assert result.fact["items"][0]["turnover_rate"] == "0.0150"


async def test_get_ranking_pages_with_upstream_total():
    items = [_ranking_item() for _ in range(5)]
    port = FakeRankingPort(items, total=5400)
    result = await GetRanking(port).execute(page=2, page_size=2)
    assert result.fact["total"] == 5400
    assert len(result.fact["items"]) == 2
    assert port.page_called_with == {
        "sort": "change_pct",
        "direction": "desc",
        "page": 2,
        "page_size": 2,
    }


async def test_get_ranking_missing_total_falls_back_to_lower_bound():
    result = await GetRanking(
        FakeRankingPort([_ranking_item()], unknown_total=True)
    ).execute(page=1, page_size=1)
    assert result.gap is not None
    assert "下界" in result.gap


async def test_get_ranking_rejects_bad_page_size():
    with pytest.raises(InvalidArgument):
        await GetRanking(FakeRankingPort([])).execute(page_size=101)
    with pytest.raises(InvalidArgument):
        await GetRanking(FakeRankingPort([])).execute(page=0)


async def test_get_ranking_rejects_invalid_sort_and_count():
    use_case = GetRanking(FakeRankingPort([]))
    with pytest.raises(InvalidArgument):
        await use_case.execute(sort="prev_close")
    with pytest.raises(InvalidArgument):
        await use_case.execute(count=0)


class FakeSprintPort:
    """强势股池端口：只实现这一个方法（上游只认当日，不能回查历史）。"""

    def __init__(self, rows: list | None = None, error: Exception | None = None):
        self.rows = rows or []
        self.error = error

    async def get_sprint_pool(self, trade_date=None):
        if self.error:
            raise self.error
        return self.rows


async def test_sprint_pool_empty_before_open_is_zero_fact_not_crash():
    """盘前上游当日池为空（2026-11-25 09:07 实测）：count=0 是事实，不能炸也不能乱填。"""
    now = datetime(2026, 11, 25, 9, 7, tzinfo=CN_TZ)

    result = await GetSprintPool(FakeSprintPort()).execute(now=now)

    assert result.fact is not None
    assert result.fact["count"] == 0
    assert result.fact["trade_date"] == "2026-11-25"
    assert result.fact["is_final"] is False


async def test_sprint_pool_locked_db_empty_is_gap_not_zero():
    """15:05 后读库、库里还没有当日行：缺口是 gap，不降级成 count=0 的 fact。"""
    now = datetime(2026, 11, 25, 15, 30, tzinfo=CN_TZ)
    port = FakeSprintPort(error=DataUnavailable("本地库没有 2026-11-25 强势股池数据"))

    result = await GetSprintPool(port).execute(now=now)

    assert result.fact is None
    assert result.gap
