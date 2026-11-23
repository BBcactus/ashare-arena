"""涨停页「可用交易日」用例：倒序取「情绪 + 涨停池都有数据」的交易日（纯内存）。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from app.marketdata.application.board_history import GetLimitUpDates


class _Repo:
    def __init__(self, dates: list[str]) -> None:
        self.dates = dates
        self.calls: list[int] = []

    async def list_limit_up_dates(self, *, limit: int = 90):
        # 真仓储取最近 limit 个交易日后反转成升序，这里照抄语义
        self.calls.append(limit)
        return self.dates[-limit:]

    async def count_limit_up_dates(self) -> int:
        return len(self.dates)


def _scope(repo: _Repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


async def test_limit_up_dates_returns_descending_recent_days():
    dates = ["2026-11-18", "2026-11-19", "2026-11-20"]
    repo = _Repo(dates)
    result = await GetLimitUpDates(_scope(repo)).execute(limit=2)
    assert result.fact == {
        "dates": ["2026-11-20", "2026-11-19"],
        "count": 2,
        "total": 3,
    }
    assert result.gap is None
    assert repo.calls == [2]
    assert result.to_dict()["evidence"] == "emotion_daily.trade_date ∩ zt_pool.trade_date"


async def test_limit_up_dates_clamps_limit():
    repo = _Repo(["2026-11-20"])
    await GetLimitUpDates(_scope(repo)).execute(limit=99_999)
    assert repo.calls == [365]


async def test_limit_up_dates_empty_reports_gap_note():
    result = await GetLimitUpDates(_scope(_Repo([]))).execute()
    assert result.fact == {"dates": [], "count": 0, "total": 0}
    assert result.to_dict()["notes"] == ["limit_up_dates.empty"]
