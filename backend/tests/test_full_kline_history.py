"""历史浏览必须绕开上游 2000 根限制，不得把局部数据冒充全量。"""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.marketdata.application.get_quote import GetIndexKline, GetKline
from app.marketdata.domain.models import Kline
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ


class Upstream:
    async def get_kline_daily(self, *args, **kwargs):
        raise AssertionError("全历史请求不应访问实时上游")

    async def get_index_kline(self, *args, **kwargs):
        raise AssertionError("全历史请求不应访问实时上游")


class History:
    def __init__(self):
        self.bars = [
            Kline(
                code="sh",
                trade_date=date(1990, 12, 19) + timedelta(days=i),
                open=Decimal(1),
                high=Decimal(2),
                low=Decimal(1),
                close=Decimal(2),
                volume=100,
                amount=Decimal(200),
                as_of=datetime(2026, 12, 2, tzinfo=CN_TZ),
                ingested_at=datetime(2026, 12, 2, tzinfo=CN_TZ),
                source="db",
            )
            for i in range(3001)
        ]

    async def get_kline_daily_all(self, code, *, adjust):
        assert code == "002197" and adjust == "qfq"
        return self.bars

    async def get_index_kline_all(self, code, *, adjust):
        assert code == "sh" and adjust == "none"
        return self.bars


@pytest.mark.parametrize("index", [False, True])
async def test_full_history_exceeds_upstream_limit_without_truncation(index):
    history = History()
    use_case = (
        GetIndexKline(Upstream(), history_port=history)
        if index
        else GetKline(Upstream(), history_port=history)
    )
    kwargs = {"now": datetime(2026, 12, 2, 16, tzinfo=CN_TZ)} if index else {}
    result = await use_case.execute("sh" if index else "002197", count=40, full_history=True, **kwargs)
    assert result.fact["count"] == 3001
    assert result.fact["bars"][0]["trade_date"] == "1990-12-19"
    assert result.fact["bars"][-1]["trade_date"] == history.bars[-1].trade_date.isoformat()


async def test_missing_local_history_remains_a_gap():
    class Empty(History):
        async def get_index_kline_all(self, *args, **kwargs):
            raise DataUnavailable("本地没有该指数历史")

    result = await GetIndexKline(Upstream(), history_port=Empty()).execute("sh", full_history=True)
    assert result.fact is None
    assert "本地没有" in result.gap
