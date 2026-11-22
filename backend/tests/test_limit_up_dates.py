"""涨停页「可用交易日」用例：倒序取 emotion_daily 的 trade_date（纯内存）。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from app.marketdata.application.board_history import GetLimitUpDates


class _Repo:
    def __init__(self, dates: list[str]) -> None:
        self.dates = dates

    async def list_emotion(self, *, days: int = 30):
        # 真仓储按 trade_date DESC 取最近 days 天后反转成升序，这里照抄语义
        return [{"trade_date": d} for d in self.dates[-days:]]


def _scope(repo: _Repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


async def test_limit_up_dates_returns_descending_recent_days():
    dates = ["2026-11-18", "2026-11-19", "2026-11-20"]
    result = await GetLimitUpDates(_scope(_Repo(dates))).execute(limit=2)
    assert result.fact == {"dates": ["2026-11-20", "2026-11-19"], "count": 2}
    assert result.gap is None
    assert result.to_dict()["evidence"] == "emotion_daily.trade_date"


async def test_limit_up_dates_empty_reports_gap_note():
    result = await GetLimitUpDates(_scope(_Repo([]))).execute()
    assert result.fact == {"dates": [], "count": 0}
    assert result.to_dict()["notes"] == ["emotion_daily.empty"]
